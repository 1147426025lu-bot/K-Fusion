"""Summarize and validate five identical-duration ROSACE runs."""
import argparse
import csv
from dataclasses import dataclass
import hashlib
import json
from math import isfinite
from pathlib import Path
import re
import struct
import subprocess
import sys

FRAME = struct.Struct("<6Q17d")
SIGNALS = struct.Struct("<17d")
N = 120_000
PERIOD_NS = 5_000_000
WINDOW_NS = 60_000
LABELS = (
    "计算线程复制", "集中服务线程复制", "集中服务线程零拷贝",
    "硬中断复制", "硬中断零拷贝",
)
CHECKER_SHA = "9d734e574baf9284ac82eef1fbe11478f16d6d713b7e6fa9c37ad15604436a9d"
REFERENCE_SHA = "fec1f4853d8fd172daa7787eb3ad1d049ba77d4e8c43a21c6a606293c871d09e"


@dataclass(frozen=True)
class RunSpec:
    cycles: int
    period_ns: int
    window_ns: int
    frame: struct.Struct
    signals: struct.Struct
    modes: tuple
    tasks: dict | None
    control_indices: tuple
    sample_cycles: int
    onera_cycles: int
    reference_sha: str | None

    @classmethod
    def from_manifest(cls, manifest):
        trace = manifest["trace"]
        names = trace["signals"]
        target = manifest["target"]
        analysis = manifest["analysis"]
        cycles = manifest["experiment"]["cycles"]
        require(trace["timestamps"] == ["due", "irq", "begin", "pub", "cap", "finish"],
                "unsupported timestamp layout")
        require(trace["format"] == f"<{len(trace['timestamps'])}Q{len(names)}d",
                "unsupported frame layout")
        return cls(cycles, target["batch_ns"], analysis["window_ns"],
                   struct.Struct(trace["format"]), struct.Struct(f"<{len(names)}d"),
                   tuple(m["label"] for m in manifest["modes"]),
                   {t["name"]: t for t in manifest["tasks"]},
                   tuple(names.index(s) for s in manifest["control"]["signals"]),
                   manifest["control"]["sample_cycles"], analysis["onera_cycles"],
                   analysis["reference_sha256"].get(str(cycles)))


# Keep the original script entry point available for existing evidence packages.
LEGACY_SPEC = RunSpec(N, PERIOD_NS, WINDOW_NS, FRAME, SIGNALS, LABELS, None,
                      (4, 1, 3, 2, 0, 13, 14), 4, N, REFERENCE_SHA)


def require(condition, message):
    if not condition:
        raise ValueError(message)


def write_csv(path, rows):
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def pressure_summary(path, start, end):
    active = []
    beginning = None
    for line in path.read_text().splitlines():
        if line.startswith("P_START "):
            require(beginning is None, f"{path} unmatched pressure start")
            beginning = float(line.split()[1])
        elif line.startswith("P_END "):
            _, stamp, status = line.split()
            require(beginning is not None and status == "0", f"{path} pressure failure")
            stamp = float(stamp)
            if beginning < end and stamp > start:
                active.append((max(beginning, start), min(stamp, end)))
            beginning = None
    require(beginning is None and active, f"{path} missing pressure entries")
    edges = [start] + [v for item in active for v in item] + [end]
    largest_gap = max(edges[i+1] - edges[i] for i in range(0, len(edges)-1, 2))
    coverage = sum(b-a for a, b in active) / (end-start)
    return len(active), 100*coverage, 1000*largest_gap


