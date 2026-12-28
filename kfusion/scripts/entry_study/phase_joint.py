"""Board-only comparison of the legacy scalar optimizer and per-phase pass.

The caller supplies the read-only 67e67b2 experiment root. No old trial is
used as a new measurement. This driver never makes a scheduling decision.
"""
import argparse
import csv
import gzip
import hashlib
import json
import platform
import re
import struct
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from backend.synthesis.versioned_let import Budget, InfeasiblePlan
from backend.synthesis.versioned_irq import emit_versioned
from scripts.let_feedback import _replay


def obj(path):
    return json.loads(path.read_text())


def csv_rows(path):
    with path.open(newline="") as stream:
        return list(csv.DictReader(stream))


def write(path, rows):
    with path.open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def observed(pair, trials, prior):
    # Wake-up alone is NOT completion evidence for the old priority-95 probe.
    data = [r for r in trials if r["pair"]==pair and r["arm"]=="full"]
    if len(data)!=3 or not all(int(r["completed"]) for r in data):
        raise ValueError("incomplete reference trials")
    res = {}
    for key, column, prediction in (
        ("worker","worker_max_finish_us",prior["worker_response_ns"]),
        ("monitor40","low_response_us",next(p["response_ns"] for p in prior["peers"] if p["priority"]==40)),
    ):
        res[key] = dict(observed_ns=round(1000*max(float(r[column]) for r in data)),
                        predicted_ns=prediction)
    return res


def prepare(source, dst):
    decisions=[]
    trials=csv_rows(source/"trials.csv")
    for path in sorted((source/"calibration").glob("*.json")):
        pair=path.stem
        name=pair.split("-")[1]
        study=dst/pair
        plan=obj(source/"plans"/(name+".json"))
        old=obj(source/pair/"build"/name/"full/versioned_contract.json")
        model=obj(source/pair/"full.json")
        evidence=observed(pair,trials,old["rt_analysis"])
        for arm in ("scalar","joint"):
            spec=dict(step_ns=2000,max_probes=4)
            if arm=="joint":
                spec.update(per_phase=True,responses=evidence)
            build=study/"build"/name/arm
            try:
                c=emit_versioned(plan,build,"irq-budget",Budget(20000),old["pool_limit_bytes"],
                                 source/"plans",optimize=True,feedback=obj(path),
                                 guard_budget_ns=80000,rt_model=dict(model,phase_search=spec),
                                 max_cycles=300000)
            except InfeasiblePlan as error:
                if arm!="joint" or pair!="cpu-single":
                    raise
                print(pair,arm,"rejected",error,flush=True)
                decisions.append(dict.fromkeys(decisions[0],"") | dict(pair=pair,arm=arm,status="rejected"))
                continue
            choice=c["guard_choice"]
            a=c["rt_analysis"]
            schedule=choice.get("phase_lead_ns",[choice["lead_ns"]]*c["hyperperiod_batches"])
            compute=next(p for p in a["peers"] if p["priority"]==40)
            decisions.append(dict(pair=pair,arm=arm,status="proposed",
                phases=len(schedule),waits=sum(bool(t) for t in schedule),
                mean_lead_ns=round(sum(schedule)/len(schedule),3),
                schedule=" ".join(map(str,schedule)),same_exchange=choice["same_exchange"],
                predicted_read_ns=a["robust_read_ns"],predicted_write_ns=a["robust_write_ns"],
                low_response_ns=compute["response_ns"],worker_slack_ns=a["worker_slack_ns"],
                complete=c["layout_search"]["search_complete"]))
            print(pair,arm,decisions[-1],flush=True)
    write(dst/"choices.csv",decisions)
    if len(decisions)!=12 or [r["pair"] for r in decisions if r["status"]=="rejected"]!=["cpu-single"]:
        raise ValueError("expected exactly the known 411135 ns violation to fail closed")


def observers(path, first, last, period, deadline, bound):
    rows=list(struct.iter_unpack("<4Q",gzip.decompress(path.read_bytes())))
    if not rows[0][0]<=first<last<rows[-1][0]:
        raise ValueError("observer coverage")
    for i,(due,wake,end,_) in enumerate(rows):
        if due!=rows[0][0]+i*period or not due<=wake<=end:
            raise ValueError("observer timestamps")
    rows=[(wake-due,end-due) for due,wake,end,_ in rows if first<=due<last]
    return dict(wake_ns=max(x for x,_ in rows),response_ns=max(x for _,x in rows),
                misses=sum(x>deadline for _,x in rows),above_model=sum(x>bound for _,x in rows))


