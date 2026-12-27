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


def read_recording(path):
    if not path.exists() and path.with_suffix(path.suffix+".zst").is_file():
        import subprocess
        return subprocess.check_output(["zstd","-qdc","--",str(path)+".zst"])
    return path.read_bytes()


def probe_summary(path, start, stop, irq_intervals):
    sample = struct.Struct("<QQ")
    raw = read_recording(path)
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


def check_inputs(build, manifest, plan, contract):
    """A legacy measurement can lack the contract digest or both digests."""
    def digest(value):
        data = json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
        return hashlib.sha256(data).hexdigest()

    optimization = manifest.get("optimization", {})
    abi = manifest.get("host_abi", {})
    if "contract_sha256" in optimization:
        require(digest(contract) == optimization["contract_sha256"],
                f"{build}: versioned_contract.json digest mismatch")
    if "plan_sha256" in abi or "contract_sha256" in optimization:
        require(digest(plan) == abi.get("plan_sha256"), f"{build}: plan.json digest mismatch")


def peak_batches(result, raw, trace, manifest, contract, producers, periods, phases, lets,
                 read_delays, write_delays, callbacks):
    """Describe the first sample attaining each peak, never a sum of unrelated peaks."""
    bounds = {row["phase"]: row for row in contract["boundaries"]}
    cost = contract["budget"]
    idle = cost["base_ns"] + cost["schedule_check_ns"] * contract["max_schedule_checks_per_irq"]
    channels = contract["channels"]
    layout = contract.get("label_layout")
    for metric, samples, offset in (("read", read_delays, 0), ("write", write_delays, 1),
                                    ("irq", callbacks, 0)):
        peak = max(samples)
        n = samples.index(peak) + offset
        row = trace.unpack_from(raw, n * trace.size)
        due, irq, begin, pub, cap, finish, callback = row[:7]
        phase = n % contract["hyperperiod_batches"]
        boundary = bounds.get(phase, {})
        # Phase counts describe steady state. Startup and dropped results can
        # both suppress publication. Only the generation confirms publication.
        planned = boundary.get("publish", [])
        eligible, published = [], []
        for channel in planned:
            label = layout[channel][0]["logical"] if layout else channel
            task = producers[label]
            first = phases[task] + lets[task]
            if n >= first:
                eligible.append(channel)
                if row[7 + 2 * label + 1] == (n - first) // periods[task] + 1:
                    published.append(channel)
        # The trace verifies logical inputs, not the physical capture count.
        # The emitter executes the scheduled captures even after a missed write.
        reads = boundary.get("capture", [])
        copy_bytes = sum(channels[i]["bytes"] for i in published + [i for i, _ in reads]
                         if channels[i]["storage"] == "copy")
        yield dict(workload=result["workload"], round=result["round"], arm=result["arm"],
                   metric=metric, peak_ns=peak, batch=n, phase=phase, due_ns=due,
                   exchange_context="irq" if manifest["mode"] == 3 else "thread",
                   entry_delay_ns=irq-due, entry_to_exchange_ns=begin-irq,
                   publish_ns=pub-begin, capture_ns=cap-pub, callback_ns=callback,
                   estimated_irq_ns=boundary.get("estimated_irq_ns", idle),
                   planned_publishes=len(planned), due_publishes=len(eligible),
                   observed_publishes=len(published), omitted_publishes=len(eligible)-len(published),
                   planned_captures=len(reads), planned_copy_bytes=boundary.get("exchange_copy_bytes", 0),
                   inferred_copy_bytes=copy_bytes)


