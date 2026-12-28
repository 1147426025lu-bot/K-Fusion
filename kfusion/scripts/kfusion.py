#!/usr/bin/env python3
"""Compile LET read/write policies and run or replay configured ROSACE experiments."""
import argparse
import csv
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tomllib

from analyze_rosace_600 import CHECKER_SHA, RunSpec, analyze_round, require, write_csv

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from backend.synthesis.rosace_irq import measurement_contract, parse as parse_rosace


def dump(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def source_version():
    cmd = ["git", "-C", str(ROOT)]
    return {
        "commit": subprocess.check_output(cmd + ["rev-parse", "HEAD"], text=True).strip(),
        "dirty": bool(subprocess.check_output(cmd + ["status", "--porcelain"], text=True).strip()),
    }


def positive(value, field):
    require(type(value) is int and value > 0, f"{field} must be a positive integer")
    return value


def read_config(args):
    config = tomllib.loads(args.config.read_text(encoding="utf-8"))
    require(config["workload"] == "rosace", "unified entry currently supports ROSACE")
    plan_path = (args.config.parent / config["plan"]).resolve()
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    _, original_plan = parse_rosace(plan_path.parent)
    require(plan == original_plan, "ROSACE task plan does not match the application")
    contract = measurement_contract(plan)
    exp = config["experiment"]
    target = contract["target"]
    cycles = args.cycles if args.cycles is not None else exp["cycles"]
    positive(cycles, "cycles")
    require(cycles <= target["max_cycles"] and cycles % target["hyperperiod_cycles"] == 0,
            f"cycles must be a multiple of {target['hyperperiod_cycles']} and at most {target['max_cycles']}")
    host_cpu = exp["management_cpu"]
    require(type(host_cpu) is int and host_cpu >= 0 and host_cpu != target["cpu"],
            "management_cpu must be a nonnegative CPU distinct from the workload CPU")
    orders = exp["orders"]
    groups = {item["group"] for item in contract["modes"]}
    require(bool(orders) and all(isinstance(o, list) and len(o)==len(groups) and set(o)==groups for o in orders),
            "each round must contain all five modes exactly once")
    count = args.rounds if args.rounds is not None else len(orders)
    require(1 <= count <= len(orders), "round count exceeds configured orders")
    load = config["pressure"]
    positive(load["lead_seconds"], "pressure lead")
    positive(load["timeout_seconds"], "pressure timeout")
    require(isinstance(load["hackbench_args"], list) and load["hackbench_args"] and
            all(isinstance(x, str) and "\x00" not in x for x in load["hackbench_args"]),
            "hackbench_args must be a nonempty list of strings")
    analysis = config["analysis"]
    window = positive(analysis["window_us"], "window_us")
    onera_cycles = positive(analysis["onera_cycles"], "onera_cycles")
    require(onera_cycles * target["batch_ns"] == 600_000_000_000,
            "ONERA LevelChange validation requires 600 seconds")
    references = {k:v for k,v in analysis.items() if k.isdecimal()}
    require(all(isinstance(v, str) and re.fullmatch("[0-9a-f]{64}", v) for v in references.values()),
            "reference values must be SHA-256 digests")
    manifest = {
        **contract,
        "inputs": {"plan_sha256": digest(plan_path), "config_sha256": digest(args.config)},
        "experiment": {"cycles":cycles, "orders":orders[:count], "management_cpu":host_cpu},
        "pressure": load,
        "analysis": {"window_ns":window*1000, "onera_cycles":onera_cycles, "reference_sha256":references},
    }
    return plan_path, manifest


def build(plan, manifest, root, emit_only=False):
    origin = source_version()
    root.mkdir(parents=True, exist_ok=False)
    case = root/"rosace"
    entry = next((ROOT/"scripts").glob("fusion_codegen__*.py"))
    subprocess.run([sys.executable, str(entry), str(plan), "--mt-irq-out", str(case)], check=True)
    generated = json.loads((case/"measurement.json").read_text(encoding="utf-8"))
    require(all(manifest[k] == v for k,v in generated.items()), "generated measurement schema disagrees with configuration")
    dump(case/"measurement.json", manifest)
    dump(root/"source.json", origin)
    (root/"commit.txt").write_text(origin["commit"]+"\n")
    if not emit_only:
        subprocess.run(["make","-s","-C",str(case)],check=True)
        files = ("runner","kf_rosace.ko","plan.json","measurement.json","trace_abi.h","host_abi.h")
        with (root/"build.sha256").open("w",encoding="ascii") as f:
            for name in files:
                f.write(f"{digest(case/name)}  rosace/{name}\n")


def checker_for(args, spec):
    if spec.cycles != spec.onera_cycles:
        return None
    require(args.checker is not None, "--checker is required to verify a 600-second LevelChange experiment")
    require(digest(args.checker) == CHECKER_SHA, "unexpected ONERA checker version")
    return args.checker.resolve()


def run_round(build_dir, run_dir, order, manifest):
    experiment = manifest["experiment"]
    target = manifest["target"]
    load = manifest["pressure"]
    modes = {m["group"]:m["id"] for m in manifest["modes"]}
    cycles = experiment["cycles"]
    duration_ns = cycles * target["batch_ns"]
    max_seconds = (duration_ns+999_999_999)//1_000_000_000 + 15
    logfile = run_dir.with_suffix(".session.log")
    cmd = ["taskset","-c",str(experiment["management_cpu"]),
           "bash",str(ROOT/"scripts/run_rosace_600.sh"),str(build_dir),str(run_dir),
           str(cycles),str(target["cpu"]),str(load["lead_seconds"]),str(load["timeout_seconds"]),
           str(max_seconds)," ".join(str(modes[g]) for g in order),*load["hackbench_args"]]
    print(f"{run_dir.name}: running {' '.join(order)}, {cycles} cycles per mode", flush=True)
    with logfile.open("w",encoding="utf-8") as f:
        rc = subprocess.run(cmd, stdout=f, stderr=subprocess.STDOUT).returncode
    if run_dir.is_dir():
        shutil.copyfile(logfile,run_dir/"session.log")
    return rc


def verify_round(run, order, manifest, expected_plan):
    require(json.loads((run/"plan.json").read_text(encoding="utf-8")) == expected_plan,
            f"{run} plan differs from the selected experiment")
    modes = {m["group"]:str(m["id"]) for m in manifest["modes"]}
    log = (run/"session.log").read_text(encoding="utf-8")
    require(re.findall(r"^BEGIN (\d) ",log,re.M)==[modes[g] for g in order], f"{run} round order differs")
    require(re.search(r"^SESSION_END 0 ",log,re.M) and
            re.findall(r"^END (\d) 0 ",log,re.M)==[modes[g] for g in order] and
            re.findall(r"^PRESSURE_ALIVE (\d) 0$",log,re.M)==[modes[g] for g in order], f"{run} incomplete run")
    found = re.findall(r"^GIT_COMMIT ([0-9a-f]{40})$",log,re.M)
    require(len(found)==1 and found[0]==(run/"commit.txt").read_text().strip(), f"{run} source commit differs")
    file_hashes = {name:sha for sha,name in
                   (line.split() for line in (run/"build.sha256").read_text().splitlines())}
    for f in ("runner","kf_rosace.ko","plan.json"):
        require(digest(run/f)==file_hashes["rosace/"+f],f"{run} {f} checksum")
    if (run/"measurement.json").exists():
        require(digest(run/"measurement.json")==file_hashes["rosace/measurement.json"], f"{run} schema checksum")
        prior = json.loads((run/"measurement.json").read_text(encoding="utf-8"))
        require(all(prior[k]==manifest[k] for k in ("schema_version","target","trace","tasks","modes","control","experiment","pressure","analysis")),
                f"{run} measurement contract differs")
        if "host_abi" in prior:
            require(prior["host_abi"]==manifest["host_abi"] and
                    digest(run/"host_abi.h")==file_hashes["rosace/host_abi.h"],
                    f"{run} host ABI contract differs")
    return found[0], {k:v for k,v in file_hashes.items() if k.startswith("rosace/")}


def aggregate(trials, manifest):
    summary = []
    for mode in manifest["modes"]:
        group = [r for r in trials if r["group"]==mode["group"]]
        result = dict(group=mode["group"],mode=mode["label"],rounds=len(group),
                      duration_s=sum(r["measured_duration_s"] for r in group),
                      periods=sum(r["periods_recorded"] for r in group))
        for kind in ("read","write"):
            field=f"max_{kind}_us"
            peak=max(group,key=lambda r:r[field])
            result[field]=peak[field]
            result[f"peak_{kind}_round"]=peak["round"]
            result[f"min_of_{kind}_maxima_us"]=min(r[field] for r in group)
        for field in ("read_over","write_over","over_either","missed_batches","task_jobs",
                      "task_logical_misses","task_publication_unobserved"):
            result[field]=sum(r[field] for r in group)
        result.update(onera_passes=sum(r["onera_pass"] is True for r in group),
                      reference_matches=sum(r["reference_match"] is True for r in group),
                      max_complete_us=max(r["max_complete_us"] for r in group))
        summary.append(result)
    return summary


def check_expected(output, expected):
    files = ("per_trial.csv", "across_rounds.csv", "by_task.csv", "control_checks.csv")
    for name in files:
        def rows(path):
            with path.open(newline="",encoding="utf-8-sig") as f:
                return list(csv.DictReader(f))
        before, after = rows(expected/name), rows(output/name)
        require(len(before)==len(after),f"{name} row count differs")
        for i,(a,b) in enumerate(zip(before,after),1):
            different=[key for key in a if a[key]!=b.get(key)]
            require(not different,f"{name}:{i} fields differ: {', '.join(different)}")
    dump(output/"verification.json",{"status":"match", "compared":[
        {"name":f,"reference_sha256":digest(expected/f),"actual_sha256":digest(output/f)}
        for f in files],
        "trials":len(rows(output/"per_trial.csv"))})
    print("Verified all prior fields in four result tables.",flush=True)


def replay(plan, manifest, data, output, checker, expected=None):
    output.mkdir(parents=True, exist_ok=False)
    dump(output/"measurement.json",manifest)
    spec = RunSpec.from_manifest(manifest)
    expected_plan = json.loads(plan.read_text(encoding="utf-8"))
    rows, tasks, origins = [], [], []
    for n,order in enumerate(manifest["experiment"]["orders"],1):
        run = data/f"r{n}"
        origins.append(verify_round(run,order,manifest,expected_plan))
        group_rows = analyze_round(run,output/f"r{n}",checker,spec=spec)
        for i,r in enumerate(group_rows):
            require(r["task_jobs"] is not None and r["periods_recorded"]==spec.cycles,
                    f"missing task results for R{n} {r['group']}")
            rows.append(dict(round=n,order_position=order.index(r["group"])+1,**r))
            with (run/f"group-{i}"/"trace.bin.tasks.csv").open(newline="",encoding="utf-8") as f:
                tasks.extend(dict(round=n,group=r["group"],**t) for t in csv.DictReader(f))
    require(all(x==origins[0] for x in origins),"rounds use different source or build versions")
    write_csv(output/"per_trial.csv",rows)
    write_csv(output/"across_rounds.csv",aggregate(rows,manifest))
    write_csv(output/"by_task.csv",tasks)
    fields=("round","group","signal_sha256","reference_match","P2_pct","P4_pct","altitude_peak_m",
            "altitude_final_m","max_airspeed_error_mps","onera_pass")
    write_csv(output/"control_checks.csv",[{f:r[f] for f in fields} for r in rows])
    dump(output/"provenance.json",{
        "analysis_source":source_version(),
        "measured_source_commit":origins[0][0],
        "measured_build_sha256":origins[0][1],
        "runs":len(rows),
        "onera_checked":checker is not None,
        "signal_match":all(r["reference_match"] is True for r in rows),
    })
    if expected:
        check_expected(output,expected)
    require(spec.reference_sha is None or all(r["reference_match"] is True for r in rows),
            "published signals differ from the configured reference; results were saved")
    require(checker is None or all(r["onera_pass"] is True for r in rows),
            "ONERA validation failed; results were saved")
    print(f"{len(rows)} trials summarized in {output}",flush=True)


def exchange_summary(contract):
    rows = contract["boundaries"]
    return dict(policy=contract["policy"],
                logical_reads=contract.get("version_reuse", {}).get("logical_reads", sum(
                    contract["hyperperiod_batches"] // rule["stride"] for rule in contract["read_versions"])),
                physical_captures=sum(len(row["capture"]) for row in rows),
                publications=sum(len(row["publish"]) for row in rows),
                copied_bytes=sum(row["exchange_copy_bytes"] for row in rows),
                payload_bytes=contract["payload_bytes"],
                estimated_write_ns=contract["max_estimated_write_ns"],
                estimated_read_ns=contract["max_estimated_read_ns"],
                storage=[channel["storage"] for channel in contract["channels"]])


def calibrate_let(args):
    from let_feedback import build_feedback
    from backend.synthesis.versioned_let import LETGraph

    graph = LETGraph.parse(json.loads(args.plan.read_text(encoding="utf-8")))
    feedback, validation = build_feedback(args.data, args.workload or args.plan.stem, args.train_rounds,
                                          args.holdout_rounds, graph.plan)
    args.out.mkdir(parents=True, exist_ok=False)
    dump(args.out / "feedback.json", feedback)
    dump(args.out / "validation.json", validation)


def compile_let(args):
    from backend.synthesis.versioned_irq import emit_versioned
    from backend.synthesis.versioned_let import Budget

    plan = json.loads(args.plan.read_text(encoding="utf-8"))
    feedback = None
    rt_model = None
    if args.rt_model:
        require(args.optimize and args.feedback and args.guard_budget_ns and args.arm=="irq-budget"
                and not args.compare, "--rt-model requires --optimize, --feedback and --guard-budget-ns")
        rt_model = json.loads(args.rt_model.read_text(encoding="utf-8"))
        require(isinstance(rt_model,dict),"expected RT model object")
    if args.feedback:
        require(args.optimize and args.arm == "irq-budget", "--feedback requires --optimize with irq-budget")
        feedback = json.loads(args.feedback.read_text(encoding="utf-8"))
        require(isinstance(feedback, dict), "expected a feedback object")
    if args.emit_guard_probes:
        require(args.emit_only and rt_model and rt_model.get("phase_search"),
                "--emit-guard-probes requires --emit-only and phase_search in --rt-model")
    output = args.out.resolve()
    origin = source_version()
    configs = [(output, args.optimize, args.reuse_only)]
    if args.compare:
        require(not (plan.get("adapter") or "rosace" in plan),
                "comparison requires generated read-only LET jobs")
        output.mkdir(parents=True, exist_ok=False)
        configs = [(output / "baseline", False, False), (output / "reuse", False, True),
                   (output / "optimized", True, False)]
    contracts = []
    for directory, optimize, reuse_only in configs:
        contracts.append(emit_versioned(plan, directory, args.arm, Budget(args.budget_ns), args.pool_bytes,
                                       args.plan.resolve().parent, optimize=optimize, reuse_only=reuse_only,
                                       feedback=feedback, guard_budget_ns=args.guard_budget_ns,
                                         max_cycles=args.max_cycles,rt_model=rt_model))
        dump(directory / "source.json", origin)
        if not args.emit_only:
            subprocess.run(["make", "-s", "-C", str(directory)], check=True)
    if args.emit_guard_probes:
        # No policy decision here. Reuse the identical reference graph and
        # fixed-lead codegen for all requested calibration-only variants.
        from backend.synthesis.let_joint_pass import digest as graph_digest
        spec=contracts[0]["rt_analysis"]["phase_search"]
        for lead in spec["next_calibration_ns"]:
            dest=output/"calibration"/str(lead)
            variant=emit_versioned(plan,dest,args.arm,Budget(args.budget_ns),args.pool_bytes,
                                   args.plan.resolve().parent,optimize=True,guard_budget_ns=lead,
                                   max_cycles=args.max_cycles)
            guard=variant.pop("entry_guard",{})
            require(guard.get("lead_ns")==lead and graph_digest(variant)==feedback["contract_sha256"],
                    "calibration variant does not reproduce reference exchange")
            dump(dest/"source.json",origin)
    if args.compare:
        dump(output / "comparison.json", [exchange_summary(c) for c in contracts])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command",required=True)
    for name in ("build","experiment","replay"):
        sub=commands.add_parser(name)
        sub.add_argument("config",type=Path)
        sub.add_argument("--out",type=Path,required=True)
        sub.add_argument("--cycles",type=int)
        sub.add_argument("--rounds",type=int)
        if name=="build":
            sub.add_argument("--emit-only",action="store_true")
        else:
            sub.add_argument("--checker",type=Path)
        if name=="replay":
            sub.add_argument("--data",type=Path,required=True)
            sub.add_argument("--expect",type=Path)
    from backend.synthesis.versioned_let import ARMS, MAX_POOL_BYTES

    replay_joint_cmd = commands.add_parser("replay-joint", help="verify a compressed joint-pass experiment matrix")
    replay_joint_cmd.add_argument("--data", type=Path, required=True)
    replay_joint_cmd.add_argument("--out", type=Path, required=True)
    calibration = commands.add_parser("calibrate-let", help="estimate LET stage ranges from disjoint trace rounds")
    calibration.add_argument("plan", type=Path)
    calibration.add_argument("--workload", help="workload directory name, defaults to the plan stem")
    calibration.add_argument("--data", type=Path, required=True)
    calibration.add_argument("--train-rounds", type=int, nargs="+", default=[1, 2])
    calibration.add_argument("--holdout-rounds", type=int, nargs="+", default=[3])
    calibration.add_argument("--out", type=Path, required=True)
    versioned = commands.add_parser("compile-let", help="compile a versioned periodic LET task graph")
    versioned.add_argument("--feedback", type=Path, help="feedback.json from calibrate-let for --optimize")
    versioned.add_argument("--guard-budget-ns", type=int, default=0,
                           help="maximum FIFO worker wait before each boundary, up to 5%% of the batch")
    versioned.add_argument("--emit-guard-probes",action="store_true",
                           help="emit calibration-only sources for leads requested by LLVM (requires --emit-only)")
    versioned.add_argument("--rt-model",type=Path,help="budgeted uncertainty and fixed-priority peer workload JSON")
    versioned.add_argument("--max-cycles", type=int, help="compile a larger trace capacity for long trials")
    versioned.add_argument("plan", type=Path)
    versioned.add_argument("--out", type=Path, required=True)
    versioned.add_argument("--arm", choices=ARMS, default="irq-budget")
    versioned.add_argument("--budget-ns", type=int, default=20_000)
    versioned.add_argument("--pool-bytes", type=int, default=MAX_POOL_BYTES)
    versioned.add_argument("--emit-only", action="store_true")
    optimization = versioned.add_mutually_exclusive_group()
    optimization.add_argument("--optimize", action="store_true",
                              help="combine equivalent reads, specialize exchanges and minimize both IRQ path peaks")
    optimization.add_argument("--compare", action="store_true",
                              help="generate baseline, reuse-only and optimized builds from the same plan")
    optimization.add_argument("--reuse-only", action="store_true",
                              help="reuse unchanged inputs only, preserving the original storage policy")
    args=parser.parse_args()
    try:
        if args.command == "replay-joint":
            from let_feedback import replay_joint
            replay_joint(args.data, args.out)
            return
        if args.command == "calibrate-let":
            calibrate_let(args)
            return
        if args.command == "compile-let":
            compile_let(args)
            return
        plan,manifest=read_config(args)
        output=args.out.resolve()
        if args.command=="build":
            build(plan,manifest,output,args.emit_only)
        else:
            checker=checker_for(args,RunSpec.from_manifest(manifest))
            if args.command=="experiment":
                output.mkdir(parents=True,exist_ok=False)
                build_dir=output/"build"
                build(plan,manifest,build_dir)
                data=output/"runs"
                data.mkdir()
                for n,order in enumerate(manifest["experiment"]["orders"],1):
                    run=data/f"r{n}"
                    rc=run_round(build_dir,run,order,manifest)
                    require(rc==0,f"R{n} failed with status {rc}; see {run.with_suffix('.session.log')}")
                replay(plan,manifest,data,output/"results",checker)
            else:
                replay(plan,manifest,args.data.resolve(),output,checker,args.expect)
    except (KeyError, TypeError, ValueError, OSError, subprocess.CalledProcessError) as exc:
        parser.exit(1,f"kfusion: {exc}\n")


if __name__=="__main__":
    main()