def report(study, seconds):
    rows=[]
    timings=[]
    for item in csv.DictReader((study/"matrix.tsv").read_text().splitlines(),delimiter="\t"):
        name,arm=item["case"],item["arm"]
        b=study/"build"/name/arm
        d=study/"formal"/("r"+item["round"])/name/arm
        for folder,listing in ((d,"sha256.txt"),(b,"experiment-build.sha256")):
            subprocess.run(["sha256sum","--quiet","-c",listing],cwd=folder,check=True)
        meta=obj(b/"measurement.json")
        step=meta["target"]["batch_ns"]
        count=seconds*10**9//step
        c=obj(b/"versioned_contract.json")
        leads=c["guard_choice"].get("phase_lead_ns",[c["guard_choice"]["lead_ns"]])
        if seconds*10**9%step or count%c["hyperperiod_batches"]:
            raise ValueError("partial cycle")
        events=[]
        result,raw,_=_replay(d,b,count,True,timing=events)
        frames=list(struct.iter_unpack(meta["trace"]["format"],raw))
        if not result["completed"] or len(frames)!=count+1:
            raise ValueError("incomplete LET execution")
        a=c["rt_analysis"]
        limits={p["priority"]:p for p in a["peers"]}
        values=dict(pair=study.name,arm=arm,round=item["round"],seconds=seconds)
        timings.extend(events)
        stats=re.search(r"guard_late=(\d+) guard_skipped=(\d+)",(d/"runner.log").read_text())
        if bool(max(leads))!=bool(stats):
            raise ValueError("generated guard differs from running program")
        values.update(guard_attempts=sum(bool(leads[k%len(leads)]) for k in range(1,count+1)),
                      guard_late=int(stats[1]) if stats else 0,guard_skipped=int(stats[2]) if stats else 0)
        for direction in ("read","write"):
            seq=[e for e in events if e["direction"]==direction and e["samples"]]
            values[direction+"_max_ns"]=max(e["max_offset_ns"] for e in seq)
            values[direction+"_over60"]=sum(e["over_60us"] for e in seq)
        for label,priority,period in (("high",95,997000),("monitor",40,1501000)):
            stats=observers(d/(label+".bin.gz"),frames[0][0],frames[-1][0],period,
                            limits[priority]["deadline_ns"],limits[priority]["response_ns"])
            values.update({label+"_"+k:v for k,v in stats.items()})
        if values["high_wake_ns"]!=round(result["probe_max_us"]*1000):
            raise ValueError("inconsistent high-priority trace")
        bounds=a.get("worker_by_phase_ns",[a["worker_response_ns"]])
        values.update(task_misses=result["task_misses"],omitted=result["omitted_commits"],
            unpublished=result["publication_unobserved"],irq_over=result["irq_over_estimate_limit"],
            worker_above_model=sum(t[5]-t[0]>bounds[i%len(bounds)] for i,t in enumerate(frames[:-1])),
            worker_max_ns=max(t[5]-t[0] for t in frames[:-1]),
            worker_late=sum(t[5]-t[0]>step-leads[(i+1)%len(leads)] for i,t in enumerate(frames[:-1])),
            irq_ns=max(t[6] for t in frames),entry_ns=max(t[1]-t[0] for t in frames),
            callback_elapsed_pct=round(100*sum(t[6] for t in frames[:-1])/(count*step),5),
            pressure_pct=result["pressure_command_pct"],
            trace_sha256=hashlib.sha256(raw).hexdigest(),
            runner_pct=csv_rows(d/"per_trial.csv")[0]["runner_cpu_utilization_pct"],
            data_sha256=result["data_sha256"],runner_sha256=hashlib.sha256((b/"runner").read_bytes()).hexdigest())
        rows.append(values)
    write(study/"joint.csv",rows)
    write(study/"events.csv",timings)
    if len({r["data_sha256"] for r in rows})!=1:
        raise ValueError("output mismatch")


if __name__=="__main__":
    if platform.machine()!="aarch64":
        raise SystemExit("run only on the target board")
    arg=argparse.ArgumentParser()
    arg.add_argument("source",type=Path)
    arg.add_argument("dst",type=Path)
    arg.add_argument("--seconds",type=int)
    args=arg.parse_args()
    if args.seconds:
        report(args.dst,args.seconds)
    else:
        prepare(args.source,args.dst)