def task_summary(path, recorded, period_count=N, spec=LEGACY_SPEC):
    with path.open(newline="", encoding="utf-8") as f:
        tasks = list(csv.DictReader(f))
    names = {t["task"] for t in tasks}
    expected_names = set(spec.tasks) if spec.tasks else names
    require(len(tasks) == (len(spec.tasks) if spec.tasks else 11) and
            len(names) == len(tasks) and names == expected_names,
            f"{path} incorrect task set")
    jobs = misses = unobserved = 0
    for t in tasks:
        period = int(t["period_ns"])
        deadline = int(t["deadline_ns"])
        task = spec.tasks[t["task"]] if spec.tasks else None
        valid = (period == task["period_ns"] and deadline == task["deadline_ns"]
                 if task else period in (5_000_000, 10_000_000, 20_000_000) and deadline == period)
        require(valid,
                f"{path} invalid task timing")
        n = int(t["jobs"])
        late = int(t["logical_misses"])
        missing = int(t["publication_unobserved"])
        finish = int(t["max_finish_delay_ns"])
        lateness = int(t["max_lateness_ns"])
        period_ticks = period // spec.period_ns
        phase_ticks = task["phase_ns"] // spec.period_ns if task else 0
        expected = max(0, (min(recorded, period_count) - phase_ticks + period_ticks-1) // period_ticks)
        require(n == expected and 0 <= late <= n and 0 <= missing <= n and
                lateness == max(0, finish-deadline) and bool(lateness) == bool(late),
                f"{path} inconsistent task statistics for {t['task']}")
        jobs += n
        misses += late
        unobserved += missing
    return dict(task_jobs=jobs, task_logical_misses=misses, task_publication_unobserved=unobserved)


def summarize(directory, output, checker, start, end, status, mode, pressure_alive, spec=LEGACY_SPEC):
    cycles = spec.cycles
    tick_s = 1e9 / spec.period_ns
    group = directory / f"group-{mode}"
    aid = chr(ord("A") + mode)
    row = dict(group=aid, process_status=status, mode=spec.modes[mode],
               wrapper_wall_s=round(end-start, 3), pressure_intervals=0,
               pressure_command_coverage_pct=None, pressure_max_gap_ms=None,
               start_temp_c=None, end_temp_c=None, throttle_pre=None, throttle_post=None,
               frequency_pre_khz=None, frequency_post_khz=None, periods_recorded=None,
               measured_duration_s=None, max_read_us=None, max_write_us=None,
               read_over=None, write_over=None, over_either=None, missed_batches=None,
               max_complete_us=None, peak_read_tick=None, read_peak_timer_us=None,
               read_peak_start_us=None, peak_write_tick=None, proc_pct=None,
               signal_sha256=None, reference_match=None, P2_pct=None,
               P4_pct=None, altitude_peak_m=None, altitude_final_m=None,
               settle_50m_s=None, max_airspeed_error_mps=None,
               min_vertical_speed_mps=None, onera_pass=None, trace_records=None,
               failure_reason=None, failure_boundary=None, failure_errno=None,
               task_jobs=None, task_logical_misses=None, task_publication_unobserved=None)
    if pressure_alive == 0:
        count, fraction, gap = pressure_summary(group/"pressure.log", start, end)
        row.update(pressure_intervals=count, pressure_command_coverage_pct=round(fraction, 3),
                   pressure_max_gap_ms=round(gap, 3))
    for side in ("pre", "post"):
        items = (group/f"{side}.txt").read_text().splitlines()
        if items and items[0].startswith("throttled="):
            row[f"throttle_{side}"] = items[0].split("=")[1]
        if len(items) >= 2 and all(x.isdecimal() for x in items[-2:]):
            row["start_temp_c" if side == "pre" else "end_temp_c"] = int(items[-2])/1000
            row[f"frequency_{side}_khz"] = int(items[-1])
    run_log = (group/"runner.log").read_text()
    trace_path = group/"trace.bin"
    if status:
        failure = re.search(
            r"^run_status=failed reason=(\w+) boundary=(\d+) records=(\d+) errno=(\d+)$",
            run_log, re.M,
        )
        # Older runners and external termination may leave no saved trace.
        if failure is None:
            return row
        reason, boundary, count, error = failure.groups()
        boundary, count, error = int(boundary), int(count), int(error)
        require(0 <= boundary <= cycles and count == boundary + (reason == "batch_late"),
                f"{aid} inconsistent failure metadata")
        row.update(failure_reason=reason, failure_boundary=boundary, failure_errno=error)
    else:
        count = cycles+1
    raw = trace_path.read_bytes()
    require(len(raw) == count*spec.frame.size, f"{aid} unexpected trace size")
    row.update(trace_records=count, periods_recorded=min(count,cycles))
    task_path = trace_path.with_suffix(".bin.tasks.csv")
    if task_path.exists():
        row.update(task_summary(task_path,count,cycles,spec))
    if not count:
        if row["failure_reason"]=="prior_batch_unfinished":
            row["missed_batches"]=1
        return row
    first = spec.frame.unpack_from(raw)[0]
    digest = hashlib.sha256()
    slow_read = slow_write = over_either = missed = 0
    max_read = max_write = max_done = -1
    peak_r = peak_w = peak_timer = peak_start = -1
    published = []
    for n, rec in enumerate(spec.frame.iter_unpack(raw)):
        target, irq, start_io, write, read, done, *sig = rec
        require(target == first+n*spec.period_ns and 0 < target <= irq <= start_io <= write <= read <= done,
                f"{aid} invalid timestamp at {n}")
        require(all(map(isfinite, sig)), f"{aid} non-finite data at {n}")
        digest.update(spec.signals.pack(*sig))
        lag_read, lag_write = read-target, write-target
        read_counted = n < cycles and lag_read > spec.window_ns
        write_counted = n > 0 and lag_write > spec.window_ns
        slow_read += read_counted
        slow_write += write_counted
        over_either += (read_counted or write_counted)
        if n < cycles:
            missed += (done >= target+spec.period_ns)
            max_done = max(done-target, max_done)
            if lag_read > max_read:
                max_read, peak_r = lag_read, n
                peak_timer, peak_start = irq-target, start_io-target
        if n > 0:
            if lag_write > max_write:
                max_write, peak_w = lag_write, n
            if (n-1) % spec.sample_cycles == 0:
                published.append([(n-1)/tick_s, *[sig[i] for i in spec.control_indices]])
    row.update(max_read_us=max_read/1000 if peak_r>=0 else None,
               max_write_us=max_write/1000 if peak_w>=0 else None,
               read_over=slow_read, write_over=slow_write, over_either=over_either,
               missed_batches=max(missed, int(row["failure_reason"]=="prior_batch_unfinished")),
               max_complete_us=max_done/1000 if peak_r>=0 else None,
               peak_read_tick=peak_r if peak_r>=0 else None,
               read_peak_timer_us=peak_timer/1000 if peak_r>=0 else None,
               read_peak_start_us=peak_start/1000 if peak_r>=0 else None,
               peak_write_tick=peak_w if peak_w>=0 else None, signal_sha256=digest.hexdigest())
    if status:
        if row["failure_reason"]=="batch_late":
            require(missed >= 1, f"{aid} late batch is missing from the saved trace")
        return row
    require(len(published) == (cycles + spec.sample_cycles-1)//spec.sample_cycles,
            f"{aid} incorrect sample count")
    csv_path = output/f"control-{aid}.csv"
    with csv_path.open("w", encoding="ascii", newline="") as f:
        f.write("# t_s,Va,az,q,Vz,h,delta_thc,delta_ec\n")
        csv.writer(f).writerows(published)
    result = re.search(r"ticks=(\d+) cpu_us=(\d+)", run_log)
    require(result and int(result[1]) == cycles, f"{aid} bad runner metadata")
    duration_s = cycles*spec.period_ns/1e9
    row.update(measured_duration_s=duration_s, proc_pct=round(int(result[2])/(duration_s*10_000), 4),
               reference_match=(digest.hexdigest()==spec.reference_sha if spec.reference_sha else None))
    if cycles != spec.onera_cycles:
        return row
    require(checker is not None, "ONERA checker required for the complete LevelChange scenario")
    h = [p[5] for p in published]
    last_out = max((i for i, v in enumerate(h) if abs(v-11000) > 50), default=-1)
    settle_time = (last_out+1)/(tick_s/spec.sample_cycles) if last_out < len(h)-1 else None
    p2 = (max(h)-h[-1]) / 10
    p4 = abs(11000-h[-1]) / 10
    checker_out = subprocess.check_output(
        [sys.executable, str(checker), "--check-flight-mode", "LevelChange", str(csv_path)],
        text=True, encoding="utf-8",
    )
    (output/f"onera-{aid}.txt").write_text(checker_out, encoding="utf-8")
    checked = checker_out.count("True") == 2 and p2 < 10 and p4 < 5
    row.update(P2_pct=p2, P4_pct=p4, altitude_peak_m=max(h), altitude_final_m=h[-1],
               settle_50m_s=settle_time, max_airspeed_error_mps=max(abs(p[1]-230) for p in published),
               min_vertical_speed_mps=min(p[4] for p in published), onera_pass=checked)
    return row


def analyze_round(run, output, checker, spec=LEGACY_SPEC, partial=False):
    log = (run/"session.log").read_text()
    begin = {int(a): float(b) for a, b in re.findall(r"^BEGIN (\d) (\d+\.\d+)$", log, re.M)}
    end = {int(a): (float(b), int(c)) for a, c, b in re.findall(r"^END (\d) (\d+) (\d+\.\d+)$", log, re.M)}
    alive = {int(a): int(b) for a, b in re.findall(r"^PRESSURE_ALIVE (\d) (\d+)$", log, re.M)}
    if not partial:
        require(set(begin) == set(end) == set(alive) == set(range(len(spec.modes))) and "SESSION_END" in log,
                "campaign incomplete")
    output.mkdir(parents=True, exist_ok=True)
    rows = [summarize(run, output, checker, begin[i], end[i][0], end[i][1], i, alive[i], spec)
            for i in sorted(end)]
    require(bool(rows), "no completed groups")
    write_csv(output/"summary.csv", rows)
    (output/"summary.json").write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    return rows


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("run", type=Path)
    parser.add_argument("checker", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--partial", action="store_true")
    args = parser.parse_args()
    require(hashlib.sha256(args.checker.read_bytes()).hexdigest() == CHECKER_SHA, "unexpected ONERA checker")
    rows = analyze_round(args.run, args.output, args.checker, partial=args.partial)
    for r in rows:
        print(*(r[k] for k in ("group", "process_status", "max_read_us", "max_write_us",
                               "read_over", "write_over", "missed_batches", "onera_pass")))


if __name__ == "__main__":
    main()

