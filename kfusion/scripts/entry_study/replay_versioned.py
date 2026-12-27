"""Run the exact pinned per-trial measurement replayer and preserve its decision."""
import argparse
import importlib.util
from pathlib import Path
import re

if __name__ == "__main__":
    ap=argparse.ArgumentParser()
    ap.add_argument("checkout",type=Path)
    ap.add_argument("trial",type=Path)
    ap.add_argument("build",type=Path)
    ap.add_argument("seconds",type=int)
    a=ap.parse_args()
    spec=importlib.util.spec_from_file_location("reference",a.checkout/"kfusion/scripts/analyze_versioned_ablation.py")
    mod=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    timing=mod.read_json(a.build/"measurement.json")["target"]["batch_ns"]
    row,by_task=mod.replay(a.trial,a.build,a.seconds*1_000_000_000//timing)
    log=(a.trial/"runner.log").read_text()
    usage=re.search(r"cpu_us=(\d+)",log)
    row["runner_cpu_utilization_pct"]=round(int(usage[1])/(a.seconds*10000),4) if usage else ""
    row["seconds_configured"]=a.seconds
    mod.write_csv(a.trial/"per_trial.csv",[row])
    mod.write_csv(a.trial/"by_task.csv",by_task)
    print(f"{row['workload']} round={row['round']} {row['arm']} complete={row['completed']} "
          f"read={row['read_max_us']} write={row['write_max_us']} misses={row['task_misses']}",flush=True)
