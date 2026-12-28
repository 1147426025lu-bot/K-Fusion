"""Replay frozen tree-level feedback without executing the generated program."""
import csv,json,os,sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
from backend.synthesis.versioned_irq import emit_versioned
from backend.synthesis.versioned_let import Budget
from backend.synthesis.let_joint_pass import digest

study=Path(sys.argv[1])
dest=Path(sys.argv[2])
dest.mkdir(parents=True,exist_ok=False)
rows=[]
read=lambda p:json.loads(p.read_text())
for file in sorted((study/"calibration").glob("*.json")):
    pair=file.stem
    name=pair.split("-")[1]
    plan=read(study/"plans"/(name+".json"))
    target=study/pair/"build"/name/"full"
    model=read(study/pair/"full.json")
    data=read(file)
    old=read(target/"versioned_contract.json")
    assert old["guard_choice"]["profile_sha256"]==digest(data)
    outputs={}
    for policy in ("original","phase"):
        config=model if policy=="original" else dict(model,phase_search=dict(step_ns=2000,max_probes=4))
        out=dest/pair/policy
        c=emit_versioned(plan,out,"irq-budget",Budget(20000),old["pool_limit_bytes"],study/"plans",
                         optimize=True,feedback=data,guard_budget_ns=80000,
                         rt_model=config,max_cycles=300000)
        if policy=="original":
            filename="versioned_contract.json"
            assert (target/filename).read_bytes()==(out/filename).read_bytes(),pair
        c=read(out/"versioned_contract.json")
        for f in ("jobs.c.inc","exchange.h","kf_rosace.c"):
            assert (target/f).read_bytes()==(out/f).read_bytes(),(pair,f)
        outputs[policy]=c
    t=c["rt_analysis"]
    search=t["phase_search"]
    result=dict(case=pair,old_ns=old["guard_choice"]["lead_ns"],new_ns=c["guard_choice"]["lead_ns"],
            grid_limit_ns=search["grid_limit_ns"],next_ns=" ".join(map(str,search["next_calibration_ns"])),
            head_ns=t["head_cost_ns"],response_ns=t["peers"][1]["response_ns"],
            worker_bound_ns=t["worker_response_ns"],phase=t["worker_critical_phase"],
            predicted_read_ns=t["robust_read_ns"],predicted_write_ns=t["robust_write_ns"],
            profile_sha256=digest(data))
    rows.append(result)
    print(pair,result["old_ns"],result["new_ns"],result["grid_limit_ns"],result["next_ns"],flush=True)
assert len(rows)==6
with (dest/"comparison.csv").open("w",newline="") as f:
    w=csv.DictWriter(f,fieldnames=rows[0].keys(),lineterminator="\n")
    w.writeheader()
    w.writerows(rows)
