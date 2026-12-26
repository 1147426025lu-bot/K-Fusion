"""Extract observed LET stage ranges and check independent rounds offline.

The measured intervals include the generated scheduling checks and timestamps.
They are neither isolated instruction costs nor worst-case execution bounds.
"""

import csv
import gzip
import hashlib
import json
from math import lcm
from pathlib import Path
import struct
import tempfile

if __package__:
    from .analyze_versioned_ablation import read_json, replay, require
else:
    from analyze_versioned_ablation import read_json, replay, require


ARMS = {"irq-copy": "copy", "irq-ref-live": "ref"}


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _hashes(path):
    result = {}
    for line in path.read_text().splitlines():
        digest, filename = line.split(None, 1)
        name = filename.removeprefix("./")
        require(name not in result, f"{path}: duplicate digest for {name}")
        result[name] = digest
    return result


def _check_build(root, workload, arm, plan, cycle, hashes, cpu, policy=None):
    build = root / "build" / workload / arm
    files = {}
    for name in ("plan.json", "measurement.json", "versioned_contract.json", "source.json",
                 "exchange.h", "runner", "kf_rosace.ko"):
        files[name] = _digest((build / name).read_bytes())
        key = name if policy else f"{workload}/{arm}/{name}"
        require(files[name] == hashes.get(key), f"{build}: checksum for {name}")
    source = read_json(build / "source.json")
    manifest = read_json(build / "measurement.json")
    contract = read_json(build / "versioned_contract.json")
    require(read_json(build / "plan.json") == plan, f"{build}: different task plan")
    require(manifest["mode"] == 3 and manifest["target"]["cpu"] == cpu and
            manifest["host_abi"]["layout_sha256"] == files["exchange.h"], f"{build}: IRQ host mismatch")
    require(manifest["target"]["batch_ns"] == plan["batch_us"] * 1000 and
            manifest["target"]["hyperperiod_cycles"] == contract["hyperperiod_batches"] == cycle,
            f"{build}: timing mismatch")
    if policy:
        require(policy["revision"] == source["commit"] and source["dirty"] is False and
                policy["kernel_sha256"] == files["kf_rosace.ko"] and policy["exchange_sha256"] == files["exchange.h"],
                f"{build}: mixed experiment builds")
        storage_modes = policy["storage"].split(",")
        require(len(storage_modes) == len(plan["channels"]), "incomplete storage policy")
    require(contract["arm"] == ("irq-budget" if policy else arm) and len(contract["channels"]) == len(plan["channels"]),
            f"{build}: unexpected channel policy")
    for i, (ch, storage) in enumerate(zip(plan["channels"], contract["channels"])):
        expected = storage_modes[i] if policy else (ARMS[arm] if ch["producer"] is not None else "ref")
        require(storage["name"] == ch["name"] and storage["bytes"] == ch["bytes"] and
                storage["storage"] == expected, f"{build}: channel storage mismatch")
    boundaries = {b["phase"]: b for b in contract["boundaries"]}
    require(len(boundaries) == len(contract["boundaries"]) and all(0 <= p < cycle for p in boundaries),
            f"{build}: invalid boundary table")
    return (build, struct.Struct(manifest["trace"]["format"]), contract["channels"], boundaries,
            dict(arm=arm, commit=source["commit"], dirty=source["dirty"], sha256=files))


def _observe(stats, ns, limit=None):
    stats["samples"] = stats.get("samples", 0) + 1
    stats["min_ns"] = min(ns, stats.get("min_ns", ns))
    stats["max_ns"] = max(ns, stats.get("max_ns", ns))
    if limit is not None:
        stats["train_max_ns"] = limit
        stats["exceedances"] = stats.get("exceedances", 0) + (ns > limit)
        stats["max_excess_ns"] = max(stats.get("max_excess_ns", 0), ns - limit)