def task_timing(result, tasks, inputs, producers, periods, phases, lets, dropped,
                read_delays, write_delays):
    """Measure logical events using batch completion markers, not per-channel clocks.

    Offsets are relative to the scheduled boundary. Only boundaries in the
    recording count. One absent output invalidates the whole job's write.
    """
    for index, task in enumerate(tasks):
        for direction, stamp in (("read", "cap"), ("write", "pub")):
            if direction == "read":
                if not inputs.get(index):
                    continue
                # Include reused inputs. The final drain batch has no release.
                ticks = range(phases[index], len(read_delays), periods[index])
            else:
                if index not in producers:
                    continue
                # write_delays[0] is tick 1, including the final drain if due.
                ticks = range(phases[index] + lets[index], len(write_delays) + 1, periods[index])
            low = high = previous = max_change = None
            unpublished = pairs = over = 0
            for n in ticks:
                if direction == "write" and (index, n) in dropped:
                    unpublished += 1
                    previous = None
                    continue
                offset = read_delays[n] if direction == "read" else write_delays[n-1]
                low = offset if low is None else min(low, offset)
                high = offset if high is None else max(high, offset)
                over += offset > WINDOW_NS
                if previous is not None:
                    change = abs(offset - previous)
                    max_change = change if max_change is None else max(max_change, change)
                    pairs += 1
                previous = offset
            yield dict(workload=result["workload"], round=result["round"], arm=result["arm"],
                       task=task["name"], direction=direction, timestamp=stamp,
                       period_ns=task["period_us"]*1000, scheduled=len(ticks),
                       samples=len(ticks)-unpublished, unpublished=unpublished,
                       min_offset_ns=low, max_offset_ns=high,
                       peak_to_peak_ns=high-low if low is not None else None,
                       adjacent_pairs=pairs, max_adjacent_change_ns=max_change, over_60us=over)


