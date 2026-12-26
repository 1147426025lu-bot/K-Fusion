"""Regressions for same-boundary versions and budget-driven code choices."""

import json
from pathlib import Path
import unittest

from .versioned_let import Budget, compile_plan


class VersionedLetTests(unittest.TestCase):
    def setUp(self):
        self.plan = {
            "batch_us": 1000,
            "tasks": [
                dict(name="producer", period_us=5000, phase_us=4000, let_us=3000),
                dict(name="reader", period_us=1000, let_us=1000),
            ],
            "channels": [
                dict(name="wide", producer="producer", readers=["reader"], bytes=8192),
                dict(name="marker", producer="reader", readers=["reader"], bytes=8),
            ],
        }

    def contract(self, arm="irq-budget", budget=20_000, pool=65_536):
        return compile_plan(self.plan, arm, Budget(budget), pool)[2]

    def test_first_publish_crosses_hyperperiod_and_captures_same_boundary(self):
        contract = self.contract()
        rule = contract["read_versions"][0]
        self.assertEqual((rule["first_commit"], rule["producer_stride"]), (7, 5))
        versions = [max(-1, (at - rule["first_commit"]) // rule["producer_stride"]) for at in (2, 6, 7, 11, 12)]
        self.assertEqual(versions, [-1, -1, 0, 0, 1])
        boundary = next(row for row in contract["boundaries"] if row["phase"] == 2)
        self.assertIn(0, boundary["publish"])
        self.assertIn((0, 0), boundary["capture"])

    def test_budget_selects_large_reference_and_retains_small_copy(self):
        budget = self.contract()
        fixed = self.contract("irq-ref-fixed")
        copied = self.contract("irq-copy")
        self.assertEqual([c["storage"] for c in budget["channels"]], ["ref", "copy"])
        self.assertEqual([c["slots"] for c in budget["channels"]], [2, 2])
        self.assertEqual([c["slots"] for c in fixed["channels"]], [4, 4])
        self.assertLessEqual(budget["max_estimated_irq_ns"], 20_000)
        self.assertGreater(copied["max_estimated_irq_ns"], 20_000)

    def test_rejects_budget_and_memory_without_a_feasible_reference_plan(self):
        with self.assertRaisesRegex(ValueError, "all-reference"):
            self.contract(budget=100)
        with self.assertRaisesRegex(ValueError, "all-reference"):
            self.contract(pool=8192)

    def test_immutable_channel_needs_one_slot_in_all_arms(self):
        self.plan["channels"].append(dict(name="constant", producer=None, readers=["reader"], bytes=8))
        for arm in ("thread-copy", "irq-budget", "irq-ref-fixed"):
            contract = self.contract(arm)
            self.assertEqual(contract["channels"][-1]["slots"], 1)
            self.assertEqual(contract["channels"][-1]["snapshot_copies"], 0)
            self.assertIsNone(contract["read_versions"][-1]["first_commit"])

    def test_refuses_readers_that_can_outlive_the_batch(self):
        self.plan["tasks"][1]["hold_us"] = 1000
        with self.assertRaisesRegex(ValueError, "retained views"):
            self.contract()

    def test_waters_reuses_visible_data_and_preserves_publications(self):
        plan = json.loads((Path(__file__).resolve().parents[2] /
                           "examples/versioned_let/waters_chain.json").read_text())
        normal = compile_plan(plan, "irq-copy", Budget(20000))[2]
        optimized = compile_plan(plan, "irq-copy", Budget(20000), optimize=True)[2]
        self.assertEqual(optimized["version_reuse"]["logical_reads"], 60)
        self.assertEqual(optimized["version_reuse"]["emitted_captures"], 0)
        self.assertEqual(optimized["payload_bytes"], normal["payload_bytes"] - 8200)
        for old, new in zip(normal["boundaries"], optimized["boundaries"]):
            self.assertEqual((old["phase"], old["publish"]), (new["phase"], new["publish"]))
        self.assertEqual(sum(row["exchange_copy_bytes"] for row in optimized["boundaries"]), 82328)

    def test_mixed_readers_preserve_late_commits_and_phase_wrap(self):
        # First publish at tick 7. One aligned reader, one misaligned and one slow.
        for index, period in enumerate((2, 7)):
            name = f"extra_{index}"
            self.plan["tasks"].append(dict(name=name, period_us=period*1000, let_us=1000, phase_us=1000))
            self.plan["channels"][0]["readers"].append(name)
            self.plan["channels"].append(dict(name=name, producer=name, readers=[], bytes=8))
        tasks, _, result = compile_plan(self.plan, "irq-copy", Budget(20000), optimize=True)
        self.assertEqual([r["input_access"] for r in result["read_versions"][:3]],
                         ["visible", "on_change", "capture"])
        self.assertEqual(result["channels"][0]["snapshot_copies"], 2)
        period = result["hyperperiod_batches"]
        captures = {b["phase"]: b["capture"] for b in result["boundaries"]}
        visible = 0
        expected = [0, 0, 0]
        actual = [0, 0, 0]
        for tick in range(period * 3):
            if tick >= 7 and (tick - 7) % 5 == 0 and tick not in (7, 22, 27, 72):
                visible = tick
            for reader, task in enumerate(tasks[1:]):
                if tick % task.period == task.phase:
                    expected[reader] = visible
                if reader == 0 or (0, reader) in captures.get(tick % period, []):
                    actual[reader] = visible
            self.assertEqual(actual, expected, tick)

    def test_observable_inputs_remain_explicit(self):
        for key, value in (("reuse", False), ("external", True), ("volatile", True), ("side_effects", True)):
            with self.subTest(key=key):
                raw = self.plan["channels"][0]
                raw[key] = value
                optimized = compile_plan(self.plan, "irq-copy", Budget(20000), optimize=True)[2]
                self.assertEqual(optimized["read_versions"][0]["input_access"], "capture")
                del raw[key]
        self.plan["adapter"] = "rosace"
        optimized = compile_plan(self.plan, "irq-budget", Budget(20000), optimize=True)[2]
        self.assertEqual(optimized["version_reuse"]["eliminated_captures"], 0)
