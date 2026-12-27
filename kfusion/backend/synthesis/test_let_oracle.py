"""Small, independent enumeration of minimax LET plans for regression testing."""
import itertools
import random
import statistics
import unittest

from .let_joint_pass import digest
from .test_let_joint import optimize, example


def upper(count, n):
    # Independent reference via the score inequality, not the closed form.
    z = statistics.NormalDist().inv_cdf(.95)
    lo, hi = count/n, 1.0
    for _ in range(70):
        mid = (lo+hi)/2
        if n*mid-count > z*(n*mid*(1-mid))**.5:
            hi = mid
        else:
            lo = mid
    return hi*1e6


def trial(lead, starts, late):
    return dict(lead_ns=lead, entry_ns=max(starts)-100,read_ns=max(starts)+500,
                write_ns=max(starts)+350,phase_start_max_ns=starts,guard_late=late,
                guard_skipped=0,failed=0,callback_ns=4000,probe_ns=60000)


class Oracle(unittest.TestCase):
    def test_upper_endpoint_at_extremes_and_small_samples(self):
        plan = example()
        for count,n in ((0,24),(0,6000),(2,6000),(5,12000),(42,12000),(12000,12000)):
            profile = dict(kind="worker_guard_v4",max_uncovered_ppm=1000,
                           opportunities=n,plan_sha256=digest(plan),contract_sha256=digest(optimize(plan)),
                           candidates=[trial(0,[9000],0),trial(32000,[5000],count)])
            choice = optimize(plan,feedback=profile,guard_budget_ns=32000)["guard_choice"]
            score, = choice["coverage_by_lead"]
            self.assertAlmostEqual(score["wilson_upper_ppm"],upper(count,n),places=5)
            self.assertEqual(choice["lead_ns"],32000 if upper(count,n)<=1000 else 0)

    def test_exhaustive_explicit_channels(self):
        # Distinct explicit self-edges imply no packing, no shared schedule checks
        # and no reusable snapshots. Enumerate every copy/reference bit and lead.
        rng = random.Random(3981)
        for n,rep in itertools.product(range(1,9),range(3)):
            periods = [4]+[rng.choice((1,2,4)) for _ in range(n-1)]
            offsets = [rng.randrange(k) for k in periods]
            sizes = [rng.choice((8,24,72,512,1024)) for _ in periods]
            plan = dict(batch_us=2000,tasks=[
                dict(name=f"t{i}",period_us=p*2000,let_us=p*2000,phase_us=offsets[i]*2000)
                for i,p in enumerate(periods)],channels=[
                dict(name=f"x{i}",producer=f"t{i}",readers=[f"t{i}"],bytes=s,reuse=False)
                for i,s in enumerate(sizes)])
            cases = [trial(0,[11000]*4,0)] + [
                trial(lead,[rng.randrange(3000,9500) for _ in range(4)],rng.randrange(10))
                for lead in (32000,56000,80000)]
            profile = dict(kind="worker_guard_v4",max_uncovered_ppm=1000,
                           opportunities=12000,plan_sha256=digest(plan),contract_sha256=digest(optimize(plan)),
                           candidates=cases)
            # Compare the objective, not the identity of tied plans.
            scores = []
            for c in cases:
                if c["lead_ns"] and upper(c["guard_late"],12000)>1000:
                    continue
                for bits in itertools.product((0,1),repeat=n):
                    labels = [160+b*32*((s+15)//16) for s,b in zip(sizes,bits)]
                    cost = [sum(v for v,p,o in zip(labels,periods,offsets) if t%p==o)
                            for t in range(4)]
                    read = [96*n+2*v for v in cost]
                    write = [48*n+v for v in cost]
                    if max(read)+12000 > 20000:
                        continue
                    scores.append((max(x+y for x,y in zip(read,c["phase_start_max_ns"])),
                                   max(read),c["lead_ns"],max(read)+max(write),-sum(bits),
                                   sum((2+b)*size for b,size in zip(bits,sizes))))
            result = optimize(plan,feedback=profile,guard_budget_ns=80000)
            choice = result["guard_choice"]
            self.assertTrue(result["selection"]["search_complete"])
            actual = (choice["predicted_read_ns"],result["max_estimated_read_ns"]-12000,
                      choice["lead_ns"],result["max_estimated_read_ns"]+result["max_estimated_write_ns"]-24000,
                      -sum(c["storage"]=="copy" for c in result["channels"]),result["payload_bytes"])
            self.assertEqual(actual,min(scores),(n,rep))
