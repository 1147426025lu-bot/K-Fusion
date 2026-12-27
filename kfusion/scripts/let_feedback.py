"""Extract observed LET stage ranges and check independent rounds offline.

The measured intervals include the generated scheduling checks and timestamps.
They are neither isolated instruction costs nor worst-case execution bounds.
"""

import csv
import gzip
import hashlib
import json
import re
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


def _guard_profile(root, name, results, phase_maxima):
    """Export observations, leaving all candidate selection to the LLVM pass."""
    def digest(value):
        return _digest(json.dumps(value,sort_keys=True,separators=(",",":")).encode())

    signatures, candidates, leads = set(), [], set()
    for row in results:
        arm = row["arm"]
        build = root / "build" / name / arm
        contract = read_json(build / "versioned_contract.json")
        contract.pop("entry_guard",None)
        contract.pop("guard_choice",None)
        signatures.add((digest(read_json(build / "plan.json")),digest(contract),
                        _digest((build / "kf_rosace.ko").read_bytes()),
                        _digest((build / "jobs.c.inc").read_bytes())))
        lead = row["worker_guard_ns"]
        require(lead not in leads and (lead == 0) == (arm == "baseline"),"ambiguous worker guard groups")
        leads.add(lead)
        require(row["matching_outputs"],"different outputs in guard comparison")
        # A late worker wakeup can miss the optional guard without missing
        # any LET deadline. Keep that counter separate from violations.
        violations = ("task_misses","batch_misses","omitted_commits","publication_unobserved",
                      "probe_misses","read_over_60us","write_over_60us")
        starts = phase_maxima[name,arm]
        require(min(starts)>=0,"missing worker calibration phase")
        candidates.append(dict(lead_ns=lead,entry_ns=round(row["entry_max_us"]*1000),
                               phase_start_max_ns=starts,
                               read_ns=round(row["read_max_us"]*1000),write_ns=round(row["write_max_us"]*1000),
                               callback_ns=round(row["irq_max_us"]*1000),probe_ns=round(row["probe_max_us"]*1000),
                               guard_late=row["guard_late"],guard_skipped=row["guard_skipped"],
                               failed=int(any(row[k] for k in violations)),rounds=row["trials"]))
    require(len(signatures)==1 and 0 in leads,"guard comparison changed the compiled workload")
    plan,contract,module,jobs = signatures.pop()
    counts = {r["irq_callbacks"] - r["trials"] for r in results}
    require(len(counts)==1 and min(counts)>0, "unequal guard opportunities")
    return dict(kind="worker_guard_v4",max_uncovered_ppm=1000,opportunities=counts.pop(),
                plan_sha256=plan,contract_sha256=contract,
                module_sha256=module,jobs_sha256=jobs,candidates=candidates)


def _check_storage_only(ref, candidate):
    """Regenerate both sides when different storage changes job pointer expressions."""
    from backend.synthesis.versioned_let import LETGraph
    from backend.synthesis.versioned_irq import channel_code, job_source
    plan = read_json(ref/"plan.json")
    require(plan == read_json(candidate/"plan.json") and "rosace" not in plan,
            "expected the same synthetic task plan")
    graph = LETGraph.parse(plan)
    base = read_json(ref/"versioned_contract.json")
    change = read_json(candidate/"versioned_contract.json")
    require(change.get("rt_analysis") and change["guard_choice"].get("same_exchange") is False
            and all(change.get(k)==base.get(k) for k in
                    ("exchange_program","read_versions","label_layout","batch_us","hyperperiod_batches"))
            and not base.get("label_layout"), "expected storage-only change")
    for folder, contract in ((ref,base),(candidate,change)):
        meta = read_json(folder/"measurement.json")
        require(meta["workload"]=="versioned_let" and
                [(c["name"],c["bytes"]) for c in contract["channels"]] ==
                [(c["name"],c["bytes"]) for c in plan["channels"]], "changed logical channels")
        _, exchange, _, inputs, outputs = channel_code(graph.tasks,graph.channels,contract)
        expected = job_source(graph.tasks,inputs,outputs,graph.batch)
        require((folder/"jobs.c.inc").read_text(encoding="utf-8") == expected,
                "job differs from regenerated computation")
        header = (folder/"exchange.h").read_text(encoding="utf-8").encode()
        require(header.endswith(("\n".join(exchange)+"\n").encode()) and
                _digest(header)==meta["host_abi"]["layout_sha256"],"wrong generated exchange")