def replay(path, build, cycles, *, peaks=None, timing=None, handoffs=None, windows_us=()):
    """Optionally evaluate hypothetical software pickups at due + window_us.

    A pickup requires every due output in that batch and the batch's pub
    timestamp. It does not measure a device, transmission or a physical latch.
    """
    windows = {}
    for us in windows_us:
        require(type(us) is int and us > 0, "handoff windows must be positive integer microseconds")
        windows[us] = dict(complete_by_window=0, max_consecutive_unavailable=0)
    streak = dict.fromkeys(windows, 0)
    due_batches = incomplete = 0
    max_complete = None
    plan = read_json(build / "plan.json")
    manifest = read_json(build / "measurement.json")
    budget = read_json(build / "versioned_contract.json")
    check_inputs(build, manifest, plan, budget)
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
    raw = read_recording(path / "trace.bin")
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
        for members in budget.get("label_layout", ()):
            if len(members) > 1:
                require(len({observed[2*m["logical"]+1] for m in members}) == 1,
                        f"{path}: inconsistent versions in a packed publication at batch {n}")
        if rosace:
            payload = values_format.pack(*observed[::2])
            require(all(map(isfinite, float_format.unpack(payload))), f"{path}: nonfinite ROSACE data at {n}")
            if n <= 200:
                reference.update(payload)
            if n == 0:
                visible = [(value, 0) for value in observed[::2]]
        expected = []
        output_due = missing_output = False
        for channel, producer in enumerate(producers):
            if producer is None:
                expected.extend(visible[channel])
                continue
            release = n - lets[producer]
            generation = observed[2*channel+1]
            if release >= phases[producer] and (release - phases[producer]) % periods[producer] == 0:
                output_due = True
                job = (release - phases[producer]) // periods[producer]
                if generation == job + 1:
                    value = observed[2*channel] if rosace else pending[producer][job]
                    visible[channel] = value, generation
                else:
                    dropped.add((producer, n))
                    missing_output = True
            expected.extend(visible[channel])
        if windows and output_due:
            # Count each due batch once, even with multiple tasks or outputs.
            # Idle boundaries neither extend nor break a run of missed pickups.
            due_batches += 1
            incomplete += missing_output
            offset = pub - due
            if not missing_output:
                max_complete = offset if max_complete is None else max(max_complete, offset)
            for us, stats in windows.items():
                if not missing_output and offset <= us * 1000:
                    stats["complete_by_window"] += 1
                    streak[us] = 0
                else:
                    streak[us] += 1
                    stats["max_consecutive_unavailable"] = max(streak[us], stats["max_consecutive_unavailable"])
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
    if peaks is not None:
        peaks.extend(peak_batches(result, raw, trace, manifest, budget, producers, periods, phases, lets,
                                  read_delays, write_delays, callbacks))
    if timing is not None:
        timing.extend(task_timing(result, tasks, inputs, producers, periods, phases, lets, dropped,
                                  read_delays, write_delays))
    if handoffs is not None:
        for us, stats in windows.items():
            handoffs.append(dict(workload=workload, arm=arm, round=result["round"], window_us=us,
                                 due_batches=due_batches, complete_by_window=stats["complete_by_window"],
                                 late_complete=due_batches-incomplete-stats["complete_by_window"],
                                 incomplete=incomplete, max_consecutive_unavailable=stats["max_consecutive_unavailable"],
                                 max_complete_offset_ns=max_complete))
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
    parser.add_argument("--handoff-us", nargs="+", type=int, default=(),
                        help="offline software pickup windows after each due output boundary (microseconds)")
    args = parser.parse_args()
    if any(us <= 0 for us in args.handoff_us):
        parser.error("--handoff-us requires positive integer microseconds")
    phase = args.root / args.phase
    environment = (phase / "environment.txt").read_text().splitlines()
    seconds = int(environment[0].split("=")[1])
    workloads = next((line.removeprefix("workloads=").split() for line in environment
                      if line.startswith("workloads=")), ["single", "waters_chain"])
    paths = sorted((phase).glob("r*/*/*/runner.exit"))
    arms = next((line.removeprefix("arms=").split() for line in environment if line.startswith("arms=")),
                ["thread-copy", "irq-copy", "irq-ref-fixed", "irq-ref-live", "irq-budget"])
    orders = [line.removeprefix("order=").split() for line in environment if line.startswith("order=")]
    require(orders and len(set(arms)) == len(arms) and
            all(sorted(order) == sorted(map(str, range(len(arms)))) for order in orders),
            "invalid experiment order")
    expected = {phase / f"r{r}" / w / a / "runner.exit" for w in workloads
                for a in arms for r in range(1, len(orders)+1)}
    require(expected and set(paths) == expected, "the configured matrix did not fully execute")
    rows, tasks, peaks, timing, handoffs = [], [], [], [], []
    for status in paths:
        path = status.parent
        build = args.root / "build" / path.parent.name / path.name
        manifest = read_json(build / "measurement.json")
        if path.name in {"baseline", "reuse", "optimized"}:
            require(manifest["optimization"]["policy"] == path.name, f"{build}: compiler policy mismatch")
        interval = manifest["target"]["batch_ns"]
        row, task_rows = replay(path, build, seconds * 1_000_000_000 // interval,
                                peaks=peaks, timing=timing, handoffs=handoffs, windows_us=args.handoff_us)
        rows.append(row)
        tasks.extend(task_rows)

    args.out.mkdir(parents=True, exist_ok=True)
    write_csv(args.out / "per_trial.csv", rows)
    write_csv(args.out / "by_task.csv", tasks)
    write_csv(args.out / "peak_batches.csv", peaks)
    write_csv(args.out / "task_timing.csv", timing)
    if args.handoff_us:
        write_csv(args.out / "handoff_windows.csv", handoffs)
    write_csv(args.out / "across_rounds.csv", list(aggregate(rows)))
    for row in rows:
        if row["completed"] and row["task_misses"] == 0:
            matching = [r["data_sha256"] for r in rows if r["workload"] == row["workload"] and r["completed"]
                        and r["task_misses"] == 0]
            require(len(set(matching)) == 1, f"{row['workload']}: identical workload changed result")
    print(f"checked {len(rows)} traces, {sum(r['completed'] for r in rows)} complete")


if __name__ == "__main__":
    main()