def _replay(path, build, cycles, packed, *, timing=None):
    peaks = []
    if not packed:
        row, _ = replay(path, build, cycles, peaks=peaks, timing=timing)
        return row, (path / "trace.bin").read_bytes(), peaks
    hashes = _hashes(path / "sha256.txt")
    with tempfile.TemporaryDirectory() as tmp:
        dest = Path(tmp).joinpath(*path.parts[-3:])
        dest.mkdir(parents=True)
        for name in ("trace.bin.gz", "victim.bin.gz", "per_trial.csv", "trace.bin.tasks.csv"):
            raw = (path / name).read_bytes()
            require(_digest(raw) == hashes.get(name), f"{path}: checksum for {name}")
            if name.endswith(".gz"):
                (dest / name[:-3]).write_bytes(gzip.decompress(raw))
            elif name == "trace.bin.tasks.csv":
                (dest / name).write_bytes(raw)
        for name in ("pre.txt", "post.txt", "runner.exit", "start.txt", "end.txt", "pressure.log"):
            (dest / name).write_bytes((path / name).read_bytes())
        row, _ = replay(dest, build, cycles, peaks=peaks, timing=timing)
        with (path / "per_trial.csv").open(newline="") as stream:
            saved, = csv.DictReader(stream)
        for key in ("workload", "round", "arm", "records", "data_sha256", "read_max_us", "write_max_us",
                    "probe_max_us", "irq_max_us", "task_misses", "pressure_command_pct"):
            require(str(row[key]) == saved[key], f"{path}: replay differs for {key}")
        return row, (dest / "trace.bin").read_bytes(), peaks


def _collect(root, workload, rounds, builds, cycles, cycle, first, packed, limits=None):
    phases = [{} for _ in range(cycle)]
    stages, trials = {}, []
    for rnd in rounds:
        for arm, (build, record, channels, boundaries, _) in builds.items():
            path = root / "formal" / f"r{rnd}" / workload / arm
            row, raw, peaks = _replay(path, build, cycles, packed)
            require(row["completed"] and row["records"] == cycles + 1 and row["probe_samples"] > 0 and
                    row["pressure_command_pct"] > 0, f"{path}: incomplete or unpressured trace")
            require(not any(row[k] for k in ("task_misses", "batch_misses", "omitted_commits",
                                              "throttled_before", "throttled_after")),
                    f"{path}: deadline miss, skipped publication or throttling")
            trials.append(dict(round=rnd, arm=arm, trace_sha256=_digest(raw), data_sha256=row["data_sha256"],
                               peaks=peaks,
                               records=row["records"], pressure_command_pct=row["pressure_command_pct"],
                               probe_samples=row["probe_samples"]))
            for n in range(1, cycles):
                due, _, begin, pub, cap = record.unpack_from(raw, n * record.size)[:5]
                p = n % cycle
                _observe(phases[p], begin - due, limits[0][p]["max_ns"] if limits else None)
                # Ignore suppressed publications before the first real deadline.
                # Every later due publication was confirmed by replay above.
                b = boundaries.get(p, {})
                writes = [i for i in b.get("publish", ()) if n >= first[i]]
                reads = b.get("capture", ())
                for direction, actions, elapsed in (("publish", writes, pub-begin),
                                                    ("capture", reads, cap-pub)):
                    if len(actions) != 1:
                        continue
                    i = actions[0] if direction == "publish" else actions[0][0]
                    key = (direction, channels[i]["bytes"], channels[i]["storage"])
                    require(not limits or key in limits[1], f"{path}: no training support for {key}")
                    _observe(stages.setdefault(key, {}), elapsed, limits[1][key]["max_ns"] if limits else None)
    missing = [p for p, stats in enumerate(phases) if not stats]
    require(not missing, f"missing hyperperiod phases {missing[:10]} in rounds {rounds}")
    return phases, stages, trials


def _stage_rows(stages):
    return [dict(direction=k[0], bytes=k[1], storage=k[2], **stats) for k, stats in sorted(stages.items())]


