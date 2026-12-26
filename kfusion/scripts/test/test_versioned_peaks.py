"""Replay a tiny deterministic trace. No target board or timing assumptions required."""

import hashlib
import json
from pathlib import Path
import struct
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from analyze_versioned_ablation import replay, task_timing


def digest(obj):
    return hashlib.sha256(json.dumps(obj, separators=(",", ":"), sort_keys=True).encode()).hexdigest()


class PeakTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.build = Path(directory.name)
        self.path = self.build / "r2" / "case" / "irq-copy"
        self.path.mkdir(parents=True)
        self.plan = dict(batch_us=1000,
                         tasks=[dict(name="A", operation="scan", period_us=2000, let_us=2000)],
                         channels=[dict(name="out", producer="A", bytes=16, readers=["A"])])
        self.contract = dict(hyperperiod_batches=2, max_schedule_checks_per_irq=2,
                             channels=[dict(storage="copy", bytes=16)], payload_bytes=48,
                             budget=dict(base_ns=12000, schedule_check_ns=48, limit_ns=20000),
                             boundaries=[dict(phase=0, publish=[0], capture=[[0, 0]],
                                              estimated_irq_ns=12480, exchange_copy_bytes=32)],
                             max_estimated_irq_ns=12480)
        self.manifest = dict(workload="versioned_let", mode=3, trace=dict(format="<11Q"),
                             target=dict(batch_ns=1000000), host_abi=dict(plan_sha256=digest(self.plan)),
                             optimization=dict(contract_sha256=digest(self.contract)))
        self.write_inputs()
        # The first publication timestamp and last capture timestamp must not
        # compete in the write and read peaks, respectively. Tick 4 drops job 2.
        start = 10_000_000
        times = [(5, 6, 80, 90, 87), (1, 2, 3, 4, 110), (2, 3, 4, 5, 10),
                 (1, 2, 3, 4, 110), (61, 62, 72, 77, 20), (1, 2, 3, 4, 10), (1, 2, 71, 98, 99)]
        with (self.path / "trace.bin").open("wb") as f:
            for n, (irq, begin, pub, cap, callback) in enumerate(times):
                due = start + 1_000_000 * n
                gen = 0 if n < 2 else 1 if n < 6 else 3
                value = ((2*gen - 1) << 32) | gen if gen else 0
                stamps = [due+t*1000 for t in (irq, begin, pub, cap, 130)]
                f.write(struct.pack("<11Q", due, *stamps, callback*1000, value, gen, gen, 0))
        (self.path/"victim.bin").write_bytes(b"".join(
            struct.pack("<QQ", start+997000*i, start+997000*i+800) for i in range(8)))
        for name, data in {"trace.bin.tasks.csv": "task,jobs,logical_misses,publication_unobserved\nA,3,1,0\n",
                           "pre.txt": "throttled=0", "post.txt": "throttled=0", "start.txt": "1",
                           "end.txt": "2", "runner.exit": "0", "pressure.log": "P_START 1\nP_END 2 0\n"}.items():
            (self.path/name).write_text(data, encoding="utf-8")

    def write_inputs(self):
        for name, value in (("measurement", self.manifest), ("versioned_contract", self.contract),
                            ("plan", self.plan)):
            (self.build / (name + ".json")).write_text(json.dumps(value, indent=2), encoding="utf-8")

    def test_peak_alignment(self):
        peaks = []
        result, tasks = replay(self.path, self.build, 6, peaks=peaks)
        self.assertEqual((result, tasks), replay(self.path, self.build, 6))
        self.assertEqual([(p["metric"], p["batch"]) for p in peaks], [("read", 0), ("write", 4), ("irq", 1)])
        read, write, irq = peaks
        for p in peaks:
            self.assertEqual(p["peak_ns"], result[p["metric"]+"_max_us"] * 1000)
        for p in (read, write):
            self.assertEqual(p["peak_ns"], p["entry_delay_ns"] + p["entry_to_exchange_ns"] +
                             p["publish_ns"] + (p["capture_ns"] if p is read else 0))
        self.assertEqual((read["planned_publishes"], read["due_publishes"], read["omitted_publishes"]),
                         (1, 0, 0))
        self.assertEqual((write["due_publishes"], write["observed_publishes"], write["omitted_publishes"]),
                         (1, 0, 1))
        self.assertEqual((write["planned_copy_bytes"], write["inferred_copy_bytes"]), (32, 16))
        self.assertEqual((irq["phase"], irq["estimated_irq_ns"], irq["inferred_copy_bytes"]), (1, 12096, 0))

    def test_legacy_without_optimization_digest(self):
        del self.manifest["optimization"]
        self.write_inputs()
        peaks = []
        replay(self.path, self.build, 6, peaks=peaks)
        self.assertEqual(len(peaks), 3)

    def test_task_timing_skips_missed_writes_without_bridging_the_gap(self):
        timing = []
        self.assertEqual(replay(self.path, self.build, 6, timing=timing), replay(self.path, self.build, 6))
        read, write = timing
        self.assertEqual((read["task"], read["direction"], read["timestamp"]), ("A", "read", "cap"))
        # The three releases use cap offsets 90, 5, 77 microseconds.
        self.assertEqual((read["samples"], read["adjacent_pairs"], read["over_60us"]), (3, 2, 2))
        self.assertEqual((read["min_offset_ns"], read["max_offset_ns"], read["peak_to_peak_ns"],
                          read["max_adjacent_change_ns"]), (5000, 90000, 85000, 85000))
        self.assertEqual((write["direction"], write["timestamp"]), ("write", "pub"))
        self.assertEqual((write["scheduled"], write["samples"], write["unpublished"]), (3, 2, 1))
        # Successful writes at ticks 2 and 6 are not consecutive instances.
        self.assertEqual((write["min_offset_ns"], write["max_offset_ns"], write["peak_to_peak_ns"],
                          write["over_60us"]), (4000, 71000, 67000, 1))
        self.assertEqual(write["adjacent_pairs"], 0)
        self.assertIsNone(write["max_adjacent_change_ns"])

    def test_multi_output_partial_publication_counts_once_per_job(self):
        # At tick 4 the first output misses and the second publishes.
        self.plan["channels"].append(dict(name="other", producer="A", bytes=16, readers=["A"]))
        self.manifest["host_abi"]["plan_sha256"] = digest(self.plan)
        self.manifest["trace"]["format"] = "<14Q"
        self.contract["channels"] *= 2
        self.contract["boundaries"][0].update(publish=[0, 1], capture=[])
        self.manifest["optimization"]["contract_sha256"] = digest(self.contract)
        self.write_inputs()
        trace = self.path / "trace.bin"
        raw = trace.read_bytes()
        with trace.open("wb") as f:
            for n, row in enumerate(struct.iter_unpack("<11Q", raw)):
                value, gen = ((3 << 32) | 2, 2) if n in (4, 5) else row[7:9]
                f.write(struct.pack("<14Q", *row[:9], value, gen, row[9], gen, 0))
        timing, handoffs = [], []
        replay(self.path, self.build, 6, timing=timing, handoffs=handoffs, windows_us=(100,))
        read, write = timing
        self.assertEqual((read["samples"], read["unpublished"]), (3, 0))
        self.assertEqual((write["scheduled"], write["samples"], write["unpublished"]), (3, 2, 1))
        self.assertEqual((handoffs[0]["due_batches"], handoffs[0]["incomplete"]), (3, 1))

    def test_handoff_windows_count_only_due_batches(self):
        handoffs = []
        original = replay(self.path, self.build, 6, handoffs=handoffs)
        self.assertEqual(handoffs, [])
        self.assertEqual(original, replay(self.path, self.build, 6, handoffs=handoffs, windows_us=(3, 4, 71, 4)))
        # Tick 2 completed at +4 us, tick 4 lacks a result, tick 6 completed
        # at +71 us. Tick 0 and idle batches 1, 3 and 5 do not participate.
        self.assertEqual([(h["window_us"], h["complete_by_window"], h["late_complete"],
                           h["max_consecutive_unavailable"]) for h in handoffs],
                         [(3, 0, 2, 3), (4, 1, 1, 2), (71, 2, 0, 1)])
        for h in handoffs:
            self.assertEqual((h["workload"], h["round"], h["arm"]), ("case", 2, "irq-copy"))
            self.assertEqual((h["due_batches"], h["incomplete"], h["max_complete_offset_ns"]), (3, 1, 71000))
        for invalid in (0, -1, 2.5, True):
            with self.assertRaisesRegex(ValueError, "positive integer"):
                replay(self.path, self.build, 6, windows_us=(invalid,))

    def test_phase_deadline_and_absent_samples(self):
        rows = list(task_timing(dict(workload="phased", round=1, arm="irq-budget"),
                                [dict(name="producer", period_us=3000), dict(name="B", period_us=4000)],
                                {1: [0]}, [0, 1], [3, 4], [1, 2], [2, 1], {(1, 3), (1, 7)},
                                [0, 0, 60000, 0, 0, 0, 60000, 0], [1, 1, 8000, 1, 1, 2000, 1, 1]))
        output, read, missed = rows
        self.assertEqual((output["direction"], output["samples"], output["max_adjacent_change_ns"]),
                         ("write", 2, 6000))
        self.assertEqual((read["samples"], read["over_60us"], read["max_adjacent_change_ns"]), (2, 0, 0))
        self.assertEqual((missed["samples"], missed["unpublished"]), (0, 2))
        for key in ("min_offset_ns", "max_offset_ns", "peak_to_peak_ns", "max_adjacent_change_ns"):
            self.assertIsNone(missed[key])

    def test_digests_are_checked_even_without_peak_output(self):
        self.plan["channels"][0]["bytes"] = 8
        self.write_inputs()
        with self.assertRaisesRegex(ValueError, "plan.json digest"):
            replay(self.path, self.build, 6)
        self.plan["channels"][0]["bytes"] = 16
        self.contract["budget"]["limit_ns"] = 10000
        self.write_inputs()
        with self.assertRaisesRegex(ValueError, "versioned_contract.json digest"):
            replay(self.path, self.build, 6)
