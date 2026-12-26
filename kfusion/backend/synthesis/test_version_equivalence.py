"""Check shared LET samples against independent per-reader releases."""

from itertools import product
import json
from pathlib import Path
from random import Random
import unittest

from .versioned_let import Budget, compile_plan


def graph(readers, period=6, phase=0):
    tasks = [dict(name="A", period_us=period * 1000, phase_us=phase * 1000,
                  let_us=period * 1000)]
    source = dict(name="source", producer="A", readers=[], bytes=16)
    channels = [source]
    for index, (stride, offset) in enumerate(readers):
        name = f"reader_{index}"
        tasks.append(dict(name=name, period_us=stride * 1000, phase_us=offset * 1000, let_us=1000))
        source["readers"].append(name)
        channels.append(dict(name=name, producer=name, readers=[], bytes=8))
    return dict(batch_us=1000, tasks=tasks, channels=channels)


def compile_copy(plan):
    return compile_plan(plan, "irq-copy", Budget(20000), optimize=True)[2]


class VersionEquivalenceTests(unittest.TestCase):
    def test_publication_granularity_and_layout_selection(self):
        plan = json.loads((Path(__file__).resolve().parents[2] /
                           "examples/versioned_let/waters_fanout.json").read_text())
        narrow = compile_plan(plan, "irq-budget", Budget(20000), optimize=True)[2]
        self.assertEqual(len(narrow["channels"]), 21)
        self.assertEqual(narrow["max_estimated_read_ns"], 19024)
        self.assertEqual(narrow["version_reuse"]["logical_reads"], 9976)
        original = plan["channels"]
        seen = []
        for channel, members in zip(narrow["channels"], narrow["label_layout"]):
            first = original[members[0]["logical"]]
            offset = 0
            for m in members:
                label = original[m["logical"]]
                self.assertEqual((label["producer"],label["readers"]), (first["producer"],first["readers"]))
                self.assertEqual((m["offset"],m["bytes"]), (offset,label["bytes"]))
                seen.append(m["logical"])
                offset += m["bytes"]
            self.assertEqual(offset, channel["bytes"])
        self.assertEqual(sorted(seen),list(range(28)))
        plan.pop("publication_unit")
        with self.assertRaisesRegex(ValueError,"21104"):
            compile_plan(plan, "irq-budget", Budget(20000), optimize=True)

    def test_external_label_is_a_barrier_to_packing(self):
        plan = graph([(2, 1)])
        plan["publication_unit"] = "job"
        source = plan["channels"][0]
        plan["channels"].extend([dict(source,name="device",external=True),dict(source,name="b")])
        self.assertNotIn("label_layout", compile_copy(plan))
        plan["channels"][2].pop("external")
        self.assertEqual(len(compile_copy(plan)["channels"]), 2)

    def test_different_periods_same_sample(self):
        result = compile_copy(graph([(2, 1), (3, 1)]))
        owners = [r["sample_owner"] for r in result["read_versions"]]
        self.assertEqual(owners[0], owners[1])
        self.assertEqual(result["channels"][0]["snapshot_copies"], 1)
        self.assertEqual([(b["phase"], e) for b in result["boundaries"] for e in b["capture"]],
                         [(1, (0, owners[0]))])

    def test_retained_sample_cannot_be_overwritten_between_releases(self):
        for readers in ([(6, 1), (2, 1)], [(2, 1), (6, 1)]):
            plan = graph(readers + [(6, 2)])
            source = plan["channels"][0]
            plan["channels"].append(dict(name="other", producer="A", bytes=16,
                                         readers=[source["readers"].pop()]))
            result = compile_copy(plan)
            a, b, other = result["read_versions"]
            self.assertEqual(a["sample_owner"], b["sample_owner"])
            # The fast reader still needs the sample at ticks 3 and 5.
            self.assertNotEqual(a["sample_owner"], other["sample_owner"])
            self.assertEqual(result["channels"][0]["snapshot_copies"], 1)
            self.assertEqual(result["channels"][-1]["snapshot_copies"], 1)

    def test_protected_edges_keep_all_samples(self):
        for key, value in (("external", True), ("volatile", True), ("side_effects", True), ("reuse", False)):
            with self.subTest(key=key):
                plan = graph([(2, 1), (2, 1)])
                plan["channels"][0][key] = value
                result = compile_copy(plan)
                self.assertEqual([r["sample_owner"] for r in result["read_versions"]], [0, 1])
                self.assertEqual(sum(len(b["capture"]) for b in result["boundaries"]), 6)

    def test_partial_overlap_is_not_equivalence(self):
        result = compile_copy(graph([(2, 0), (3, 0)], period=1))
        self.assertEqual([r["sample_owner"] for r in result["read_versions"]], [0, 1])

    def test_symbolic_trace_including_startup_wrap_and_missed_publications(self):
        for period, phase in ((1, 0), (4, 3), (6, 0)):
            for p, q in ((2, 3), (6, 2), (3, 3)):
                for offsets in product(range(p), range(q)):
                    readers = list(zip((p, q), offsets))
                    result = compile_copy(graph(readers, period, phase))
                    cycle = result["hyperperiod_batches"]
                    captures = {b["phase"]: b["capture"] for b in result["boundaries"]}
                    rules = result["read_versions"]
                    visible, samples, expected = -1, [-1, -1], [-1, -1]
                    for tick in range(5 * cycle + 1):
                        job, remainder = divmod(tick - period - phase, period)
                        if not remainder and job >= 0 and job not in (0, 2, 3):
                            visible = job
                        for index, (stride, offset) in enumerate(readers):
                            if tick % stride == offset:
                                expected[index] = visible
                        for channel, owner in captures.get(tick % cycle, []):
                            self.assertEqual(channel, 0)
                            self.assertEqual(rules[owner]["sample_owner"], owner)
                            samples[owner] = visible
                        actual = [visible if rule["input_access"] == "visible"
                                  else samples[rule["sample_owner"]] for rule in rules]
                        self.assertEqual(actual, expected, (period, phase, readers, tick))


