#!/usr/bin/env python3
"""Replay the TACLeBench LET plans, committed values, and timing from raw traces."""
import argparse
from collections import Counter
import csv
import json
from pathlib import Path
import struct

ROW = struct.Struct("<QQ5q5I4B")
MASK32 = (1 << 32) - 1
ROUNDS = 6
REPEATS = 20


def target_events(contract):
    span = contract["hyper_us"] * REPEATS
    for i, task in enumerate(contract["tasks"]):
        for at in range(task["phase_us"], span, task["period_us"]):
            yield at * 1000, 0, i
            yield (at + contract["commit_us"]) * 1000, 1, i


def benchmark_expected(name, upstream, sequence):
    seed = upstream ^ sequence
    if name == "binarysearch":
        rng = 0
        table = []
        for _ in range(30):
            rng = (rng * 133 + 81) % 8095
            table.append(rng)
        return table[15] if seed & 1 else -1
    if name == "cover":
        return 180 + (seed & 31)
    if name == "insertsort":
        return sum(i * (i + 1) for i in range(1, 11))
    if name == "bitonic":
        return sum(i * i for i in range(1, 33))
    if name == "bsort":
        return sum((i + 1) * (i - 100) for i in range(100))
    raise ValueError(name)


def digest(value, sequence, result):
    return ((value * 1664525 + 1013904223) ^ (result * 65537) ^ sequence) & MASK32


def fields(line):
    return dict(part.split("=", 1) for part in line.split() if "=" in part)


def new_stats():
    return dict(reads=0, write_slots=0, writes=0, hard_context=0, read_max_ns=0,
                write_max_ns=0, read_windows=0, write_windows=0, late_commits=0,
                late_misses=0, misses=0, selftest_failures=0, runs=0, over=0,
                compute_max_ns=0)


def inspect_run(folder, contract, round_no, mode):
    prefix = folder / f"r{round_no}-m{mode}"
    lines = prefix.with_suffix(".txt").read_text().splitlines()
    report = fields(lines[0])
    expected_count = contract["samples"] * REPEATS
    expected_slots = contract["slots"] * REPEATS
    assert report["irq"] == str(mode) and report["cpu"] == "3", prefix
    assert report["aborted"] == report["dropped"] == report["wrong_cpu"] == "0", (prefix, report)
    assert report["slots"] == f"{expected_slots}/{expected_slots}", (prefix, report)
    assert report["samples"] == f"{expected_count}/{expected_count}", (prefix, report)

    cells = len(contract["tasks"])
    stats = [new_stats() for _ in range(cells)]
    for i, task in enumerate(contract["tasks"]):
        line = lines[i + 1]
        assert line.startswith(f'{i} {task["name"]} '), (prefix, line)
        item = fields(line)
        for k in ("runs", "over", "compute_max_ns"):
            stats[i][k] = int(item[k])
        stats[i]["selftest_failures"] = int(item["selftest"])

    values, versions, snapshots = [0] * cells, [0] * cells, [0] * cells
    raw = prefix.with_suffix(".bin").read_bytes()
    assert len(raw) == expected_count * ROW.size, (prefix, len(raw))
    events = sorted(target_events(contract), key=lambda x: (x[0], -x[1], x[2]))
    epoch = ROW.unpack_from(raw)[0]
    outliers = []
    for index, (row, expected) in enumerate(zip(ROW.iter_unpack(raw), events)):
        target, done = row[:2]
        job, write, hard, ok = row[-4:]
        relative, expected_write, expected_job = expected
        assert (target - epoch, write, job) == (relative, expected_write, expected_job), (prefix, index)
        assert mode == hard and ok in (0, 1), (prefix, index)
        s = stats[job]
        s["hard_context"] += hard
        task = contract["tasks"][job]
        delta = done - target
        commit = contract["commit_us"]
        if write:
            offset = delta + commit * 1000
            late = not contract["write_min_us"] * 1000 <= offset <= contract["write_end_us"] * 1000
            s["write_slots"] += 1
            s["write_windows"] += late
            if ok:
                s["writes"] += 1
                s["write_max_ns"] = max(s["write_max_ns"], abs(delta))
                s["late_commits"] += late
                seq = (relative // 1000 - commit) // task["period_us"]
                upstream = snapshots[job]
                result = benchmark_expected(task["name"], upstream, seq)
                values[task["output"]] = digest(upstream, seq, result)
                versions[task["output"]] += 1
            else:
                s["misses"] += 1
                s["late_misses"] += late
        else:
            assert ok, (prefix, index)
            late = delta > contract["read_end_us"] * 1000
            s["reads"] += 1
            s["read_windows"] += late
            s["read_max_ns"] = max(s["read_max_ns"], abs(delta))
            snapshots[job] = values[task["input"]]
        if late or not ok:
            outliers.append(dict(scenario=folder.name, round=round_no, irq=mode, job=task["name"],
                                 write=write, success=ok, outside_window=int(late),
                                 relative_target_ns=relative, deviation_ns=delta))
        assert list(row[2:7]) == values and list(row[7:12]) == versions, (prefix, index, row, values, versions)

    assert int(report["misses"]) == sum(s["misses"] for s in stats), prefix
    assert int(report["windows"]) == sum(s["read_windows"] + s["write_windows"] for s in stats), prefix
    return stats, outliers


def aggregate(rows):
    if not rows:
        raise ValueError("no rows")
    out = new_stats()
    for k in out:
        out[k] = max(r[k] for r in rows) if k.endswith("max_ns") else sum(r[k] for r in rows)
    return out


def save(path, entries, headers=None):
    with path.open("w", newline="", encoding="utf8") as stream:
        writer = csv.DictWriter(stream, fieldnames=headers or list(entries[0]))
        writer.writeheader()
        writer.writerows(entries)


def collect(base):
    totals, rounds, per_task, violations = [], [], [], []
    for scenario in ("results", "load"):
        folder = base / scenario
        contract = json.loads((folder / "contract.json").read_text())
        for mode in (0, 1):
            grouped = [[] for _ in contract["tasks"]]
            for round_no in range(1, ROUNDS + 1):
                stats, outliers = inspect_run(folder, contract, round_no, mode)
                rounds.append(dict(scenario=scenario, round=round_no, irq=mode, **aggregate(stats)))
                for j, row in enumerate(stats):
                    grouped[j].append(row)
                violations += outliers
            combined = [aggregate(entries) for entries in grouped]
            for task, row in zip(contract["tasks"], combined):
                per_task.append(dict(scenario=scenario, irq=mode, job=task["name"], **row))
            totals.append(dict(scenario=scenario, irq=mode, **aggregate(combined)))

    save(base / "totals.csv", totals)
    save(base / "rounds.csv", rounds)
    save(base / "per_task.csv", per_task)
    save(base / "violations.csv", violations, [
        "scenario", "round", "irq", "job", "write", "success", "outside_window",
        "relative_target_ns", "deviation_ns",
    ])
    for m in totals:
        print(json.dumps(m))
    print(sum(m["reads"] + m["write_slots"] for m in totals), "trace records replayed")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("run_directory", type=Path)
    collect(ap.parse_args().run_directory)
