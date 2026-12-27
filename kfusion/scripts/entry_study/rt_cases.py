"""Export reproducible LLVM decisions for independent MILP cross-checks."""
import json
import random
import sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
from backend.synthesis.test_let_rt import policy, peer, trial, optimize, digest

rng=random.Random(4857)
cases=[]
for n in range(1,9):
    for gamma in (0,1000,1500,3000):
        periods=[4]+[rng.choice([1,2,4]) for _ in range(n-1)]
        offsets=[rng.randrange(t) for t in periods]
        sizes=[rng.choice([8,32,128,1024]) for _ in periods]
        plan=dict(batch_us=1000,tasks=[dict(name=f"t{i}",period_us=t*1000,
                  phase_us=offsets[i]*1000,let_us=t*1000) for i,t in enumerate(periods)],
                  channels=[dict(name=f"x{i}",producer=f"t{i}",readers=[f"t{i}"],
                                 bytes=s,reuse=False) for i,s in enumerate(sizes)])
        samples=[trial(0,[11000]*4,0)]+[trial(g,[rng.randrange(3500,9500) for _ in range(4)],0)
                                          for g in (20000,40000)]
        fb=dict(kind="worker_guard_v4",max_uncovered_ppm=1000,opportunities=12000,
                plan_sha256=digest(plan),contract_sha256=digest(optimize(plan)),candidates=samples)
        rt=policy(gamma_milli=gamma,entry_delta_ns=rng.randrange(200),ref_delta_ns=rng.randrange(60,190),
                  copy_delta_per_16_ns=rng.randrange(1,25),task_wcet_ns={f"t{i}":4000 for i in range(n)},
                  peers=[peer(90),peer(30,rng.choice([66000,80000,100000]))])
        ans=optimize(plan,rt_model=rt,feedback=fb,guard_budget_ns=50000)
        assert ans["selection"]["search_complete"]
        cases.append(dict(plan=plan,feedback=fb,model=rt,peak=ans["rt_analysis"]["robust_read_ns"],
                          lead=ans["guard_choice"]["lead_ns"],peers=ans["rt_analysis"]["peers"],
                          modes=[c["storage"] for c in ans["channels"]]))
Path(sys.argv[1]).write_text(json.dumps(cases,indent=2)+"\n")
