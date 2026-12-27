"""Compare verified policy runs, without reusing holdout samples as calibration."""
import argparse
import csv
import hashlib
import json
import re
from pathlib import Path


def read(path):
    with path.open(newline="", encoding="utf8") as f:
        return list(csv.DictReader(f))


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write(path, rows):
    with path.open("w", newline="", encoding="utf8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)


def analyze(path, replay):
    _, load, name = path.name.split("-", 2)
    timings = read(replay / "event_timing.csv")
    arms = {}
    for stats in read(replay / "per_trial.csv"):
        arm = stats["arm"]
        if arm in arms or stats["workload"] != name or int(stats["completed"]) != 1:
            raise ValueError("expected one completed measurement per policy")
        b = path / "build" / name / arm
        plan = json.loads((b / "plan.json").read_text())
        trial = path / "formal" / ("r" + stats["round"]) / name / arm
        seconds = int(stats["seconds"])
        if seconds != 600:
            raise ValueError("formal test must last 600 seconds")
        log = (trial / "runner.log").read_text()
        ticks, cpu = re.findall(r"ticks=(\d+) cpu_us=(\d+)", log)[0]
        if int(ticks) * plan["batch_us"] != seconds * 1000000:
            raise ValueError("wrong duration")
        if float(stats["runner_cpu_pct"]) != round(int(cpu) / (seconds * 10000), 4):
            raise ValueError("CPU time differs from process log")
        arms[arm] = row = dict(case=name, pressure=load, batch_us=plan["batch_us"],
                               tasks=len(plan["tasks"]), arm=arm, order=int(stats["order"]),
                               lead_us=int(stats["worker_guard_ns"]) / 1000,
                               runner_sha=digest(b/"runner"), kernel_sha=digest(b/"kf_rosace.ko"),
                               data_sha=stats["data_sha256"], **{k:float(stats[k]) for k in (
                                   "read_max_us","write_max_us","read_tail_mean_us","write_tail_mean_us",
                                   "entry_max_us","irq_max_us","probe_max_us","runner_cpu_pct",
                                   "pressure_command_pct")}, **{k:int(stats[k]) for k in (
                                   "pressure_completions","guard_late","guard_skipped","task_misses",
                                   "batch_misses","publication_unobserved","omitted_commits",
                                   "probe_misses","read_over_60us","write_over_60us","irq_over_estimate_limit")})
        for d in ("read","write"):
            events = [e for e in timings if e["arm"] == arm and e["direction"] == d and int(e["samples"])]
            row[d+"_event_us"] = max(int(e["max_offset_ns"]) for e in events) / 1000
            row[d+"_spread_us"] = max(int(e["peak_to_peak_ns"]) for e in events) / 1000
            row[d+"_events_over_60us"] = sum(int(e["over_60us"]) for e in events)
    if set(arms) != {"baseline","guard80","auto"}:
        raise ValueError("incomplete comparison")
    for row in arms.values():
        row["identical_to"] = ",".join(other["arm"] for other in arms.values()
            if other is not row and all(other[k] == row[k] for k in ("runner_sha","kernel_sha")))
        row["matching_outputs"] = len({r["data_sha"] for r in arms.values()}) == 1
        base = arms["baseline"]
        for k in ("read_max_us","write_max_us","read_event_us","write_event_us",
                  "read_spread_us","write_spread_us","probe_max_us","pressure_completions"):
            row[k+"_change_pct"] = round(100 * (row[k]/base[k]-1), 4) if base[k] else None
        row["cpu_change_pp"] = round(row["runner_cpu_pct"] - base["runner_cpu_pct"], 5)
        row["cpu_review"] = row["cpu_change_pp"] > 100 * row["lead_us"]/row["batch_us"] + 0.5
        row["throughput_review"] = row["pressure_completions_change_pct"] < -5
        row["probe_review"] = (row["probe_max_us_change_pct"] > 10 and
                               row["probe_max_us"] - base["probe_max_us"] > 10)
    return list(arms.values())


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("root",type=Path)
    ap.add_argument("out",type=Path)
    ap.add_argument("--replayed",type=Path)
    args = ap.parse_args()
    results = []
    for folder in sorted(args.root.glob("test-*")):
        replay = args.replayed / folder.name if args.replayed else folder / "replay"
        results.extend(analyze(folder,replay))
    if not results:
        raise SystemExit("No comparisons")
    write(args.out,results)
