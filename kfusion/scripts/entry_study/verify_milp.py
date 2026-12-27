"""Independent HiGHS oracle for the explicit, constrained-deadline fixtures.
The compiler never invokes this tool. These fixtures have one arrival of each
interferer in a response window and 2 operations per active self-edge.
"""
import itertools
import json
import sys
from pathlib import Path
import numpy as np
import scipy
from scipy.optimize import Bounds, LinearConstraint, milp


def check(case):
    plan,model=case["plan"],case["model"]
    samples=case["feedback"]["candidates"]
    n=len(plan["tasks"])
    # x = [binary channel copies, binary choice of one lead, epigraph z].
    dim=n+len(samples)+1
    e=np.eye(dim)
    onehot=sum(e[n:-1])
    z=e[-1]
    lead=sum(s["lead_ns"]*e[n+i] for i,s in enumerate(samples))
    wakeup=sum(e[n+1:-1])*model["guard_irq_ns"]
    gamma=model["gamma_milli"]/1000
    scenarios=set(itertools.permutations(min(1,max(0,gamma-i)) for i in range(3)))
    low=model["peers"][1]
    A=[onehot,-onehot,lead+wakeup]
    b=[1,-1,model["extra_cpu_ppm"]]
    # Row costs are independently constructed from the raw periodic task graph.
    for p in range(4):
        active=[i for i,t in enumerate(plan["tasks"])
                if (p*1000-t["phase_us"])%t["period_us"]==0]
        copies=sum((e[i] for i in active),np.zeros(dim))
        units=sum((((plan["channels"][i]["bytes"]+15)//16)*e[i] for i in active),np.zeros(dim))
        refs=len(active)*onehot-copies
        nominal=(96*n+320*len(active))*onehot+64*units
        start=sum(s["phase_start_max_ns"][p]*e[n+i] for i,s in enumerate(samples))
        displacement=sum((max(s["phase_start_max_ns"])+model["entry_delta_ns"])*e[n+i]
                         for i,s in enumerate(samples))-start
        compute=model["worker_overhead_ns"]+sum(model["task_wcet_ns"][f"t{i}"] for i in active)
        for a,r,c in scenarios:
            cost=nominal+2*r*model["ref_delta_ns"]*refs+2*c*model["copy_delta_per_16_ns"]*units
            A.extend([start+cost+a*displacement-z,cost,cost+lead+wakeup])
            b.extend([0,8000,low["deadline_ns"]-12000-compute-10000])
    result=milp(c=z,integrality=np.ones(dim),bounds=Bounds(np.zeros(dim),np.r_[np.ones(dim-1),1000000]),
                constraints=LinearConstraint(A,-np.inf,b),options={"mip_rel_gap":0})
    if not result.success or result.mip_gap>0:
        raise ValueError(result.message)
    opt=round(result.fun)
    x=np.array([int(m=="copy") for m in case["modes"]]+
               [int(case["lead"]==s["lead_ns"]) for s in samples]+[case["peak"]])
    if np.max(np.asarray(A)@x-b)>1e-6 or case["peak"]!=opt:
        raise ValueError((n,gamma,opt,case["peak"]))
    return dict(channels=n,gamma=gamma,llvm_ns=case["peak"],highs_ns=opt,lead_ns=case["lead"])


if __name__=="__main__":
    cases=json.loads(Path(sys.argv[1]).read_text())
    results=[check(case) for case in cases]
    assert len(results)==32
    print(json.dumps(dict(scipy=scipy.__version__,solver="HiGHS",matches=len(results),cases=results),indent=2))