def build_feedback(root: Path, workload: str, train_rounds: list[int], holdout_rounds: list[int], plan: dict):
    """Use only the training split to construct the two model inputs."""
    require(workload and workload not in (".", "..") and Path(workload).name == workload,
            "expected a workload directory name")
    for split in (train_rounds, holdout_rounds):
        require(split and all(type(r) is int and r > 0 for r in split) and len(set(split)) == len(split),
                "each split requires distinct positive rounds")
    require(set(train_rounds).isdisjoint(holdout_rounds), "training and holdout rounds overlap")
    packed = (root / "compiler_counts.csv").is_file()
    if packed:
        with (root / "compiler_counts.csv").open(newline="") as stream:
            rows = list(csv.DictReader(stream))
        policies = {r["arm"]: r for r in rows}
        require(len(rows) == 3 and set(policies) == {"baseline", "reuse-only", "full"}, "invalid policy set")
        sample = root / "formal" / f"r{train_rounds[0]}" / workload / "baseline"
        with (sample / "per_trial.csv").open(newline="") as stream:
            trial, = csv.DictReader(stream)
        target = read_json(root / "build" / workload / "baseline" / "measurement.json")["target"]
        env = dict(seconds=int(trial["seconds_configured"]), cpu=target["cpu"],
                   compiler_counts_sha256=_digest((root / "compiler_counts.csv").read_bytes()))
    else:
        raw_env = (root / "formal" / "environment.txt").read_bytes()
        lines = raw_env.decode().splitlines()
        env = dict(line.split("=", 1) for line in lines if line.startswith(
            ("seconds=", "cpu=", "pressure=", "probe_period_us=", "probe_priority=")))
        require(env.get("pressure"), "missing pressure configuration")
        env["kernel"] = next((line for line in lines if line.startswith("Linux ")), "")
        env["sha256"] = _digest(raw_env)
    batch = plan["batch_us"]
    tasks = {task["name"]: task for task in plan["tasks"]}
    cycle = lcm(*(task["period_us"] // batch for task in tasks.values()))
    cycles, remainder = divmod(int(env["seconds"]) * 1_000_000, batch)
    require(cycles > 0 and not remainder and cycles % cycle == 0, "incomplete hyperperiod in trial")
    first = {i: (tasks[ch["producer"]].get("phase_us", 0) + tasks[ch["producer"]]["let_us"]) // batch
             for i, ch in enumerate(plan["channels"]) if ch["producer"] is not None}
    if packed:
        builds = {arm: _check_build(root, workload, arm, plan, cycle,
                                    _hashes(root / "build" / workload / arm / "experiment-build.sha256"),
                                    int(env["cpu"]), policy) for arm, policy in policies.items()}
    else:
        hashes = _hashes(root / "build.sha256")
        builds = {arm: _check_build(root, workload, arm, plan, cycle, hashes, int(env["cpu"])) for arm in ARMS}
    sources = [item[-1] for item in builds.values()]
    require(len({(s["commit"], s["dirty"]) for s in sources}) == 1, "source revisions differ")
    phase, stages, training = _collect(root, workload, train_rounds, builds, cycles, cycle, first, packed)
    feedback = dict(plan_sha256=_digest(json.dumps(plan, sort_keys=True, separators=(",", ":")).encode()),
                    workload=workload, train_rounds=list(train_rounds), environment=env, builds=sources,
                    trials=training, phase_begin_ns=[dict(min=r["min_ns"], max=r["max_ns"], samples=r["samples"])
                                                     for r in phase], stages=_stage_rows(stages))
    checks, stage_checks, held = _collect(root, workload, holdout_rounds, builds, cycles, cycle, first, packed,
                                         limits=(phase, stages))
    require(len({t["data_sha256"] for t in training + held}) == 1, "replayed outputs differ")
    require(len({t["trace_sha256"] for t in training + held}) == len(training) + len(held),
            "duplicate trace across trials")
    validation = dict(holdout_rounds=list(holdout_rounds), trials=held, phase_begin_ns=checks,
                      stages=_stage_rows(stage_checks), phase_samples=sum(x["samples"] for x in checks),
                      phase_exceedances=sum(x["exceedances"] for x in checks),
                      stage_samples=sum(x["samples"] for x in stage_checks.values()),
                      stage_exceedances=sum(x["exceedances"] for x in stage_checks.values()))
    return feedback, validation
