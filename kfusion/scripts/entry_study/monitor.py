"""Cross-check both independent real-time observers against the measurement period."""
import csv
import gzip
import hashlib
import json
import struct
import sys
from pathlib import Path


def overlap(left, right, start, end):
    return max(0, min(right, end)-max(left, start))


def locate(frames, due, finish, lead):
    # Scheduled intervals only. No claim of uninterrupted CPU occupancy.
    result = dict(wait=0, callback=0, after_callback=0)
    for i, (target, irq, _, _, _, done, length, *_) in enumerate(frames):
        if i:
            result["wait"] += overlap(due, finish, target-lead, target)
        result["callback"] += overlap(due, finish, irq, irq+length)
        result["after_callback"] += overlap(due, finish, irq+length, done)
    return {f"low_peak_{name}_overlap_us": t/1000 for name, t in result.items()}


def measure(root):
    with (root/"replay/per_trial.csv").open(newline="") as f:
        trials=list(csv.DictReader(f))
    expected={(str(i),a) for i in (1,2) for a in ("auto","guard80","baseline")}
    if len(trials)!=6 or {(t["round"],t["arm"]) for t in trials} != expected:
        raise ValueError("expected two rounds of three policies")
    if len({r["data_sha256"] for r in trials})!=1 or any(
            int(t["completed"])!=1 or int(t["seconds"])!=60 for t in trials):
        raise ValueError("incomplete or divergent outputs")
    auto=json.loads((root/"build/waters_chain/auto/versioned_contract.json").read_text())
    peers={p["priority"]:p for p in auto["rt_analysis"]["peers"]}
    for r in trials:
        run=root/"formal"/("r"+r["round"])/r["workload"]/r["arm"]
        compressed=(run/"monitor.bin.gz").read_bytes()
        digest=hashlib.sha256(compressed).hexdigest()
        if digest+"  monitor.bin.gz" not in (run/"sha256.txt").read_text().splitlines():
            raise ValueError("damaged monitor archive")
        trace=json.loads((root/"build"/r["workload"]/r["arm"]/"measurement.json").read_text())
        frames=list(struct.iter_unpack(trace["trace"]["format"],
                                      gzip.decompress((run/"trace.bin.gz").read_bytes())))
        start=frames[0][0]
        end=start+(int(r["records"])-1)*trace["target"]["batch_ns"]
        if len(frames)!=int(r["records"]) or frames[-1][0]!=end:
            raise ValueError("incomplete trace")
        delays=[]
        responses=[]
        samples=list(struct.iter_unpack("<4Q",gzip.decompress(compressed)))
        if not samples[0][0]<=start<end<samples[-1][0]:
            raise ValueError("monitor did not cover the measurement interval")
        for i,(due,wake,finish,value) in enumerate(samples):
            if due!=samples[0][0]+i*1501000 or not due<=wake<=finish:
                raise ValueError("bad timestamps")
            if i%1000==0:
                v=i+1
                for _ in range(512):
                    v ^= (v<<13)&0xffffffffffffffff
                    v ^= v>>7
                    v ^= (v<<17)&0xffffffffffffffff
                if value!=v:
                    raise ValueError("monitor computation mismatch")
            if start<=due<end:
                delays.append(wake-due)
                responses.append(finish-due)
        bound=peers[40]["response_ns"] if r["arm"]=="auto" else None
        peak=max((s for s in samples if start<=s[0]<end),key=lambda s:s[2]-s[0])
        lead=int(r["worker_guard_ns"])
        if bound is not None and lead!=auto["guard_choice"]["lead_ns"]:
            raise ValueError("runtime guard differs from solver")
        yield dict(round=r["round"],arm=r["arm"],lead_ns=r["worker_guard_ns"],
                   read_max_us=r["read_max_us"],write_max_us=r["write_max_us"],
                   cpu_pct=r["runner_cpu_pct"],high_wake_us=r["probe_max_us"],
                   high_wake_above_response_model=(float(r["probe_max_us"])*1000>peers[95]["response_ns"]
                                                   if bound is not None else ""),
                   low_wake_us=max(delays)/1000,low_samples=len(delays),low_response_us=max(responses)/1000,
                   low_deadline_misses=sum(t>peers[40]["deadline_ns"] for t in responses),
                   low_response_above_model=sum(t>bound for t in responses) if bound is not None else "",
                   low_response_model_us=bound/1000 if bound is not None else "",
                   low_peak_due_ns=peak[0],low_peak_wake_us=(peak[1]-peak[0])/1000,
                   low_peak_compute_elapsed_us=(peak[2]-peak[1])/1000,
                   **locate(frames,peak[0],peak[2],lead),
                   worker_max_finish_us=max(row[5]-row[0] for row in frames[:-1])/1000,
                   worker_limit_us=(trace["target"]["batch_ns"]-lead)/1000,
                   worker_above_model=sum(row[5]-row[0]>auto["rt_analysis"]["worker_response_ns"]
                                          for row in frames[:-1]) if bound is not None else "",
                   worker_after_wait_start=sum(row[5]-row[0]>trace["target"]["batch_ns"]-lead
                                               for row in frames[:-1]))


if __name__=="__main__":
    results=list(measure(Path(sys.argv[1])))
    out=csv.DictWriter(sys.stdout,fieldnames=results[0].keys(),lineterminator="\n")
    out.writeheader()
    out.writerows(results)
