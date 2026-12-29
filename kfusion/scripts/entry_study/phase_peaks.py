"""Audit peer response peaks against planned prewake and measured LET intervals."""
import argparse
import gzip
import hashlib
from pathlib import Path
import platform
import struct
import subprocess

from phase_joint import csv_rows, obj, write


def overlap(left, right, start, end):
    return max(0, min(right, end)-max(left, start))


def exchange_peaks(plan, frames, row, phases, leads):
    """Locate the same logical event as the per-task report, including reused reads."""
    if any(int(row[k]) for k in ("unpublished","omitted","task_misses")):
        raise ValueError("this decomposition requires a complete publication history")
    readers = {t for c in plan["channels"] for t in c.get("readers",[])}
    producers = {c.get("producer") for c in plan["channels"]}
    step = plan["batch_us"]
    for direction, names, stamp in (("read",readers,4),("write",producers,3)):
        candidates = []
        for task in plan["tasks"]:
            if task["name"] not in names:
                continue
            start = task.get("phase_us",0)
            stop = len(frames)-1
            if direction=="write":
                start += task["let_us"]
                stop += 1
            for i in range(start//step,stop,task["period_us"]//step):
                candidates.append((frames[i][stamp]-frames[i][0],-i,task["name"]))
        peak, rev, _ = max(candidates)
        if peak!=int(row[direction+"_max_ns"]):
            raise ValueError("logical event replay mismatch")
        due,entry,start,pub,cap,_,elapsed = frames[-rev][:7]
        yield dict(pair=row["pair"],arm=row["arm"],round=row["round"],direction=direction,
                   tasks=" ".join(sorted(name for _,n,name in candidates if n==rev)),
                   peak_ns=peak,batch=-rev,phase=(-rev)%phases,
                   scheduled_lead_ns=leads[(-rev)%phases] if rev else 0,
                   entry_ns=entry-due,entry_to_exchange_ns=start-entry,
                   publish_ns=pub-start,capture_ns=cap-pub if direction=="read" else 0,
                   callback_ns=elapsed)


def audit(study, row, let_peaks):
    pair, arm, rnd = (row[key] for key in ("pair", "arm", "round"))
    case = pair.split("-", 1)[1]
    build = study/pair/"build"/case/arm
    path = study/pair/"formal"/("r"+rnd)/case/arm
    for dest, filename in ((build, "experiment-build.sha256"), (path, "sha256.txt")):
        subprocess.run(["sha256sum", "--quiet", "-c", filename], cwd=dest, check=True)
    manifest = obj(build/"measurement.json")
    contract = obj(build/"versioned_contract.json")
    period = manifest["target"]["batch_ns"]
    choice = contract["guard_choice"]
    phases = contract["hyperperiod_batches"]
    leads = choice.get("phase_lead_ns", [choice["lead_ns"]]*phases)
    raw = gzip.decompress((path/"trace.bin.gz").read_bytes())
    if hashlib.sha256(raw).hexdigest()!=row["trace_sha256"]:
        raise ValueError("wrong trace")
    frames = list(struct.iter_unpack(manifest["trace"]["format"], raw))
    first, last = frames[0][0], frames[-1][0]
    if any(t[0]!=first+i*period for i,t in enumerate(frames)):
        raise ValueError("nonperiodic LET clock")
    let_peaks.extend(exchange_peaks(obj(build/"plan.json"),frames,row,phases,leads))
    for label in ("monitor", "high"):
        samples = struct.iter_unpack("<4Q", gzip.decompress((path/(label+".bin.gz")).read_bytes()))
        jobs = [(end-due,due,wake,end) for due,wake,end,_ in samples if first<=due<last]
        response,due,wake,end = max(jobs)
        if response!=int(row[label+"_response_ns"]) or max(w-d for _,d,w,_ in jobs)!=int(row[label+"_wake_ns"]):
            raise ValueError("observer replay mismatch")
        # Locate the nearest nominal boundary to the release. Include the
        # previous frame and the drain in the interval sums, each counted once.
        index = (due-first+period//2)//period
        near = frames[index]
        planned = irq = window = 0
        for i in range(max(0,(due-first)//period-1),min(len(frames),(end-first)//period+2)):
            target, entry, _, _, _, finish, elapsed = frames[i][:7]
            ahead = leads[i%phases] if i else 0
            planned += overlap(due,end,target-ahead,target)
            irq += overlap(due,end,entry,entry+elapsed)
            window += overlap(due,end,target,finish)
        yield dict(pair=pair,arm=arm,round=rnd,observer=label,samples=len(jobs),
                   response_ns=response,release_to_wake_ns=wake-due,wake_to_end_ns=end-wake,
                   nearest_batch=index,phase=index%phases,lead_ns=leads[index%phases] if index else 0,
                   release_minus_boundary_ns=due-near[0],wake_minus_boundary_ns=wake-near[0],
                   end_minus_boundary_ns=end-near[0],planned_wait_overlap_ns=planned,
                   callback_overlap_ns=irq,let_boundary_to_finish_overlap_ns=window,
                   nearest_entry_ns=near[1]-near[0],nearest_finish_ns=near[5]-near[0])


if __name__=="__main__":
    if platform.machine()!="aarch64":
        raise SystemExit("run only on the board")
    cli=argparse.ArgumentParser()
    cli.add_argument("study",type=Path)
    cli.add_argument("out",type=Path)
    args=cli.parse_args()
    let_peaks=[]
    rows=[p for row in csv_rows(args.study/"per_trial.csv") for p in audit(args.study,row,let_peaks)]
    write(args.out/"peer_peaks.csv",rows)
    write(args.out/"exchange_peaks.csv",let_peaks)
