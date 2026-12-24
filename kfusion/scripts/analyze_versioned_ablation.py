"""Replay exact data versions and operation results, and summarize paired board runs."""

import argparse
from collections import defaultdict
import csv
from decimal import Decimal
import hashlib
import json
from math import isfinite
from pathlib import Path
import struct


LO32 = (1 << 32) - 1
WINDOW_NS = 60_000
ROSACE_REFERENCE_200 = "bd357ea427ef684391a426d21d9a2c4965ebfc9a14eadbedab6970841abbecaf"


def require(ok, detail):
    if not ok:
        raise ValueError(detail)


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def read_csv(path):
    with path.open(newline="", encoding="utf-8") as stream:
        return list(csv.DictReader(stream))


def write_csv(path, rows):
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=rows[0].keys())
        writer.writeheader()
        writer.writerows(rows)


def pressure_percent(path):
    start = Decimal((path / "start.txt").read_text())
    end = Decimal((path / "end.txt").read_text())
    active, pending = Decimal(0), None
    for line in (path / "pressure.log").read_text().splitlines():
        if line.startswith("P_START "):
            require(pending is None, f"{path}: unmatched pressure interval")
            pending = Decimal(line.split()[1])
        elif line.startswith("P_END "):
            _, ended, status = line.split()
            require(pending is not None and status == "0", f"{path}: failed pressure command")
            active += max(Decimal(0), min(end, Decimal(ended)) - max(start, pending))
            pending = None
    require(pending is None and 0 < active <= end - start, f"{path}: incomplete pressure trace")
    return round(float(100 * active / (end - start)), 4)


