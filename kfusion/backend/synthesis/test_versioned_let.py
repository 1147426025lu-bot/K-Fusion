"""Regressions for same-boundary versions and budget-driven code choices."""

import unittest

from .versioned_let import Budget, MAX_IRQ_COPY_BYTES, compile_plan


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

    def test_budget_includes_boundary_copy_cap_in_both_search_paths(self):
        # Each self-feedback channel contributes two 16 KiB copies at the
        # common boundary: one publication and one capture. A generous
        # time budget permits all copies, but the independent byte cap does not.
        for count in (4, 10):
            with self.subTest(channels=count):
                plan = {
                    "batch_us": 2000,
                    "tasks": [dict(name="job", period_us=2000, let_us=2000)],
                    "channels": [
                        dict(name=f"data_{i}", producer="job", readers=["job"], bytes=16384)
                        for i in range(count)
                    ],
                }
                budget = Budget(300_000 if count == 4 else 1_000_000)
                contract = compile_plan(plan, "irq-budget", budget)[2]
                self.assertEqual(sum(c["storage"] == "copy" for c in contract["channels"]), 2)
                self.assertEqual(contract["boundaries"][0]["exchange_copy_bytes"], MAX_IRQ_COPY_BYTES)
                self.assertLessEqual(contract["max_estimated_irq_ns"], budget.limit_ns)
                with self.assertRaisesRegex(ValueError, "hard IRQ copy limit"):
                    compile_plan(plan, "irq-copy", budget)
                thread = compile_plan(plan, "thread-copy", budget)[2]
                self.assertGreater(thread["boundaries"][0]["exchange_copy_bytes"], MAX_IRQ_COPY_BYTES)

    def test_copy_cap_applies_to_each_boundary_not_the_whole_hyperperiod(self):
        plan = {
            "batch_us": 2000,
            "tasks": [
                dict(name="first", period_us=4000, let_us=4000),
                dict(name="second", period_us=4000, phase_us=2000, let_us=4000),
            ],
            "channels": [
                dict(name=f"{name}_{i}", producer=name, readers=[name], bytes=16384)
                for name in ("first", "second") for i in range(2)
            ],
        }
        contract = compile_plan(plan, "irq-budget", Budget(300_000))[2]
        self.assertTrue(all(c["storage"] == "copy" for c in contract["channels"]))
        self.assertEqual([b["exchange_copy_bytes"] for b in contract["boundaries"]],
                         [MAX_IRQ_COPY_BYTES, MAX_IRQ_COPY_BYTES])
