"""Exact small instances for the LLVM budgeted-uncertainty and FIFO analysis."""
import unittest
from .test_let_joint import example, optimize, digest
from .test_let_oracle import trial


def peer(priority,deadline=500000,wcet=5000,period=1000000,jitter=0,block=0):
    return dict(name=f"peer{priority}",priority=priority,period_ns=period,deadline_ns=deadline,
                wcet_ns=wcet,release_jitter_ns=jitter,blocking_ns=block)


def policy(**overrides):
    model=dict(gamma_milli=1000,entry_delta_ns=0,ref_delta_ns=20,copy_delta_per_16_ns=0,
               irq_jitter_ns=10000,guard_irq_ns=1000,worker_overhead_ns=3000,worker_blocking_ns=0,
               extra_cpu_ppm=50000,task_wcet_ns={"A":10000},peers=[peer(90),peer(30)])
    return dict(model,**overrides)


def solve(plan=None,**kwargs):
    plan=plan or example()
    n=plan["tasks"][0]["period_us"]//1000
    profile=dict(kind="worker_guard_v4",opportunities=12000,max_uncovered_ppm=1000,
                 plan_sha256=digest(plan),contract_sha256=digest(optimize(plan)),
                 candidates=[trial(0,[8000]*n,0),trial(20000,[6000]*n,0),trial(40000,[4000]*n,0)])
    return optimize(plan,feedback=profile,guard_budget_ns=50000,rt_model=policy(**kwargs))


class RobustRT(unittest.TestCase):
    def test_research_control_disables_only_response_constraints(self):
        args=dict(peers=[peer(90),peer(30,56227)])
        self.assertEqual(solve(**args)["guard_choice"]["lead_ns"],0)
        c=solve(**args,ablate_rta=True)
        self.assertEqual(c["guard_choice"]["lead_ns"],40000)
        self.assertNotIn("worker_response_ns",c["rt_analysis"])
        self.assertNotIn("peers",c["rt_analysis"])
        self.assertTrue(c["rt_analysis"]["rta_disabled_for_ablation"])
        self.assertEqual(solve(**args,ablate_rta=True,extra_cpu_ppm=21000)["guard_choice"]["lead_ns"],20000)
        with self.assertRaises(ValueError):
            solve(ablate_rta=1)
        with self.assertRaises(ValueError):
            solve(ablate_rta=True,ref_delta_ns=10000,copy_delta_per_16_ns=10000)

    def test_fixed_point_priority_and_blocking(self):
        c=solve(peers=[peer(90,jitter=200,block=300),peer(30)])
        a=c["rt_analysis"]
        self.assertEqual(c["entry_guard"]["lead_ns"],40000)
        self.assertEqual(a["robust_irq_ns"],12228)
        self.assertEqual(a["worker_response_ns"],10000+12228+13000+5000+1000)
        high,low=a["peers"]
        self.assertEqual(high["response_ns"],5500+12228+1000)
        self.assertEqual(low["response_ns"],5000+5000+12228+13000+40000+1000)

    def test_priority_constraints_change_the_generated_policy(self):
        for deadline,lead in ((76228,40000),(76227,20000),(56227,0)):
            c=solve(peers=[peer(90),peer(30,deadline)])
            self.assertEqual(c["guard_choice"]["lead_ns"],lead)
        c=solve(peers=[peer(90,18000)])
        self.assertNotIn("entry_guard",c)
        self.assertGreater(c["rt_analysis"]["rejected_evaluations"]["rta"],0)
        self.assertEqual(solve(extra_cpu_ppm=21000)["entry_guard"]["lead_ns"],20000)
        with self.assertRaisesRegex(ValueError,"response-time"):
            solve(peers=[peer(90,17000)])

    def test_robustness_changes_storage_and_checks_fractional_budget(self):
        nominal=solve(gamma_milli=0,ref_delta_ns=200)
        robust=solve(gamma_milli=1000,ref_delta_ns=200)
        self.assertEqual(nominal["channels"][0]["storage"],"ref")
        self.assertEqual(robust["channels"][0]["storage"],"copy")
        c=solve(gamma_milli=1500,entry_delta_ns=51,ref_delta_ns=21)
        self.assertEqual(c["rt_analysis"]["robust_read_ns"],4000+208+51+11)
        self.assertEqual(c["rt_analysis"]["robust_irq_ns"],12229)
        with self.assertRaisesRegex(ValueError,"robust IRQ"):
            solve(ref_delta_ns=10000,copy_delta_per_16_ns=10000)

    def test_multiframe_window_wrap_and_hp_recurrence(self):
        plan=example()
        plan["tasks"][0].update(period_us=3000,let_us=3000)
        c=solve(plan,peers=[peer(30,3900000,3100000,4000000)])
        # Four arrivals in a 3.2 ms window, including one wrapped frame.
        self.assertEqual(c["rt_analysis"]["peers"][0]["response_ns"],
                         3100000+2*(12228+13000)+2*(12048+3000)+4*41000)
        c=solve(peers=[peer(90,18000,2000,20000),peer(30)])
        self.assertEqual(c["rt_analysis"]["peers"][1]["response_ns"],5000+25228+41000+4*2000)

    def test_input_and_worker_fail_closed(self):
        for args in (dict(task_wcet_ns={}),dict(gamma_milli=3001),
                     dict(peers=[peer(50)]),dict(peers=[peer(90),peer(90)]),
                     dict(peers=[peer(32,500000,1000,200000)]),
                     dict(task_wcet_ns={"A":990000}),dict(irq_jitter_ns=1)):
            with self.assertRaises(ValueError):
                solve(**args)
