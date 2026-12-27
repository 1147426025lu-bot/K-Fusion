"""Collect independently replayed trial tables and compare equivalent binaries."""
import csv
import gzip
import hashlib
import json
import struct
import sys
from collections import defaultdict
from pathlib import Path
from compare import read, write


def detailed(folder, dest, label):
    out = dest/label
    out.mkdir(parents=True,exist_ok=True)
    merged = defaultdict(list)
    for row in read(folder/(label+".csv")):
        case,env,arm = row["case"],row["pressure"],row["arm"]
        condition = "test-"+env+"-"+case
        orig = folder/label/condition
        replay = folder/("replay-"+label)/condition
        trial = orig/"formal"/"r1"/case/arm
        build = orig/"build"/case/arm
        frame = struct.Struct(json.loads((build/"measurement.json").read_text())["trace"]["format"])
        stats, = [r for r in read(replay/"per_trial.csv") if r["arm"]==arm]
        raw = gzip.decompress((trial/"trace.bin.gz").read_bytes())
        period = int(row["batch_us"])*1000
        t0 = frame.unpack_from(raw)[0]
        if t0 <= 0 or len(raw)//frame.size != int(stats["records"]):
            raise ValueError("incorrect frame count")
        n = int(stats["records"])-1
        publish = capture = total = 0
        for i,r in enumerate(frame.iter_unpack(raw)):
            if i:
                publish += r[3]-r[2]
            if i<n:
                capture += r[4]-r[3]
            total += r[6]
        due = int(stats["probe_peak_due_ns"])
        wake = int(stats["probe_peak_wake_ns"])
        lead = int(stats["worker_guard_ns"])
        next_tick = max(1,(due-t0)//period+1)
        target = t0+next_tick*period
        overlap = max(0,min(target,wake)-max(target-lead,due)) if next_tick<=n else 0
        row.update(stage=label,cycles=n, jobs=stats["jobs"],compiled_at=json.loads((build/"source.json").read_text())["commit"],
                   publish_stage_avg_us=round(publish/n/1000,6),capture_stage_avg_us=round(capture/n/1000,6),
                   callback_avg_us=round(total/(n+1)/1000,6),
                   callback_time_pct=round(total/6e9,6),probe_peak_irq_overlap_us=stats["probe_peak_irq_overlap_us"],
                   probe_peak_scheduled_wait_overlap_us=overlap/1000,
                   probe_peak_before_next_tick_us=(target-due)/1000,
                   start=(trial/"start.txt").read_text().strip())
        for key in ("by_task","event_timing","peak_breakdown","per_trial"):
            merged[key].extend(dict(pressure=env,**s) for s in read(replay/(key+".csv")) if s["arm"]==arm)
        merged["trials"].append(row)
    for key,rows in merged.items():
        write(out/(key+".csv"),rows)
    return merged["trials"]


def summarize(root,dest,stages):
    dest.mkdir(parents=True,exist_ok=True)
    all_rows = [row for s in stages for row in detailed(root,dest,s)]
    write(dest/"trials.csv",all_rows)
    pool = defaultdict(list)
    for row in all_rows:
        pool[row["case"],row["pressure"],row["runner_sha"],row["kernel_sha"]].append(row)
    pooled = []
    for (case,env,runner,kern),rows in pool.items():
        pooled.append(dict(case=case,pressure=env,lead_us=rows[0]["lead_us"],runs=len(rows),
                     labels=" ".join(r["stage"]+"/"+r["arm"] for r in rows),
                     cpu_avg=sum(float(r["runner_cpu_pct"]) for r in rows)/len(rows),
                     **{k:max(float(r[k]) for r in rows) for k in ("read_event_us","write_event_us",
                         "read_max_us","write_max_us","probe_max_us","irq_max_us")},
                     runner_sha=runner,kernel_sha=kern))
    write(dest/"bins.csv",pooled)
    for k in ("cycles","jobs","task_misses","batch_misses","read_over_60us","write_over_60us",
              "irq_over_estimate_limit","publication_unobserved","omitted_commits","probe_misses"):
        print(k,sum(int(r[k]) for r in all_rows))
    if not all(r["matching_outputs"]=="True" for r in all_rows):
        print("WARNING: output divergence")
    print("trials",len(all_rows),"binary/workload combinations",len(pool))


if __name__=="__main__":
    summarize(Path(sys.argv[1]),Path(sys.argv[2]),sys.argv[3:])