class WindowTests(unittest.TestCase):
    """All operation prices below are numerical fixtures, not board measurements."""
    def setUp(self):
        self.plan = graph([(4, 0)], period=2)
        self.plan["tasks"][1]["let_us"] = 2000
        sizes = {
            "16": dict(copy=dict(publish_ns=20, capture_ns=160), ref=dict(publish_ns=100, capture_ns=10)),
            "8": dict(copy=dict(publish_ns=1, capture_ns=1), ref=dict(publish_ns=1, capture_ns=1)),
        }
        self.profile = dict(source="test fixture", entry_reserve_ns=0, write_window_ns=12130,
                            read_window_ns=12500, sizes=sizes)
        self.plan["io_profile"] = self.profile

    def solve(self):
        return compile_plan(self.plan, "irq-budget", Budget(20000), optimize=True)[2]

    def test_same_data_different_handoff_windows(self):
        copy = self.solve()
        self.assertEqual(copy["channels"][0]["storage"], "copy")
        self.assertEqual(copy["max_estimated_write_ns"], 12117)
        self.assertEqual(copy["max_estimated_read_ns"], 12324)
        self.profile.update(write_window_ns=13000, read_window_ns=12270)
        ref = self.solve()
        self.assertEqual(ref["channels"][0]["storage"], "ref")
        self.assertEqual(ref["max_estimated_write_ns"], 12197)
        self.assertEqual(ref["max_estimated_read_ns"], 12254)
        self.profile["entry_reserve_ns"] = 16
        self.assertEqual(self.solve()["selection"]["read_margin_ns"], 0)
        self.profile["entry_reserve_ns"] = 17
        with self.assertRaisesRegex(ValueError, "no channel assignment"):
            self.solve()

    def test_rejects_unknown_costs_and_conflicting_limits(self):
        self.profile["read_window_ns"] = 12270
        with self.assertRaisesRegex(ValueError, "no channel assignment"):
            self.solve()
        self.profile["sizes"].pop("16")
        with self.assertRaisesRegex(ValueError, "missing calibrated"):
            self.solve()

    def test_shared_sample_avoids_three_simultaneous_copies(self):
        plan = graph([(2, 1), (3, 1), (6, 1)])
        plan["channels"][0]["bytes"] = 8192
        result = compile_copy(plan)
        self.assertEqual(result["version_reuse"]["merged_captures"], 2)
        self.assertEqual(result["exchange_program"]["capture"], [dict(period=6, phase=1, samples=[0])])
        self.assertEqual(result["exchange_program"]["metadata_entries"], 1)
        self.assertEqual(sum(len(b["capture"]) for b in result["boundaries"]), 1)
        self.assertEqual(result["payload_bytes"], 24624)

    def test_compare_search_to_enumeration(self):
        rng = Random(924)
        # A shared producer, a single release clock per reader and nonuniform prices.
        for _ in range(40):
            plan = graph([(2,1), (3,1), (4,0), (6,1)])
            plan["io_profile"] = self.profile
            self.profile.update(write_window_ns=rng.randrange(13100,16000),
                                read_window_ns=rng.randrange(13100,16000))
            for row in self.profile["sizes"].values():
                for price in row.values():
                    price.update(publish_ns=rng.randrange(1,160), capture_ns=rng.randrange(1,160))
            c = compile_plan(plan,"irq-budget",Budget(20000),optimize=True)[2]
            program = c["exchange_program"]
            wbase = 12000 + 48*len(program["publish"])
            rbase = 12000 + 48*c["max_schedule_checks_per_irq"]

            def objective(modes):
                prices = [self.profile["sizes"][str(ch["bytes"])][mode]
                          for ch,mode in zip(plan["channels"],modes)]
                wmax = rmax = 0
                for b in c["boundaries"]:
                    w = sum(prices[i]["publish_ns"] for i in b["publish"])
                    r = sum(prices[i]["capture_ns"] for i,_ in b["capture"])
                    wmax, rmax = max(wmax,wbase+w), max(rmax,rbase+w+r)
                return (max(wmax*self.profile["read_window_ns"],rmax*self.profile["write_window_ns"]),
                        wmax+rmax, -modes.count("copy"))

            expected = min(map(objective, product(("copy","ref"),repeat=len(plan["channels"]))))
            self.assertTrue(c["selection"]["search_complete"])
            self.assertEqual(objective([v["storage"] for v in c["channels"]]), expected)
