#!/usr/bin/env python3
"""Replay W5's standard 10 s schedule independently. All times are ns."""
from pathlib import Path
import collections
import csv
import re
import struct
import sys

ROW = struct.Struct("<QQ3q3I4B")
Q = 1 << 32

def q(x):
    return int(x * Q + .5)

def mul(a, b):
    return (a * b) >> 32

def reference(commit):
    sensors = list(map(q, [48.5, 49.2, 50.1, 49.8]))
    weights = list(map(q, [.25, .25, .30, .20]))
    alarm = pid = integral = previous = nv = np = 0
    temp = q(48)
    for t in range(0, 10000, 5):
        def event(job, write=0):
            return (t * 1000000 + write * commit * 1000, alarm, temp, pid,
                    np, nv, np, job, write)
        if t % 20 == 5:
            yield event(2)
        yield event(3)
        if t % 100 == 0:
            yield event(4)
        if t % 10 == 0:
            drift = mul(q(.02), q(t % 5 - 2))
            temp = sum(mul(a, b) for a, b in zip(sensors, weights)) + mul(drift, q(.1))
            sensors[t % 4] += drift
            nv += 1
            yield event(1, 1)
        if t % 20 == 5:
            error = q(50) - temp
            integral += mul(error, q(.05))
            pid = min(q(100), max(0, mul(error, q(1.2)) + integral + mul(error - previous, q(.01))))
            previous = error
            alarm = int(temp > q(55) or temp < q(42))
            np += 1
            yield event(2, 1)

def verify(root):
    commit = int(re.search(r"COMMIT_US (\d+)", (root/"layout.h").read_text())[1])
    expected = list(reference(commit))
    results = []
    for r in range(1, 7):
        for mode in (1 - r % 2, r % 2):
            base = root / f"r{r}-m{mode}"
            lines = base.with_suffix(".txt").read_text().splitlines()
            report = dict(s.split("=") for s in lines[0].split())
            errors = collections.Counter()
            for k,v in dict(irq=mode, cpu=3, slots="11500/11500", samples="4100/4100",
                            misses=0, dropped=0, windows=0, wrong_cpu=0, aborted=0).items():
                if report.get(k) != str(v):
                    errors[k] += 1
            for j,n in enumerate([10000, 1000, 500, 2000, 100, 20]):
                if not lines[j+1].endswith(f" runs={n} over=0"):
                    errors["jobs"] += 1
            rows = list(ROW.iter_unpack(base.with_suffix(".bin").read_bytes()))
            if len(rows) != len(expected):
                errors["length"] += 1
            start = rows[0][0] if rows else 0
            peaks = [0, 0]
            counts = [0, 0]
            hard = 0
            for i, (target,done,a,b,c,va,vb,vc,j,w,h,ok) in enumerate(rows):
                if i >= len(expected) or (target-start,a,b,c,va,vb,vc,j,w) != expected[i]:
                    errors["replay"] += 1
                if h != mode:
                    errors["context"] += 1
                hard += h
                if not ok:
                    errors["not_committed"] += 1
                    continue
                if done < target:
                    errors["early"] += 1
                peaks[w] = max(peaks[w], abs(done-target))
                counts[w] += 1
            row = dict(round=r, irq=mode, reads=counts[0], writes=counts[1],
                       hard=hard, read_max_ns=peaks[0], write_max_ns=peaks[1],
                       missed=report["misses"], windows=report["windows"],
                       errors=str(dict(errors)) if errors else "")
            print(base.name, peaks, row["errors"])
            results.append(row)
    with (root/"summary.csv").open("w", newline="") as f:
        table = csv.DictWriter(f, fieldnames=list(results[0]))
        table.writeheader()
        table.writerows(results)
    for mode in (0,1):
        print("mode", mode, *(max(x[key] for x in results if x["irq"]==mode)
                              for key in ("read_max_ns", "write_max_ns")))
    return int(any(x["errors"] for x in results))

if __name__ == "__main__":
    sys.exit(verify(Path(sys.argv[1])))