def _check_policy_comparison(root, name, results):
    """Holdouts may contain identical executables. Never turn them into training data."""
    arms = {r["arm"]: r["worker_guard_ns"] for r in results}
    require(set(arms) == {"baseline", "guard80", "auto"} and arms["baseline"] == 0
            and arms["guard80"] == 80000, "expected baseline, fixed 80 us and automatic arms")
    build = root / "build" / name
    choice = read_json(build/"auto"/"versioned_contract.json").get("guard_choice", {})
    profile = read_json(root/(name+".guard.json"))
    canonical = lambda value: _digest(json.dumps(value,sort_keys=True,separators=(",",":")).encode())
    require(choice.get("profile_sha256") == canonical(profile)
            and choice.get("lead_ns") == arms["auto"]
            and arms["auto"] in {c["lead_ns"] for c in profile["candidates"]},
            "automatic lead or calibration mismatch")
    ref = build/"baseline"
    require(canonical(read_json(ref/"plan.json")) == profile["plan_sha256"]
            and canonical(read_json(ref/"versioned_contract.json")) == profile["contract_sha256"]
            and _digest((ref/"kf_rosace.ko").read_bytes()) == profile["module_sha256"]
            and _digest((ref/"jobs.c.inc").read_bytes()) == profile["jobs_sha256"],
            "calibration differs from long-run baseline")
    for arm in arms:
        binary = build/arm
        if (binary/"jobs.c.inc").read_bytes() != (ref/"jobs.c.inc").read_bytes():
            require(arm=="auto" and choice.get("same_exchange") is False,
                    "computation changed between policies")
            _check_storage_only(ref,binary)
        if arm == "guard80" or (arm == "auto" and choice.get("same_exchange")):
            require((binary/"kf_rosace.ko").read_bytes() == (ref/"kf_rosace.ko").read_bytes(),
                    "kernel differs despite unchanged exchange")


