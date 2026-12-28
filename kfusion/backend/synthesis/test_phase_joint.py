"""Exact small phase/CPU oracles and response evidence regression cases."""
from itertools import product
from pathlib import Path
from tempfile import TemporaryDirectory
import random
import unittest

from .test_let_phase import case, policy, peer, trial, example, SPEC, optimize, digest
from .versioned_let import Budget, InfeasiblePlan
from .versioned_irq import emit_versioned, runner_source

JOINT = dict(SPEC, per_phase=True)


def graph(period=3):
    g = example()
    g["tasks"][0].update(period_us=period*1000, let_us=period*1000)
    return g


class PhaseJoint(unittest.TestCase):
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
