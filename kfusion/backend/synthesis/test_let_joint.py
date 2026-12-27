"""Synthetic costs for testing decisions, independent of the target board."""

from copy import deepcopy
import unittest

from .let_joint_pass import LETJointPass, digest
from .versioned_let import Budget, LETGraph, compile_plan
from .versioned_irq import channel_code


def example(count=1):
    return dict(batch_us=1000, publication_unit="job",
                tasks=[dict(name="A", period_us=1000, let_us=1000)],
                channels=[dict(name=f"x{i}", producer="A", readers=["A"], bytes=8) for i in range(count)])


def feedback_for(plan):
    return dict(plan_sha256=digest(plan), phase_begin_ns=[dict(min=100, max=300, samples=5)],
                stages=[dict(direction="publish", storage=storage, bytes=8, samples=5, min_ns=lo, max_ns=hi)
                        for storage, lo, hi in (("copy", 60, 80), ("ref", 15, 140))])


def optimize(plan, **kw):
    return compile_plan(plan, "irq-budget", Budget(20000), optimize=True, **kw)[2]


class JointPassTests(unittest.TestCase):
    def test_uncovered_tail_is_ineligible_even_with_a_lucky_peak(self):
        plan = example()
        base = dict(lead_ns=0,entry_ns=8000,read_ns=9000,write_ns=8900,
                    phase_start_max_ns=[8200],callback_ns=6000,probe_ns=10000,
                    failed=0,guard_late=0,guard_skipped=0)
        short = dict(base,lead_ns=10000,entry_ns=2900,read_ns=3800,write_ns=3700,
                     phase_start_max_ns=[3000],guard_late=2)
        longer = dict(short,lead_ns=20000,phase_start_max_ns=[3100],guard_late=1)
        profile = dict(kind="worker_guard_v3",opportunities=2000,plan_sha256=digest(plan),
                       contract_sha256=digest(optimize(plan)),candidates=[base,short,longer])
        def choose():
            return optimize(plan,feedback=profile,guard_budget_ns=25000)["guard_choice"]
        self.assertEqual(choose()["lead_ns"],10000)
        short["guard_skipped"]=1
        self.assertEqual(choose()["lead_ns"],20000)
        self.assertEqual(choose()["rejected_for_coverage_ns"],[10000])
        longer["guard_late"]=3
        self.assertEqual(choose()["lead_ns"],0)
        short["guard_skipped"]=2000
        with self.assertRaises(ValueError):
            choose()

    def test_joint_choice_accounts_for_the_phase_of_the_entry_peak(self):
        plan = example()
        plan["tasks"][0].update(period_us=2000,let_us=2000)
        base = dict(lead_ns=0,entry_ns=8000,read_ns=9000,write_ns=8900,
                    phase_start_max_ns=[8200,8000],callback_ns=6000,probe_ns=10000,failed=0)
        active = dict(base,lead_ns=10000,entry_ns=2900,read_ns=3800,write_ns=3700,
                      phase_start_max_ns=[3000,600])
        idle = dict(base,lead_ns=20000,entry_ns=3000,read_ns=3900,write_ns=3800,
                    phase_start_max_ns=[800,3100])
        profile = dict(kind="worker_guard_v2",plan_sha256=digest(plan),
                       contract_sha256=digest(optimize(plan)),candidates=[base,active,idle])
        def select():
            return optimize(plan,feedback=profile,guard_budget_ns=25000)["guard_choice"]
        selected = select()
        # In the idle phase only the 48 ns clock check remains. In the
        # publication phase another 160 ns are charged for the exchange.
        self.assertEqual((selected["critical_phase"],selected["predicted_read_ns"],
                          selected["lead_ns"]), (1,3148,20000))
        idle["phase_start_max_ns"].reverse()
        self.assertEqual(select()["lead_ns"],10000)
        idle["phase_start_max_ns"].pop()
        with self.assertRaisesRegex(ValueError,"phase timing"):
            select()

    def test_profile_selects_only_supported_non_regressing_worker_leads(self):
        plan = example()
        ungated = optimize(plan)
        base = dict(lead_ns=0,entry_ns=8000,read_ns=9000,write_ns=8900,
                    callback_ns=6000,probe_ns=10000,failed=0)
        guarded = dict(base,lead_ns=30000,entry_ns=3000,read_ns=3900,write_ns=3800)
        profile = dict(kind="worker_guard_v1", plan_sha256=digest(plan),
                       contract_sha256=digest(ungated),candidates=[base,guarded])

        def choice(cap=50000):
            c = optimize(plan,feedback=profile,guard_budget_ns=cap)
            self.assertEqual(c["exchange_program"],ungated["exchange_program"])
            self.assertEqual(c["guard_choice"]["lead_ns"],c.get("entry_guard",{}).get("lead_ns",0))
            return c["guard_choice"]["lead_ns"]
        self.assertEqual(choice(),30000)
        self.assertEqual(choice(20000),0)
        for change in (dict(failed=1),dict(entry_ns=8100),dict(callback_ns=7000),
                       dict(probe_ns=11000),dict(write_ns=8950),dict(read_ns=9100)):
            profile["candidates"][1]=dict(guarded,**change)
            self.assertEqual(choice(),0)
        profile["contract_sha256"]="invalid"
        with self.assertRaisesRegex(ValueError,"exchange program differs"):
            choice()

    def test_guard_is_bounded_and_does_not_move_io(self):
        from .versioned_irq import runner_source
        plan = example()
        fb = feedback_for(plan)
        base = optimize(plan,feedback=fb)
        for cap,expected in [(200,200),(1000,300)]:
            c = optimize(plan,feedback=fb,guard_budget_ns=cap)
            self.assertEqual(c["entry_guard"]["lead_ns"],expected)
            self.assertEqual(base["exchange_program"],c["exchange_program"])
            self.assertEqual(base["boundaries"],c["boundaries"])
            runner = runner_source([],c["entry_guard"])
            self.assertLess(runner.index("__atomic_store_n(&b->done"),runner.index("guard_next_boundary(r->due"))
            self.assertIn("TIMER_ABSTIME",runner)
        with self.assertRaises(ValueError):
            optimize(plan,guard_budget_ns=50001)
        with self.assertRaises(ValueError):
            compile_plan(plan,"thread-copy",Budget(20000),optimize=True,guard_budget_ns=100)

    def test_common_job_guard_requires_a_shared_publication_contract(self):
        plan = example(2)
        plan["channels"][1]["readers"] = []
        t,c,result = compile_plan(plan, "irq-budget", Budget(20000), optimize=True)
        self.assertEqual(result["exchange_program"]["job_guards"], [[0,1]])
        self.assertEqual(result["layout_search"]["compiler_pass"], "kf-let-joint")
        code = "\n".join(channel_code(t,c,result)[1])
        self.assertEqual(code.count("<= s->deadline"), 1)
        self.assertIn("s->visible_generation[1]", code)
        plan["channels"][1]["volatile"] = True
        self.assertNotIn("job_guards", optimize(plan)["exchange_program"])
        plan["channels"][1].pop("volatile")
        plan["publication_unit"] = "channel"
        self.assertNotIn("job_guards", optimize(plan)["exchange_program"])

    def test_partial_packing_wins_and_preserves_input(self):
        plan = example(3)
        plan["io_profile"] = dict(source="fixture", entry_reserve_ns=0,
                                  write_window_ns=20000, read_window_ns=20000,
                                  sizes={str(size): {m: dict(publish_ns=n, capture_ns=n) for m in ("copy", "ref")}
                                         for size,n in ((8,100), (16,120), (24,400))})
        original = deepcopy(plan)
        t,c,result = LETJointPass("irq-budget", Budget(20000)).run(LETGraph.parse(plan))
        self.assertEqual(original, plan)
        self.assertEqual(result, optimize(plan))
        self.assertEqual(sorted(ch.size for ch in c), [8,16])
        self.assertEqual(result["layout_search"]["evaluated"], 5)
        self.assertEqual(result["max_estimated_read_ns"], 12268)
        self.assertTrue(result["selection"]["search_complete"])
        _, _, _, inputs, outputs = channel_code(t,c,result)
        self.assertEqual([i[0] for i in inputs[0]], [0,1,2])
        self.assertEqual(len(outputs[0]), 3)

    def test_eager_read_can_save_a_modular_test(self):
        plan = example()
        plan["tasks"][0].update(period_us=5000, let_us=5000)
        plan["tasks"].append(dict(name="B", period_us=2000, let_us=2000))
        plan["channels"][0]["readers"] = ["B"]
        plan["channels"].append(dict(name="b", producer="B", readers=[], bytes=8))
        best = optimize(plan)
        first = LETJointPass("irq-budget", Budget(20000), candidate_limit=1).run(LETGraph.parse(plan))[2]
        self.assertFalse(first["selection"]["search_complete"])
        self.assertEqual(best["layout_search"]["eager_channels"], [0])
        self.assertLess(best["max_estimated_read_ns"], first["max_estimated_read_ns"])
        self.assertGreater(best["version_reuse"]["emitted_captures"], first["version_reuse"]["emitted_captures"])

    def test_feedback_changes_emitted_exchange_without_relaxing_budget(self):
        plan = example()
        data = feedback_for(plan)
        self.assertEqual(optimize(plan)["channels"][0]["storage"], "ref")
        t,c,result = compile_plan(plan, "irq-budget", Budget(20000), optimize=True, feedback=data)
        self.assertEqual(result["channels"][0]["storage"], "copy")
        self.assertIn("memcpy(", "\n".join(channel_code(t,c,result)[1]))
        self.assertEqual(result["max_estimated_read_ns"], 380)
        self.assertEqual(result["selection"]["read_spread_ns"], 220)
        self.assertEqual(result["max_estimated_irq_ns"], 12240)
        safe = compile_plan(plan, "irq-budget", Budget(12210), optimize=True, feedback=data)[2]
        self.assertEqual(safe["channels"][0]["storage"], "ref")
        self.assertEqual(safe["feedback_sha256"], digest(data))

    def test_equal_peaks_prefer_lower_variation(self):
        plan = example()
        data = feedback_for(plan)
        data["stages"][0].update(max_ns=140, min_ns=12)
        result = optimize(plan, feedback=data)
        self.assertEqual(result["channels"][0]["storage"], "ref")
        self.assertEqual(result["selection"]["write_spread_ns"], 325)

    def test_feedback_covers_idle_phases_and_identifies_missing_costs(self):
        plan = example()
        plan["tasks"][0].update(period_us=2000, let_us=2000)
        data = feedback_for(plan)
        data["phase_begin_ns"].append(dict(min=10, max=2000, samples=3))
        data["stages"] = []
        result = optimize(plan, feedback=data)
        self.assertEqual(result["max_estimated_read_ns"], 2048)
        self.assertEqual(result["selection"]["stage_coverage"][0]["samples"], 0)
        self.assertLess(result["selection"]["write_spread_ns"], 500)

    def test_reject_mistaken_feedback(self):
        plan = example()
        for mutation in (lambda d: d.update(plan_sha256="wrong"),
                         lambda d: d["stages"].append(d["stages"][0]),
                         lambda d: d["stages"][0].update(samples=0),
                         lambda d: d["phase_begin_ns"][0].update(min=400),
                         lambda d: d["phase_begin_ns"].clear()):
            data = feedback_for(plan)
            mutation(data)
            with self.assertRaises(ValueError):
                optimize(plan, feedback=data)
        with self.assertRaises(ValueError):
            compile_plan(plan, "irq-copy", Budget(20000), optimize=True, feedback=feedback_for(plan))

    def test_peak_entry_in_a_different_phase_does_not_mask_costly_copy(self):
        plan = example()
        plan["tasks"][0].update(period_us=2000, let_us=2000)
        data = feedback_for(plan)
        data["phase_begin_ns"].append(dict(min=100,max=10000,samples=5))
        # Single job phase so both policies have equal task spread as well.
        data["stages"][0].update(min_ns=100,max_ns=220)
        data["stages"][1].update(min_ns=20,max_ns=140)
        result = optimize(plan,feedback=data)
        self.assertEqual(result["channels"][0]["storage"],"ref")
        self.assertEqual(result["selection"]["max_exchange_ns"],140)
        self.assertEqual(result["max_estimated_read_ns"],10048)

    def test_truncated_search_does_not_claim_optimality(self):
        plan = example()
        result = LETJointPass("irq-budget", Budget(20000), work_limit=0).run(LETGraph.parse(plan))[2]
        self.assertFalse(result["layout_search"]["search_complete"])
        self.assertFalse(result["selection"]["search_complete"])
        self.assertEqual(result["channels"][0]["storage"], "ref")
