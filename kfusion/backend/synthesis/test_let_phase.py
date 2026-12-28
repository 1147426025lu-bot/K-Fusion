"""Small exact oracles for the optional phase-aware path of kf-let-joint."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from .test_let_rt import policy, solve, peer, example, trial, digest, optimize
from .versioned_irq import emit_versioned
from .versioned_let import Budget

SPEC=dict(step_ns=1000,max_probes=4)


def case(plan,rows,model,cap=50000):
    profile=dict(kind="worker_guard_v4",opportunities=12000,max_uncovered_ppm=1000,
                 plan_sha256=digest(plan),contract_sha256=digest(optimize(plan)),candidates=rows)
    return optimize(plan,feedback=profile,guard_budget_ns=cap,rt_model=model)


def offset(p,x):
    return dict(p,offset_ns=x)


class PhaseSearch(unittest.TestCase):
    def test_unknown_epoch_and_locked_gap(self):
        # Unknown offsets must cover interference across the guard/head boundary.
        tight=peer(30,60000)
        old=solve(peers=[peer(90),tight])
        unknown=solve(peers=[peer(90),tight],phase_search=SPEC)
        known=solve(peers=[peer(90),offset(tight,200000)],phase_search=SPEC)
        self.assertEqual(old["guard_choice"]["lead_ns"],20000)
        self.assertEqual(unknown["guard_choice"]["lead_ns"],20000)
        self.assertEqual(known["guard_choice"]["lead_ns"],40000)
        self.assertEqual(known["rt_analysis"]["peers"][1]["response_ns"],10000)
        self.assertEqual(unknown["rt_analysis"]["phase_search"]["grid_limit_ns"],23000)
        # Moving a synchronized reader to the worst phase cancels the relaxation.
        hit=solve(peers=[peer(90),offset(tight,960000)],phase_search=SPEC)
        self.assertLess(hit["guard_choice"]["lead_ns"],40000)

    def test_phase_drift_and_boundary_carry(self):
        # Relatively prime periods walk through every phase, even with a known epoch.
        drifting=offset(peer(30,60000,period=999999),200000)
        self.assertEqual(solve(peers=[peer(90),drifting],phase_search=SPEC)["guard_choice"]["lead_ns"],20000)
        def bound(x):
            c=solve(peers=[offset(peer(90),x)],phase_search=SPEC)
            return c["rt_analysis"]["peers"][0]["response_ns"]
        # IRQ may finish as late as 10000 + 12228. Intervals are half open.
        self.assertEqual(bound(22228),5000)
        self.assertEqual(bound(22227),5000+12228)
        self.assertEqual(bound(955000),5000)
        self.assertEqual(bound(955001),6000)

    def test_adaptive_feedback_is_not_a_measurement(self):
        plan=example()
        model=policy(phase_search=SPEC,peers=[peer(90),peer(30,60000)])
        data=[trial(0,[8000],0),trial(20000,[6000],0),trial(40000,[4000],0)]
        first=case(plan,data,model)
        search=first["rt_analysis"]["phase_search"]
        self.assertEqual(first["entry_guard"]["lead_ns"],20000)
        self.assertEqual(search["next_calibration_ns"][0],23000)
        self.assertNotIn(20000,search["next_calibration_ns"])
        # Reject a fast but unreliable probe, still retain a reliable alternative.
        b=case(plan,data+[trial(23000,[3500],50),trial(22000,[4500],0)],model)
        self.assertEqual(b["entry_guard"]["lead_ns"],22000)
        self.assertFalse({23000,22000} & set(b["rt_analysis"]["phase_search"]["next_calibration_ns"]))
        c=case(plan,data+[trial(23000,[3500],0)],model)
        self.assertEqual(c["entry_guard"]["lead_ns"],23000)

    def test_idle_phases_do_not_distort_nominal_objective(self):
        plan=example()
        plan["tasks"][0].update(period_us=3000,let_us=3000)
        data=[trial(0,[10000]*3,0),trial(20000,[3000,9500,8000],0),trial(40000,[6000]*3,0)]
        old=case(plan,data,policy(gamma_milli=0))
        new=case(plan,data,policy(gamma_milli=0,phase_search=SPEC))
        self.assertEqual(old["entry_guard"]["lead_ns"],40000)
        self.assertEqual(new["entry_guard"]["lead_ns"],20000)
        self.assertEqual(new["guard_choice"]["predicted_read_ns"],3208)
        # Robust entry migration continues to include idle-phase interference.
        self.assertEqual(case(plan,data,policy(phase_search=SPEC))["entry_guard"]["lead_ns"],40000)

    def test_task_periods_and_cpu_limit(self):
        plan=example()
        plan["tasks"][0].update(period_us=3000,let_us=3000)
        c=solve(plan,peers=[peer(30,3900000,3100000,4000000)],phase_search=SPEC)
        self.assertEqual(c["rt_analysis"]["peers"][0]["response_ns"],
                         3100000+2*(12228+13000)+2*(12048+3000)+4*41000)
        c=solve(phase_search=SPEC,extra_cpu_ppm=21000)
        self.assertEqual(c["rt_analysis"]["phase_search"]["grid_limit_ns"],20000)
        self.assertEqual(c["guard_choice"]["lead_ns"],20000)
        c=solve(phase_search=SPEC,extra_cpu_ppm=500)
        self.assertEqual(c["rt_analysis"]["phase_search"]["next_calibration_ns"],[])
        self.assertNotIn("entry_guard",c)

    def test_invalid_config_rejected(self):
        for args in (dict(ablate_rta=True),dict(peers=[offset(peer(90),1000000)]),
                     dict(peers=[offset(peer(90),-1)])):
            with self.assertRaises(ValueError):
                solve(phase_search=SPEC,**args)
        for spec in (None,{},dict(SPEC,step_ns=0),dict(SPEC,max_probes=17),dict(SPEC,step_ns=51000)):
            with self.assertRaises(ValueError):
                solve(phase_search=spec)

    def test_generated_module_and_request_are_separate(self):
        with TemporaryDirectory() as d:
            out=Path(d)/"out"
            plan=example()
            profile=dict(kind="worker_guard_v4",opportunities=12000,max_uncovered_ppm=1000,
                         plan_sha256=digest(plan),contract_sha256=digest(optimize(plan)),
                         candidates=[trial(0,[8000],0),trial(40000,[4000],0)])
            c=emit_versioned(plan,out,"irq-budget",Budget(20000),1<<20,Path(d),
                             optimize=True,feedback=profile,guard_budget_ns=50000,
                             rt_model=policy(phase_search=SPEC,peers=[peer(90),peer(30,60000)]))
            self.assertNotIn("entry_guard",c)
            proposal=json.loads((out/"guard_search.json").read_text())
            self.assertEqual(proposal["selected_measured_ns"],0)
            self.assertEqual(proposal["next_calibration_ns"][0],23000)
            self.assertNotIn("guard_next_boundary(",(out/"run.c").read_text())


    def test_grid_against_brute_force(self):
        # One periodic low priority job with the same period as the LET frame.
        # Directly enumerate intersecting carry-in, current and next intervals.
        for release in (0,20100,40500,200000,949999,960000,989999):
            def feasible(g):
                # Include the extra 1 us timer service in the 5% CPU limit.
                if g and g+1000>50000:
                    return False
                t=5000
                while t<=60000:
                    demand=5000
                    for target in (-1000000,0,1000000,2000000):
                        intervals=[(target,target+10000+25228+(1000 if g else 0),25228)]
                        if g:
                            intervals.extend([(target-g,target, g),
                                              (target-g,target+11000,1000)])
                        for lo,hi,cost in intervals:
                            if max(lo,release)<min(hi,release+t):
                                demand+=cost
                    if demand==t:
                        return True
                    t=demand
                return False
            p=offset(peer(30,60000),release)
            c=solve(phase_search=SPEC,peers=[p])
            grid=[g for g in range(0,50001,1000) if feasible(g)]
            self.assertEqual(grid,list(range(0,max(grid)+1,1000)))
            self.assertEqual(c["rt_analysis"]["phase_search"]["grid_limit_ns"],max(grid))

    def test_distinct_phase_worker_costs(self):
        # High priority arrives only in the idle frame. The worker bound
        # should not add its cost to the busiest compute frame as well.
        plan=example()
        plan["tasks"][0].update(period_us=2000,let_us=2000)
        hp=peer(90,period=2000000)
        c=solve(plan,peers=[offset(hp,1010000)],phase_search=SPEC)
        worst=solve(plan,peers=[hp],phase_search=SPEC)
        self.assertEqual(c["rt_analysis"]["worker_response_ns"],36228)
        self.assertEqual(worst["rt_analysis"]["worker_response_ns"],41228)
        self.assertEqual(c["rt_analysis"]["worker_critical_phase"],0)