def replay_joint(root, out):
    """Replay a complete matrix. Keep the maximizing sample and each logical event stream."""
    import heapq
    import math
    from collections import defaultdict
    if __package__:
        from .analyze_versioned_ablation import aggregate, write_csv
    else:
        from analyze_versioned_ablation import aggregate, write_csv
    def mean_worst(v,count):
        return round(sum(heapq.nlargest(count,v))/(1000*count),6)

    with (root / "matrix.tsv").open(newline="") as f:
        matrix = list(csv.DictReader(f, delimiter="\t"))
    rows, tasks, events, peaks, raw_manifest = [], [], [], [], []
    expected = set()
    signals = defaultdict(set)
    plans = defaultdict(set)
    groups = defaultdict(list)
    phase_maxima = {}
    for order, item in enumerate(matrix, 1):
        name, rnd, arm = item["case"], int(item["round"]), item["arm"]
        require(all(s and s not in (".","..") and Path(s).name == s for s in (name,arm)), "invalid trial name")
        key = (name,rnd,arm)
        require(key not in expected and rnd > 0, "duplicate or invalid trial")
        expected.add(key)
        trial = root / "formal" / f"r{rnd}" / name / arm
        build = root / "build" / name / arm
        info = read_json(build / "measurement.json")
        contract = read_json(build / "versioned_contract.json")
        require(info["mode"] == 3 and contract["arm"] == "irq-budget", "mixed experiment modes")
        for filename, hashes in ((trial,"sha256.txt"),(build,"experiment-build.sha256")):
            checked = _hashes(filename / hashes)
            for file,digest in checked.items():
                require(Path(file).name == file and _digest((filename / file).read_bytes()) == digest,
                        f"{filename}: checksum for {file}")
                raw_manifest.append(f"{digest}  {(filename/file).relative_to(root).as_posix()}")
        with (trial / "per_trial.csv").open(newline="") as f:
            saved, = csv.DictReader(f)
        seconds = int(saved["seconds_configured"])
        cycles, remainder = divmod(seconds*10**9, info["target"]["batch_ns"])
        require(not remainder and cycles % contract["hyperperiod_batches"] == 0, "partial hyperperiod")
        plans[name].add((_digest((build/"plan.json").read_bytes()), seconds, contract["budget"]["limit_ns"]))
        row, raw, samples = _replay(trial,build,cycles,True,timing=events)
        guard = contract.get("entry_guard")
        late = skipped = 0
        if guard:
            counter = re.findall(r"^guard_late=(\d+) guard_skipped=(\d+)$",
                                 (trial/"runner.log").read_text(),re.M)
            require(len(counter)==1, f"{trial}: missing worker guard counters")
            late,skipped = map(int,counter[0])
            require(late+skipped<=cycles and 0 < guard["lead_ns"] <= guard["budget_ns"]
                    <= info["target"]["batch_ns"]//20, f"{trial}: invalid worker guard")
        row.update(worker_guard_ns=guard["lead_ns"] if guard else 0,
                   guard_late=late,guard_skipped=skipped,
                   kernel_sha256=_digest((build/"kf_rosace.ko").read_bytes()))
        start = float((trial/"start.txt").read_text())
        end = float((trial/"end.txt").read_text())
        pressure = (trial/"pressure.log").read_text().splitlines()
        row["pressure_completions"] = sum(start <= float(line.split()[1]) < end
                                          for line in pressure if line.startswith("P_END "))
        require(row["completed"] and row["pressure_command_pct"] > 0 and row["probe_samples"] > 0,
                f"{trial}: incomplete trace")
        signals[name].add(row["data_sha256"])
        with (trial/"trace.bin.tasks.csv").open(newline="") as f:
            tasks.extend(dict(workload=name,round=rnd,arm=arm,**t) for t in csv.DictReader(f))
        peaks.extend(samples)
        trace = struct.Struct(info["trace"]["format"])
        values = [r[:7] for r in trace.iter_unpack(raw)]
        cycle = contract["hyperperiod_batches"]
        starts = phase_maxima.setdefault((name,arm),[-1]*cycle)
        for tick,record in enumerate(values):
            phase = tick % cycle
            starts[phase] = max(starts[phase],record[2]-record[0])
        reads = [r[4]-r[0] for r in values[:-1]]
        writes = [r[3]-r[0] for r in values[1:]]
        callbacks = [r[6] for r in values]
        tail = math.ceil(len(reads)/1000)
        row.update(order=order,seconds=seconds,tail_samples=tail,
                   read_tail_mean_us=mean_worst(reads,tail),write_tail_mean_us=mean_worst(writes,tail),
                   entry_max_us=max(r[1]-r[0] for r in values)/1000,
                   exchange_max_us=max(r[4]-r[2] for r in values[:-1])/1000,
                   irq_to_read_max_us=max(r[4]-r[1] for r in values[:-1])/1000,
                   irq_mean_us=round(sum(callbacks)/len(callbacks)/1000,6),
                   runner_cpu_pct=float(saved["runner_cpu_utilization_pct"]))
        rows.append(row)
        groups[name,arm].append((row,reads,writes,callbacks))
    require(rows and all(len(v)==1 for v in plans.values()), "plans, durations or budgets differ")
    require({f.relative_to(root/"formal").as_posix() for f in (root/"formal").glob("r*/*/*/runner.exit")}
            == {f"r{r}/{name}/{arm}/runner.exit" for name,r,arm in expected}, "matrix does not cover every trial")
    across = list(aggregate(rows))
    for result in across:
        name,arm = result["workload"],result["arm"]
        runs = groups[name,arm]
        require({r[0]["round"] for r in runs} == {r[0]["round"] for r in groups[name,"baseline"]},
                f"{name}: missing paired trials")
        _,reads,writes,callbacks = [list(x) for x in zip(*runs)]
        require(len({x[0]["worker_guard_ns"] for x in runs})==1, f"{name}: guard varies across rounds")
        result.update(worker_guard_ns=runs[0][0]["worker_guard_ns"],
                      guard_late=sum(x[0]["guard_late"] for x in runs),
                      guard_skipped=sum(x[0]["guard_skipped"] for x in runs),
                      pressure_completions=sum(x[0]["pressure_completions"] for x in runs))
        reads,writes,callbacks = (sum(seq,[]) for seq in (reads,writes,callbacks))
        tail = math.ceil(len(reads)/1000)
        result.update(tail_samples=tail,read_tail_mean_us=mean_worst(reads,tail),write_tail_mean_us=mean_worst(writes,tail),
                      irq_mean_us=round(sum(callbacks)/len(callbacks)/1000,6),
                      runner_cpu_pct=round(sum(x[0]["runner_cpu_pct"] for x in runs)/len(runs),6),
                      matching_outputs=len(signals[name])==1)
        for field in ("entry_max_us","irq_to_read_max_us","exchange_max_us"):
            result[field] = max(x[0][field] for x in runs)
        for direction in ("read","write"):
            by_task = defaultdict(list)
            for e in events:
                if (e["workload"],e["arm"],e["direction"]) == (name,arm,direction) and e["samples"]:
                    by_task[e["task"]].append(e)
            result[direction+"_task_spread_us"] = max(
                (max(e["max_offset_ns"] for e in group)-min(e["min_offset_ns"] for e in group)
                 for group in by_task.values()),default=0)/1000
    profiles = {}
    for name in plans:
        if any(x["worker_guard_ns"] for x in rows if x["workload"]==name):
            require(all(not (x["throttled_before"] or x["throttled_after"])
                        for x in rows if x["workload"]==name),"throttled guard measurement")
            results = [r for r in across if r["workload"]==name]
            if any(r["arm"] == "auto" for r in results):
                _check_policy_comparison(root, name, results)
            else:
                profiles[name] = _guard_profile(root,name,results,phase_maxima)
    out.mkdir(parents=True,exist_ok=False)
    for name,profile in profiles.items():
        (out/(name+".guard.json")).write_text(json.dumps(profile,indent=2)+"\n",encoding="utf-8")
    for file,values in (("per_trial",rows),("across_rounds",across),("by_task",tasks),
                        ("event_timing",events),("peak_breakdown",peaks)):
        write_csv(out/(file+".csv"),values)
    (out/"raw.sha256").write_text("\n".join(sorted(set(raw_manifest)))+"\n")
    print(f"{len(rows)} trials replayed in {out}")
