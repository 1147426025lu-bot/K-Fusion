"""Board-only ABBA comparisons with an optional per-peer interference cap.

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
from statistics import mean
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


def summarize(dst):
    """Pool maxima rather than averaging peaks. Keep all failed checks visible."""
    runs=[]
    totals=[]
    events=[]
    phases=[]
    first,second=("joint","bounded") if (dst/"guard-limit-ns").exists() else ("scalar","joint")
    if (dst/"refresh.json").exists():
        first,second="bounded","refreshed"
    if (dst/"multi.json").exists():
        first,second="bounded","multi"
    for path in sorted(dst.glob("*/joint.csv")):
        data=csv_rows(path)
        runs.extend(data)
        events.extend(dict(pair=path.parent.name,**r) for r in csv_rows(path.with_name("events.csv")))
        if path.with_name("phases.csv").exists():
            phases.extend(csv_rows(path.with_name("phases.csv")))
        expected=[("1",first),("1",second),("2",second),("2",first)]
        if (dst/"rounds").exists() and int((dst/"rounds").read_text())==3:
            expected.extend([("3",first),("3",second)])
            if path.parent.name.startswith("ipc-"):
                expected=[(n,first if arm==second else second) for n,arm in expected]
        if [(r["round"],r["arm"]) for r in data]!=expected:
            raise ValueError("incomplete or out-of-order paired comparison")
        if any(len({r[k] for r in data})!=1 for k in ("data_sha256","seconds")):
            raise ValueError("inconsistent outputs or exposure lengths")
        for arm in (first,second):
            part=[r for r in data if r["arm"]==arm]
            s=dict(pair=path.parent.name,arm=arm,seconds_each=data[0]["seconds"],runs=len(part))
            for key in ("read_max_ns","write_max_ns","high_wake_ns","high_response_ns",
                        "monitor_wake_ns","monitor_response_ns","worker_max_ns","entry_ns","irq_ns"):
                s[key]=max(int(r[key]) for r in part)
            for key in ("read_over60","write_over60","task_misses","omitted","unpublished",
                        "high_misses","monitor_misses","high_above_model","monitor_above_model",
                        "worker_above_model","worker_late","irq_over","guard_attempts","guard_late","guard_skipped"):
                s[key]=sum(int(r[key]) for r in part)
            for key in ("runner_pct","callback_elapsed_pct","pressure_pct"):
                s["mean_"+key]=round(mean(float(r[key]) for r in part),6)
            totals.append(s)
    if not totals:
        raise ValueError("missing measurements")
    write(dst/"across.csv",totals)
    write(dst/"per_trial.csv",runs)
    write(dst/"events.csv",events)
    if phases:
        write(dst/"phases.csv",phases)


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


def paired_trials(prior, pair, plan, shorter=False):
    """Join the measurements only. The pass decides which omissions to veto."""
    name=pair.split("-")[1]
    for arm in ("multi","bounded"):
        planned=prior/pair/"build"/name/arm/"plan.json"
        if not planned.exists():
            planned=prior/"plans"/(name+".json")
        if obj(planned)!=plan:
            raise ValueError("different task graph in paired study")
    runs=[r for r in csv_rows(prior/"per_trial.csv") if r["pair"]==pair]
    if (len(runs)!=6 or len({r["data_sha256"] for r in runs})!=1 or
        len({r["trace_sha256"] for r in runs})!=6 or any(int(r["seconds"])!=600 or
        any(int(r[k]) for k in ("task_misses","omitted","unpublished")) for r in runs)):
        raise ValueError("incomplete omission study")
    rows=[r for r in csv_rows(prior/"phases.csv") if r["pair"]==pair]
    indexed={(r["arm"],r["round"],r["phase"],r["direction"]):r for r in rows}
    if len(indexed)!=len(rows) or not indexed:
        raise ValueError("empty or duplicate phase measurements")
    result=[]
    for (arm,rnd,phase,direction),probe in indexed.items():
        if arm!="multi" or bool(int(probe["lead_ns"]))!=shorter:
            continue
        control=indexed["bounded",rnd,phase,direction]
        if shorter and int(control["lead_ns"])<=int(probe["lead_ns"]):
            continue
        if not int(control["lead_ns"]) or probe["active_batches"]!=control["active_batches"]:
            raise ValueError("mismatched guarded reference")
        record=dict(phase=int(phase),direction=direction,round=int(rnd),guarded_ns=int(control["peak_ns"]))
        if shorter:
            record.update(tested_lead_ns=int(probe["lead_ns"]),reference_lead_ns=int(control["lead_ns"]),
                          shortened_ns=int(probe["peak_ns"]))
        else:
            record.update(omitted_ns=int(probe["peak_ns"]))
        result.append(record)
    return result


def prepare(source, dst, guard_limit=None, refresh=None, multi=None, prior=None, profiles=None, shorter=None):
    decisions=[]
    arms=("scalar","joint") if guard_limit is None else ("joint","bounded")
    if multi is not None:
        if guard_limit is None or refresh:
            raise ValueError("multi comparison needs a fixed budget and shared profiles")
        arms=("bounded","multi")
    if prior and (not multi or "local_slack_ns" not in multi):
        raise ValueError("omission feedback requires local loss constraints")
    if shorter and not prior:
        raise ValueError("shortened schedule study needs the original omission study")
    if profiles and (not prior or not all((profiles/(k+"-shared4.json")).is_file() for k in ("cpu","ipc"))):
        raise ValueError("paired calibration requires both pressure profiles and a prior study")
    if refresh:
        if guard_limit is None:
            raise ValueError("compare calibrations under a fixed guard budget")
        arms=("bounded","refreshed")
    trials=csv_rows(source/"trials.csv")
    for path in sorted((source/"calibration").glob("*.json")):
        pair=path.stem
        if refresh and pair!=refresh[0]:
            continue
        name=pair.split("-")[1]
        if multi is not None and pair=="cpu-shared4":
            path=ROOT.parent/"results/phase-guard/refresh/refresh.json"
        if profiles and (profiles/(pair+".json")).is_file():
            candidate=profiles/(pair+".json")
            if any(obj(path)[k]!=obj(candidate)[k] for k in ("plan_sha256","contract_sha256","kind","max_uncovered_ppm")):
                raise ValueError("incompatible calibration")
            path=candidate
        study=dst/pair
        plan=obj(source/"plans"/(name+".json"))
        old=obj(source/pair/"build"/name/"full/versioned_contract.json")
        if refresh:
            before,after=obj(path),obj(refresh[1])
            if any(before[k]!=after[k] for k in ("plan_sha256","contract_sha256","kind","max_uncovered_ppm")):
                raise ValueError("refresh changed the task, exchange program or reliability threshold")
        model=obj(source/pair/"full.json")
        evidence=observed(pair,trials,old["rt_analysis"])
        for arm in arms:
            spec=dict(step_ns=2000,max_probes=4)
            if arm!="scalar":
                spec.update(per_phase=True,responses=evidence)
            if arm in ("bounded","refreshed","multi"):
                spec["guard_interference_ns"]={"monitor40":guard_limit,"probe95":model["guard_irq_ns"]}
            if arm=="multi":
                options=dict(multi)
                if prior and name=="shared4":
                    options["omission_trials"]=paired_trials(prior,pair,plan)
                    if shorter:
                        rows=paired_trials(shorter,pair,plan,True)
                        if rows:
                            options["shorter_trials"]=rows
                spec["multi_objective"]=options
            build=study/"build"/name/arm
            try:
                c=emit_versioned(plan,build,"irq-budget",Budget(20000),old["pool_limit_bytes"],
                                 source/"plans",optimize=True,feedback=obj(refresh[1] if arm=="refreshed" else path),
                                 guard_budget_ns=80000,rt_model=dict(model,phase_search=spec),
                                 max_cycles=300000)
            except InfeasiblePlan as error:
                if (prior and name=="shared4" and arm=="multi" and decisions[-1]["waits"]==0
                        and "no lead satisfies" in str(error)):
                    print(pair,arm,"rejected",error,flush=True)
                    decisions.append(dict.fromkeys(decisions[0],"") | dict(pair=pair,arm=arm,status="infeasible"))
                    continue
                if (arm=="scalar" or pair!="cpu-single" or
                        "411135 ns exceeds deadline 390000 ns at priority 40" not in str(error)):
                    raise
                print(pair,arm,"rejected",error,flush=True)
                decisions.append(dict.fromkeys(decisions[0],"") | dict(pair=pair,arm=arm,status="rejected"))
                continue
            choice=c["guard_choice"]
            if pair=="cpu-waters_chain" and arm=="joint" and guard_limit is None:
                for file in ("run.c","exchange.h","kf_rosace.c","jobs.c.inc"):
                    if (build/file).read_bytes()!=(build.parent/"scalar"/file).read_bytes():
                        raise ValueError("equal WATERS schedules should generate identical code")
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
            if guard_limit is not None:
                high=next(p for p in a["peers"] if p["priority"]==95)
                decisions[-1].update(monitor_guard_ns=compute.get("guard_demand_ns",""),
                    monitor_limit_ns=compute.get("guard_limit_ns",""),
                    probe_guard_ns=high.get("guard_demand_ns",""),
                    probe_limit_ns=high.get("guard_limit_ns",""),
                    guard_rejections=a["rejected_evaluations"].get("guard_interference",""))
            if multi is not None:
                decisions[-1].update(phase_peak_ns=max(choice["predicted_read_ns"],choice["predicted_write_ns"]),
                    reserved_ns=sum(x+model["guard_irq_ns"] for x in schedule if x),
                    storage=" ".join(t["storage"] for t in c["channels"]),
                    profile=choice["profile_sha256"])
                if arm=="multi":
                    base=decisions[-2]
                    ref=a["multi_objective"]["reference"]
                    if (base["profile"]!=decisions[-1]["profile"] or ref["reserved_per_cycle_ns"]!=base["reserved_ns"]
                        or ref["phase_peak_ns"]!=base["phase_peak_ns"] or
                        ref["robust_peak_ns"]!=max(base["predicted_read_ns"],base["predicted_write_ns"])):
                        raise ValueError("multi reference differs from the control")
                if prior:
                    decisions[-1]["protected"]=" ".join(map(str,a.get("multi_objective",{}).get("protected_phases",[])))
            print(pair,arm,decisions[-1],flush=True)
    if not decisions:
        raise ValueError("no matching calibration profiles")
    write(dst/"choices.csv",decisions)
    if refresh:
        if len(decisions)!=2 or any(x["status"]!="proposed" for x in decisions):
            raise ValueError("incomplete paired calibration study")
        (dst/"refresh.json").write_text(json.dumps(obj(refresh[1]),indent=2)+"\n")
        (dst/"guard-limit-ns").write_text(str(guard_limit)+"\n")
        return
    if len(decisions)!=12 or [r["arm"] for r in decisions if r["status"]=="rejected"]!=[x for x in arms if x!="scalar"]:
        raise ValueError("expected exactly the known 411135 ns violation to fail closed")
    if guard_limit is not None:
        (dst/"guard-limit-ns").write_text(str(guard_limit)+"\n")
    if multi is not None:
        (dst/"multi.json").write_text(json.dumps(multi,indent=2)+"\n")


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
    phases=[]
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
        if "shared4"==name and not any(result[k] for k in ("task_misses","omitted_commits","publication_unobserved")):
            plan=obj(b/"plan.json")
            for direction,stamp in (("read",4),("write",3)):
                subjects=({r for ch in plan["channels"] for r in ch["readers"]} if direction=="read"
                          else {ch["producer"] for ch in plan["channels"]})
                active=set()
                for task in plan["tasks"]:
                    if task["name"] not in subjects:
                        continue
                    begin=task.get("phase_us",0)+(task["let_us"] if direction=="write" else 0)
                    active.update(range(begin//plan["batch_us"],count+int(direction=="write"),
                                        task["period_us"]//plan["batch_us"]))
                maxima=[]
                for i in range(c["hyperperiod_batches"]):
                    ns=[k for k in range(i,count+1,c["hyperperiod_batches"]) if k in active]
                    if not ns:
                        continue
                    peak=max(ns,key=lambda k:frames[k][stamp]-frames[k][0])
                    t=frames[peak]
                    maxima.append(t[stamp]-t[0])
                    phases.append(dict(pair=study.name,arm=arm,round=item["round"],direction=direction,
                        phase=i,lead_ns=leads[i%len(leads)],active_batches=len(ns),peak_ns=maxima[-1],
                        peak_batch=peak,entry_ns=t[1]-t[0],after_entry_ns=t[stamp]-t[1]))
                if max(maxima)!=values[direction+"_max_ns"]:
                    raise ValueError("phase and logical task peaks disagree")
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
    if phases:
        write(study/"phases.csv",phases)
    if len({r["data_sha256"] for r in rows})!=1:
        raise ValueError("output mismatch")


if __name__=="__main__":
    if platform.machine()!="aarch64":
        raise SystemExit("run only on the target board")
    arg=argparse.ArgumentParser()
    arg.add_argument("source",type=Path)
    arg.add_argument("dst",type=Path)
    arg.add_argument("--seconds",type=int)
    arg.add_argument("--guard-limit-ns",type=int)
    arg.add_argument("--refresh",nargs=2,metavar=("PAIR","PROFILE"))
    arg.add_argument("--multi-slack-ns",nargs="+",type=int,metavar="NS")
    arg.add_argument("--refine-from",type=Path)
    arg.add_argument("--profiles",type=Path)
    arg.add_argument("--shorter-from",type=Path)
    arg.add_argument("--summary",action="store_true")
    args=arg.parse_args()
    if args.summary:
        summarize(args.dst)
    elif args.seconds:
        report(args.dst,args.seconds)
    else:
        refresh=(args.refresh[0],Path(args.refresh[1])) if args.refresh else None
        if args.multi_slack_ns and len(args.multi_slack_ns) not in (2,3):
            arg.error("--multi-slack-ns requires two or three tolerances")
        multi=(dict(zip(("robust_slack_ns","phase_slack_ns","local_slack_ns"),args.multi_slack_ns))
               if args.multi_slack_ns else None)
        prepare(args.source,args.dst,args.guard_limit_ns,refresh,multi,args.refine_from,args.profiles,args.shorter_from)