def compute(task, current, period, phase, index, snapshots):
    if task.get("operation") == "scan":
        return ((current + 1) << 32) | ((current - phase) // period + 1)
    value = current + index + 1
    for item in snapshots:
        value ^= item & LO32
    for k in range(32 + (index * 13) % 32):
        value = ((value ^ k) * 1664525 + 1013904223) & LO32
    source = (snapshots[0] >> 32) if snapshots else current + 1
    return (source << 32) | value


def probe_summary(path, start, stop, irq_intervals):
    sample = struct.Struct("<QQ")
    raw = path.read_bytes()
    require(raw and len(raw) % sample.size == 0, f"{path}: incomplete probe")
    values = list(sample.iter_unpack(raw))
    require(values[0][0] <= start < stop < values[-1][0], f"{path}: probe did not cover LET")
    samples = []
    for index, (due, woke) in enumerate(values):
        require(due == values[0][0] + index * 997_000 and woke >= due, f"{path}: invalid probe time")
        if start <= due < stop:
            samples.append((woke - due, due, woke))
    peak_ns, due, woke = max(samples)
    overlap = sum(max(0, min(woke, end) - max(due, begin)) for begin, end in irq_intervals)
    return dict(probe_max_us=peak_ns / 1000, probe_samples=len(samples),
                probe_misses=sum(delay >= 997_000 for delay, _, _ in samples),
                probe_peak_due_ns=due, probe_peak_wake_ns=woke, probe_peak_irq_overlap_us=overlap / 1000)


def replay(path, build, cycles):
    plan = read_json(build / "plan.json")
    manifest = read_json(build / "measurement.json")
    budget = read_json(build / "versioned_contract.json")
    tasks, channels = plan["tasks"], plan["channels"]
    names = [task["name"] for task in tasks]
    batch = manifest["target"]["batch_ns"]
    periods = [task["period_us"] * 1000 // batch for task in tasks]
    phases = [task.get("phase_us", 0) * 1000 // batch for task in tasks]
    lets = [task["let_us"] * 1000 // batch for task in tasks]
    rosace = manifest["workload"] == "rosace"
    producers = [None if c["producer"] is None else names.index(c["producer"]) for c in channels]
    inputs = defaultdict(list)
    edges = []
    for channel, item in enumerate(channels):
        for reader in item["readers"]:
            index = names.index(reader)
            inputs[index].append(channel)
            edges.append((channel, index))

    trace = struct.Struct(manifest["trace"]["format"])
    raw = (path / "trace.bin").read_bytes()
    require(raw and len(raw) % trace.size == 0, f"{path}: empty or partial record")
    records = len(raw) // trace.size
    status = int((path / "runner.exit").read_text())
    completed = status == 0 and records == cycles + 1
    require((completed or status != 0) and records <= cycles + 1, f"{path}: wrong trace length")
    first_due = trace.unpack_from(raw)[0]
    read_delays, write_delays, callbacks = [], [], []
    irq_intervals = []
    pending = [[] for _ in tasks]
    visible = [(0, 0) for _ in channels]
    captures = [0 for _ in edges]
    digest = hashlib.sha256()
    reference = hashlib.sha256()
    values_format = struct.Struct(f"<{len(channels)}Q")
    float_format = struct.Struct(f"<{len(channels)}d")
    dropped = set()
    batch_misses = 0
    for n, row in enumerate(trace.iter_unpack(raw)):
        due, irq, begin, pub, cap, finish, callback = row[:7]
        require(due == first_due + n * batch and due <= irq <= begin <= pub <= cap <= finish and callback > 0,
                f"{path}: invalid timestamp in batch {n}")
        if manifest["mode"] == 3:
            require(cap <= irq + callback <= finish, f"{path}: wrong execution context duration in batch {n}")
        callbacks.append(callback)
        irq_intervals.append((irq, irq + callback))
        if n < cycles:
            read_delays.append(cap - due)
            batch_misses += finish - due >= batch
        if n:
            write_delays.append(pub - due)

        observed = row[7:7+2*len(channels)]
        if rosace:
            payload = values_format.pack(*observed[::2])
            require(all(map(isfinite, float_format.unpack(payload))), f"{path}: nonfinite ROSACE data at {n}")
            if n <= 200:
                reference.update(payload)
            if n == 0:
                visible = [(value, 0) for value in observed[::2]]
        expected = []
        for channel, producer in enumerate(producers):
            if producer is None:
                expected.extend(visible[channel])
                continue
            release = n - lets[producer]
            generation = observed[2*channel+1]
            if release >= phases[producer] and (release - phases[producer]) % periods[producer] == 0:
                job = (release - phases[producer]) // periods[producer]
                if generation == job + 1:
                    value = observed[2*channel] if rosace else pending[producer][job]
                    visible[channel] = value, generation
                else:
                    dropped.add((producer, n))
            expected.extend(visible[channel])
        for edge, (channel, reader) in enumerate(edges):
            if n % periods[reader] == phases[reader]:
                captures[edge] = visible[channel][1]
        require(tuple(expected + captures + [0]) == row[7:], f"{path}: data or generation mismatch at {n}")
        digest.update(raw[n * trace.size + 56:(n + 1) * trace.size])
        for index, task in enumerate(tasks):
            if n < cycles and n % periods[index] == phases[index]:
                data = [visible[channel][0] for channel in inputs[index]]
                pending[index].append(None if rosace else compute(task, n, periods[index], phases[index], index, data))

    task_rows = read_csv(path / "trace.bin.tasks.csv")
    require(names == [row["task"] for row in task_rows], f"{path}: task plan mismatch")
    for index, row in enumerate(task_rows):
        require(int(row["jobs"]) == len(pending[index]), f"{path}: wrong job count for {names[index]}")
    misses = sum(int(row["logical_misses"]) for row in task_rows)
    unobserved = sum(int(row["publication_unobserved"]) for row in task_rows)
    require(len(dropped) <= misses, f"{path}: a publication was lost without a logged deadline miss")
    reference_match = ""
    if rosace and completed:
        require(records > 200, f"{path}: too few ROSACE records for the reference")
        reference_match = int(reference.hexdigest() == ROSACE_REFERENCE_200)
        require(reference_match == 1, f"{path}: ROSACE first 200 cycles differ from the established reference")

    probe_stop = first_due + (records - 1) * batch
    probe = probe_summary(path / "victim.bin", first_due, probe_stop, irq_intervals)
    throttle = [int((path / file).read_text().splitlines()[0].split("=")[1], 16)
                for file in ("pre.txt", "post.txt")]
    workload, arm, round_dir = path.parent.name, path.name, path.parent.parent.name
    result = dict(workload=workload, round=int(round_dir[1:]), arm=arm, completed=int(completed),
                  runner_status=status, records=records, jobs=sum(len(jobs) for jobs in pending),
                  read_max_us=max(read_delays)/1000, write_max_us=max(write_delays)/1000,
                  read_over_60us=sum(ns > WINDOW_NS for ns in read_delays),
                  write_over_60us=sum(ns > WINDOW_NS for ns in write_delays),
                  batch_misses=batch_misses, task_misses=misses, publication_unobserved=unobserved,
                  omitted_commits=len(dropped), irq_max_us=max(callbacks)/1000,
                  irq_callbacks=len(callbacks), irq_over_estimate_limit=sum(ns > budget["budget"]["limit_ns"] for ns in callbacks),
                  **probe,
                  payload_bytes=budget["payload_bytes"], irq_cost_estimate_ns=budget["max_estimated_irq_ns"],
                  pressure_command_pct=pressure_percent(path), throttled_before=throttle[0], throttled_after=throttle[1],
                  rosace_200cycle_reference_match=reference_match, data_sha256=digest.hexdigest())
    return result, [dict(workload=workload, round=int(round_dir[1:]), arm=arm, **row) for row in task_rows]


def aggregate(rows):
    peaks = ("read_max_us", "write_max_us", "irq_max_us", "probe_max_us")
    sums = ("jobs", "read_over_60us", "write_over_60us", "batch_misses", "task_misses", "publication_unobserved",
            "omitted_commits", "irq_callbacks", "irq_over_estimate_limit", "probe_samples", "probe_misses")
    groups = defaultdict(list)
    for row in rows:
        groups[row["workload"], row["arm"]].append(row)
    for (workload, arm), trials in groups.items():
        yield dict(workload=workload, arm=arm, completed=sum(t["completed"] for t in trials),
                   trials=len(trials), **{key: max(t[key] for t in trials) for key in peaks},
                   **{key: sum(t[key] for t in trials) for key in sums}, payload_bytes=trials[0]["payload_bytes"],
                   irq_cost_estimate_ns=trials[0]["irq_cost_estimate_ns"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("phase", choices=("pilot", "formal", "validation"))
    parser.add_argument("out", type=Path)
    args = parser.parse_args()
    phase = args.root / args.phase
    environment = (phase / "environment.txt").read_text().splitlines()
    seconds = int(environment[0].split("=")[1])
    workloads = next((line.removeprefix("workloads=").split() for line in environment
                      if line.startswith("workloads=")), ["single", "waters_chain"])
    paths = sorted((phase).glob("r*/*/*/runner.exit"))
    expected_runs = 5 * len(workloads) * sum(line.startswith("order=") for line in environment)
    require(len(paths) == expected_runs, "the configured matrix did not fully execute")
    rows, tasks = [], []
    for status in paths:
        path = status.parent
        build = args.root / "build" / path.parent.name / path.name
        interval = read_json(build / "measurement.json")["target"]["batch_ns"]
        row, task_rows = replay(path, build, seconds * 1_000_000_000 // interval)
        rows.append(row)
        tasks.extend(task_rows)

    args.out.mkdir(parents=True, exist_ok=True)
    write_csv(args.out / "per_trial.csv", rows)
    write_csv(args.out / "by_task.csv", tasks)
    write_csv(args.out / "across_rounds.csv", list(aggregate(rows)))
    for row in rows:
        if row["completed"] and row["task_misses"] == 0:
            matching = [r["data_sha256"] for r in rows if r["workload"] == row["workload"] and r["completed"]
                        and r["task_misses"] == 0]
            require(len(set(matching)) == 1, f"{row['workload']}: identical workload changed result")
    print(f"checked {len(rows)} traces, {sum(r['completed'] for r in rows)} complete")


if __name__ == "__main__":
    main()
