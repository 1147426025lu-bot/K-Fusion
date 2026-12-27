#!/usr/bin/env bash
# One additional independent workload, or an explicitly identified replication.
set -euo pipefail
env=$1
name=$2
run=$3
ref=${4:-guard-phase}
tag=${5:-432d01c}
export PYTHONDONTWRITEBYTECODE=1
base=$PWD
case "$env" in ipc|cpu) ;; *) exit 2;; esac
case "$name" in rosace|shared4|single|waters_chain) ;; *) exit 2;; esac
[[ "$run" =~ ^[a-zA-Z0-9_]+$ && "$tag" =~ ^[0-9a-f]{7}$ ]]
d="$base/$run"
mkdir "$d"
exec >"$d/session.log" 2>&1
trap 'echo $? > "$d/status"' EXIT
src=$base/$ref
export KF_LET_PLUGIN=${KF_LET_PLUGIN:-"$base/phase-cmake/KFusionLETJointPass.so"}
test ! -d /sys/module/kf_rosace
cd "$src/kfusion"
test "$(git rev-parse --short=7 HEAD)" = "$tag"
test -z "$(git status --porcelain)"
sha256sum "$KF_LET_PLUGIN" "$base"/{run.sh,extra.sh,let_feedback.py,replay_versioned.py,victim}
plan="$base/matrix/plans/$name.json"
if [[ "$name" == rosace ]];then plan=examples/rosace_let/plan.json; fi
train="$d/train-$env-$name"
root="$d/test-$env-$name"
build(){
 local out=$1 lead=$2
 shift 2
 python3 scripts/kfusion.py compile-let "$plan" --optimize --guard-budget-ns "$lead" --max-cycles 300000 --out "$out" "$@"
 (cd "$out";sha256sum *.json *.h *.c *.ko *.inc runner Makefile >experiment-build.sha256)
}
run_trial(){
 local target=$1 seconds=$2
 shift 2
 cp "$base/victim" "$target/"
 printf 'case\tround\tarm\n' > "$target/matrix.tsv"
 for arm in "$@";do printf '%s\t1\t%s\n' "$name" "$arm" >> "$target/matrix.tsv";done
 PRESSURE=$env KF_SWEEP_DIR="$target" KF_SECONDS=$seconds bash "$base/run.sh" "$src" formal
 (cd "$base"; PYTHONPATH="$src/kfusion/scripts" python3 -B -c 'import let_feedback as lf,sys;from pathlib import Path; root=Path(sys.argv[1]);lf.replay_joint(root,root/"replay")' "$target")
 cat "$target/replay/across_rounds.csv"
 (cd "$target";sha256sum -c --status replay/raw.sha256)
 sha256sum "$target"/replay/*.csv >"$target/verified"
}
for lead in 0 32 56 80;do
 arm=guard$lead
 if ((lead==0));then arm=baseline;fi
 build "$train/build/$name/$arm" "$((1000*lead))"
done
run_trial "$train" 24 guard56 baseline guard80 guard32
mkdir -p "$root/build/$name"
cp -r "$train/build/$name/baseline" "$train/build/$name/guard80" "$root/build/$name/"
cp "$train/replay/$name.guard.json" "$root/"
build "$root/build/$name/auto" 80000 --feedback "$root/$name.guard.json"
grep -A9 '"guard_choice"' "$root/build/$name/auto/versioned_contract.json"
run_trial "$root" 600 auto guard80 baseline
echo "DONE $name $(date -Is)"
