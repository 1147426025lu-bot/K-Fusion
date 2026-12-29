"""Exact small phase/CPU oracles and response evidence regression cases."""
from itertools import product
from pathlib import Path
from tempfile import TemporaryDirectory
import random
import unittest

from .test_let_phase import case, policy, peer, trial, example, SPEC, optimize, digest
from .test_let_rt import solve
from .versioned_let import Budget, IncompleteSearch, InfeasiblePlan, compile_plan
from .versioned_irq import emit_versioned, runner_source

JOINT = dict(SPEC, per_phase=True)


def graph(period=3):
    g = example()
    g["tasks"][0].update(period_us=period*1000, let_us=period*1000)
    return g


class PhaseJoint(unittest.TestCase):
    def test_response_work_limit_is_not_a_deadline_violation(self):
        # Many separate, convergent worker bounds consume the shared budget.
        # The same frame costs on a shorter hyperperiod fit in the budget.
        peers=[peer(99,400000,380000,400000)]
        peers.extend(peer(i,10000000,1,10000000) for i in range(68,99))
        def run(n):
            plan=example()
            plan.update(batch_us=10000)
            plan["tasks"][0].update(period_us=10000*n,let_us=10000*n)
            rows=[trial(0,[8000]*n,0),trial(40000,[6000]*n,0)]
            return case(plan,rows,policy(phase_search=JOINT,peers=peers))
        self.assertTrue(run(6)["layout_search"]["search_complete"])
        with self.assertRaisesRegex(IncompleteSearch,"response analysis budget exhausted"):
            run(6000)

    def test_response_iteration_limit_is_not_a_deadline_violation(self):
        # Synthetic ns costs leave only 20 ns per 100 us for the worker.
        # Its recurrence advances for >4096 iterations with a 1 s frame.
        # A 200 ms deadline is exceeded before the same iteration cutoff.
        def run(batch_us, phased):
            plan=example()
            plan.update(batch_us=batch_us)
            plan["tasks"][0].update(period_us=batch_us,let_us=batch_us)
            budget=Budget(20000,1,1,1,1)
            def compile_case(**kw):
                return compile_plan(plan,"irq-budget",budget,optimize=True,**kw)[2]
            rows=[dict(trial(x,[101],0),callback_ns=1) for x in (0,1000)]
            profile=dict(kind="worker_guard_v4",opportunities=12000,max_uncovered_ppm=1000,
                         plan_sha256=digest(plan),contract_sha256=digest(compile_case()),candidates=rows)
            model=policy(gamma_milli=0,guard_irq_ns=1,irq_jitter_ns=1,worker_overhead_ns=1,
                         task_wcet_ns={"A":95000},peers=[peer(90,100000,99980,100000)])
            if phased:
                model["phase_search"]=dict(JOINT,guard_interference_ns={"peer90":1},
                    multi_objective=dict(robust_slack_ns=0,phase_slack_ns=0))
            return compile_case(feedback=profile,guard_budget_ns=1000,rt_model=model)
        for phased in (True,False):
            with self.subTest(phased=phased):
                with self.assertRaisesRegex(IncompleteSearch,"response analysis budget exhausted"):
                    run(1000000,phased)
                with self.assertRaisesRegex(InfeasiblePlan,"response-time"):
                    run(200000,phased)

    def test_two_peak_constraints_remove_only_redundant_waits(self):
        p=graph(3)
        for i,name in enumerate(("B","C"),1):
            p["tasks"].append(dict(p["tasks"][0],name=name,phase_us=i*1000))
            p["channels"].append(dict(name=name.lower(),producer=name,readers=[name],bytes=8))
        rows=[trial(0,[9000,8700,4000],0),trial(40000,[5000,5100,5200],0)]
        for robust,phase,expected in ((0,0,[40000]*3),(3800,0,[40000,40000,0]),
                                      (3800,3500,[40000,0,0]),(3800,3800,[0]*3)):
            cfg=dict(JOINT,guard_interference_ns={"peer30":41000},
                     multi_objective=dict(robust_slack_ns=robust,phase_slack_ns=phase))
            c=case(p,rows,policy(phase_search=cfg,task_wcet_ns=dict(A=10000,B=10000,C=10000)))
            self.assertEqual(c["guard_choice"]["phase_lead_ns"],expected)
            m=c["rt_analysis"]["multi_objective"]
            self.assertEqual(m["reference"]["reserved_per_cycle_ns"],123000)
            self.assertEqual(m["selected"]["reserved_per_cycle_ns"],expected.count(40000)*41000)

    def test_multi_objective_exhaustive(self):
        p=graph(2)
        p["tasks"].append(dict(p["tasks"][0],name="B",phase_us=1000))
        p["channels"].append(dict(name="b",producer="B",readers=["B"],bytes=8))
        rng=random.Random(761)
        for _ in range(12):
            starts={0:[9000,9000],20000:[rng.randrange(4000,8900) for i in range(2)],
                    40000:[rng.randrange(3500,8000) for i in range(2)]}
            rows=[trial(x,v,0) for x,v in starts.items()]
            cap=rng.choice([21000,31000,50000])
            tol=rng.choice([0,1000,2500])
            cfg=dict(JOINT,guard_interference_ns={"peer30":41000},
                     multi_objective=dict(robust_slack_ns=tol,phase_slack_ns=tol))
            model=policy(phase_search=cfg,task_wcet_ns=dict(A=10000,B=10000),gamma_milli=0,extra_cpu_ppm=cap)
            c=case(p,rows,model)
            def costs(v):
                demand=[x+1000 if x else 0 for x in v]
                return max(demand),sum(demand),max(starts[x][i] for i,x in enumerate(v))
            options=[costs(v) for v in product(starts,repeat=2) if costs(v)[1]<=2*cap]
            limit=min(o[2] for o in options)+tol
            expected=min(o for o in options if o[2]<=limit)
            self.assertEqual(costs(c["guard_choice"]["phase_lead_ns"]),expected)

    def test_multi_objective_options(self):
        for m in ({},None,dict(robust_slack_ns=0),dict(robust_slack_ns=True,phase_slack_ns=0),
                  dict(robust_slack_ns=0,phase_slack_ns=-1)):
            with self.assertRaises(ValueError):
                solve(phase_search=dict(JOINT,guard_interference_ns={"peer30":0},multi_objective=m))
        with self.assertRaises(ValueError):
            solve(phase_search=dict(JOINT,multi_objective=dict(robust_slack_ns=0,phase_slack_ns=0)))

    def test_local_loss_on_noncritical_phase(self):
        p=graph(2)
        p["tasks"].append(dict(p["tasks"][0],name="B",phase_us=1000))
        p["channels"].append(dict(name="b",producer="B",readers=["B"],bytes=8))
        # Phase 1 fits the global 7000 ns nominal peak even if its
        # exchange starts 3000 ns later than the same reference job.
        rows=[trial(0,[9000,6500],0),trial(40000,[7000,3500],0)]
        for allowance,lead,loss in ((3000,0,3000),(2999,40000,0),(0,40000,0)):
            spec=dict(robust_slack_ns=2500,phase_slack_ns=0,local_slack_ns=allowance)
            cfg=dict(JOINT,guard_interference_ns={"peer30":41000},multi_objective=spec)
            c=case(p,rows,policy(phase_search=cfg,task_wcet_ns=dict(A=10000,B=10000)))
            self.assertEqual(c["guard_choice"]["phase_lead_ns"],[40000,lead])
            self.assertEqual(c["rt_analysis"]["multi_objective"]["max_local_loss_ns"],loss)

    def test_repeated_omission_feedback(self):
        def evaluate(values):
            trials=[dict(phase=0,direction="write",round=i+1,guarded_ns=a,omitted_ns=b)
                    for i,(a,b) in enumerate(values)]
            spec=dict(robust_slack_ns=5000,phase_slack_ns=5000,local_slack_ns=5000,
                      omission_trials=trials)
            cfg=dict(JOINT,guard_interference_ns={"peer30":41000},multi_objective=spec)
            c=solve(phase_search=cfg)
            return c["guard_choice"]["lead_ns"],c["rt_analysis"]["multi_objective"]["protected_phases"]
        bad=(10000,15001)
        self.assertEqual(evaluate([bad]),(0,[]))
        self.assertEqual(evaluate([bad,bad,(9000,9000)]),(20000,[0]))
        self.assertEqual(evaluate([bad,bad,(16000,13000)]),(0,[]))
        self.assertEqual(evaluate([bad,(10000,15000)]),(0,[]))

    def test_shorter_lead_feedback_is_grouped_by_lead(self):
        def select(leads):
            rows=[dict(phase=0,direction="read",round=i+1,guarded_ns=8000,
                       shortened_ns=14000,tested_lead_ns=x,reference_lead_ns=40000)
                  for i,x in enumerate(leads)]
            spec=dict(robust_slack_ns=5000,phase_slack_ns=5000,local_slack_ns=5000,
                      shorter_trials=rows)
            cfg=dict(JOINT,guard_interference_ns={"peer30":41000},multi_objective=spec)
            c=solve(phase_search=cfg)
            return c["guard_choice"]["lead_ns"],c["rt_analysis"]["multi_objective"]["excluded_through_ns"]
        self.assertEqual(select([20000,20000]),(40000,[20000]))
        self.assertEqual(select([20000,10000]),(0,[-1]))
        self.assertEqual(select([10000,10000]),(20000,[10000]))
        with self.assertRaises(ValueError):
            select([40000])

    def test_guard_interference_by_priority(self):
        legacy=solve(phase_search=JOINT)
        for key,cap,lead,cost in (("peer30",41000,40000,41000),("peer30",40999,20000,21000),
                                ("peer30",0,0,0),("peer90",1000,40000,1000),("peer90",999,0,0)):
            cfg=dict(JOINT,guard_interference_ns={key:cap})
            c=solve(phase_search=cfg)
            self.assertEqual(c["guard_choice"]["lead_ns"],lead)
            a=c["rt_analysis"]
            for item,old in zip(a["peers"],legacy["rt_analysis"]["peers"]):
                if lead==40000:
                    self.assertEqual(item["response_ns"],old["response_ns"])
                if item["name"]==key:
                    self.assertEqual(item["guard_demand_ns"],cost)
                    self.assertEqual(item["guard_limit_ns"],cap)
                else:
                    self.assertNotIn("guard_demand_ns",item)
            if lead<40000:
                self.assertGreater(a["rejected_evaluations"]["guard_interference"],0)

    def test_guard_offsets_and_carry(self):
        cfg=dict(JOINT,guard_interference_ns={"peer30":0})
        for offset,period,jitter,lead in ((200000,1000000,0,40000),(200000,999999,0,0),
                                         (960000,1000000,0,20000),(990000,1000000,0,0),
                                         (990000,1000000,100000,0),(11000,1000000,0,40000),
                                         (10999,1000000,0,0)):
            t=dict(peer(30,period=period,jitter=jitter),offset_ns=offset)
            self.assertEqual(solve(peers=[t],phase_search=cfg)["guard_choice"]["lead_ns"],lead)

    def test_guard_spanning_multiple_frames(self):
        for cap,lead,cost in ((164000,40000,164000),(163999,20000,84000)):
            cfg=dict(JOINT,guard_interference_ns={"peer30":cap})
            c=solve(peers=[peer(30,3900000,3100000,4000000)],phase_search=cfg)
            self.assertEqual(c["guard_choice"]["lead_ns"],lead)
            self.assertEqual(c["rt_analysis"]["peers"][0]["guard_demand_ns"],cost)

    def test_invalid_guard_limits(self):
        for bad in (None,{},{"unknown":0},{"peer90":-1},{"peer30":True},{"peer30":500001}):
            with self.assertRaises(ValueError):
                solve(phase_search=dict(JOINT,guard_interference_ns=bad))
        with self.assertRaises(ValueError):
            solve(phase_search=dict(SPEC,guard_interference_ns={"peer30":0}))

    def test_sparse_guard_schedule_against_enumeration(self):
        # The peer releases 10 us before one out of three LET boundaries.
        # With its 3 ms period and a response well below 1 ms only that
        # phase can overlap, including the wrap from phase 2 to phase 0.
        p=graph(3)
        for i,name in enumerate(("B","C"),1):
            p["tasks"].append(dict(p["tasks"][0],name=name,phase_us=i*1000))
            p["channels"].append(dict(name=name.lower(),producer=name,readers=[name],bytes=8))
        starts={0:[8800,8500,8700],20000:[6100,5900,5600],40000:[3400,3000,3100]}
        rows=[trial(x,v,0) for x,v in starts.items()]
        def score(v):
            return max(starts[x][i] for i,x in enumerate(v)),sum(v),max(v)
        for phase,limit in product(range(3),(0,21000,41000)):
            t=dict(peer(30,period=3000000),offset_ns=(phase*1000000-10000)%3000000)
            cfg=dict(JOINT,guard_interference_ns={"peer30":limit})
            model=policy(phase_search=cfg,peers=[t],task_wcet_ns=dict(A=10000,B=10000,C=10000),
                         gamma_milli=0,extra_cpu_ppm=28000)
            c=case(p,rows,model)
            def charge(x):
                return x+1000 if x else 0
            expected=min(score(v) for v in product(starts,repeat=3)
                         if charge(v[phase])<=limit and sum(map(charge,v))<=3*28000)
            actual=c["guard_choice"]["phase_lead_ns"]
            self.assertEqual(score(actual),expected)
            self.assertEqual(c["rt_analysis"]["peers"][0]["guard_demand_ns"],charge(actual[phase]))

    def test_constant_schedule_uses_the_original_worker(self):
        data=[trial(0,[9000],0),trial(40000,[4500],0)]
        g=case(example(),data,policy(phase_search=JOINT))["entry_guard"]
        self.assertTrue(g["uniform"])
        self.assertEqual(runner_source([],g),runner_source([],dict(lead_ns=40000)))
        with self.assertRaises(ValueError):
            runner_source([],dict(g,phase_lead_ns=[0,40000]))

    def test_storage_and_timing_share_the_same_response_budget(self):
        data=[trial(0,[9000]*3,0),trial(40000,[4500]*3,0)]
        ref=case(graph(),data,policy(phase_search=JOINT,ref_delta_ns=20))
        copy=case(graph(),data,policy(phase_search=JOINT,ref_delta_ns=200))
        self.assertEqual(ref["channels"][0]["storage"],"ref")
        self.assertEqual(copy["channels"][0]["storage"],"copy")
        for c in (ref,copy):
            self.assertEqual(c["guard_choice"]["phase_lead_ns"],[40000,0,0])
            bound=c["rt_analysis"]["peers"][1]["response_ns"]
            constrained=case(graph(),data,policy(phase_search=JOINT,
                ref_delta_ns=20 if c is ref else 200,peers=[peer(90),peer(30,bound-1)]))
            self.assertLess(constrained["rt_analysis"]["peers"][1]["response_ns"],bound)
            self.assertTrue(constrained["guard_choice"]["phase_lead_ns"]!=[40000,0,0] or
                            c["channels"][0]["storage"]!=constrained["channels"][0]["storage"])

    def test_next_frame_wrap_and_host_index(self):
        p = graph()
        data = [trial(0,[8500]*3,0), trial(40000,[4200]*3,0)]
        model = policy(phase_search=JOINT, extra_cpu_ppm=14000)
        with TemporaryDirectory() as tmp:
            profile = dict(kind="worker_guard_v4", opportunities=12000, max_uncovered_ppm=1000,
                           plan_sha256=digest(p), contract_sha256=digest(optimize(p)), candidates=data)
            out = Path(tmp)/"out"
            c = emit_versioned(p,out,"irq-budget",Budget(20000),1<<20,Path(tmp),
                               optimize=True,feedback=profile,guard_budget_ns=50000,rt_model=model)
            self.assertEqual(c["entry_guard"]["phase_lead_ns"], [40000,0,0])
            self.assertEqual(c["guard_choice"]["sum_lead_ns"],40000)
            a = c["rt_analysis"]
            t = a["worker_by_phase_ns"]
            self.assertEqual(a["worker_slack_ns"],min(1000000-t[0],1000000-t[1],960000-t[2]))
            host = (out/"run.c").read_text()
            for token in ["{40000ULL, 0ULL, 0ULL}", "next_tick % 3U", "r->due+PERIOD,n+1",
                          "if (!ahead) return;", "while (stamp() < due)"]:
                self.assertIn(token,host)
        self.assertNotIn("entry_guard",case(p,data,dict(model,extra_cpu_ppm=13666)))

    def test_observed_deadline_failure_is_not_certified(self):
        cfg = dict(JOINT,responses={"peer30":dict(observed_ns=411135,predicted_ns=283495)})
        data = [trial(0,[8400],0),trial(20000,[4000],0)]
        with self.assertRaisesRegex(InfeasiblePlan,"411135 ns exceeds deadline 390000 ns"):
            case(example(),data,policy(phase_search=cfg, peers=[peer(30,390000)]))
        c = case(example(),data,policy(phase_search=cfg))
        self.assertGreaterEqual(c["rt_analysis"]["peers"][1]["response_ns"],411135)
        with self.assertRaises(ValueError):
            case(example(),data,policy(phase_search=dict(JOINT,responses={"typo":{}})))

    def test_nonzero_phase_changes_previous_worker_deadline(self):
        p=graph(2)
        p["tasks"][0]["phase_us"]=1000
        data=[trial(0,[9000]*2,0),trial(40000,[4500]*2,0)]
        c=case(p,data,policy(phase_search=JOINT))
        self.assertEqual(c["guard_choice"]["phase_lead_ns"],[0,40000])
        cfg=dict(JOINT,responses={"worker":dict(observed_ns=970000,predicted_ns=970000)})
        self.assertNotIn("entry_guard",case(p,data,policy(phase_search=cfg)))

    def test_callback_envelopes_and_reliability(self):
        p=graph()
        data=[trial(0,[9000]*3,0),trial(20000,[5500]*3,0),trial(40000,[3000]*3,60)]
        c=case(p,data,policy(phase_search=JOINT))
        self.assertEqual(c["guard_choice"]["phase_lead_ns"],[20000,0,0])
        data[1]["callback_ns"]=20001
        self.assertNotIn("entry_guard",case(p,data,policy(phase_search=JOINT)))

    def test_phase_peak_matches_enumeration(self):
        # Two alternating jobs have identical reference costs. Enumerate every
        # lead vector independently, including the extra timer's CPU charge.
        p=graph(2)
        p["tasks"].append(dict(p["tasks"][0],name="B",phase_us=1000))
        p["channels"].append(dict(name="b",producer="B",readers=["B"],bytes=8))
        rng=random.Random(10041)
        for _ in range(15):
            starts={0:[9000,9000],20000:[rng.randrange(3500,8900) for i in range(2)],
                    40000:[rng.randrange(3500,8900) for i in range(2)]}
            cap=rng.choice([11000,21000,31500,50000])
            rows=[trial(k,v,0) for k,v in starts.items()]
            model=policy(phase_search=JOINT,task_wcet_ns={"A":10000,"B":10000},
                         extra_cpu_ppm=cap,gamma_milli=0)
            choice=case(p,rows,model)["guard_choice"]
            actual=choice["phase_lead_ns"]
            def score(v):
                return (max(starts[x][i] for i,x in enumerate(v)),sum(v),max(v))
            expected=min(score(v) for v in product(starts,repeat=2)
                         if sum(x+1000 for x in v if x)<=2*cap)
            self.assertEqual(score(actual),expected)
