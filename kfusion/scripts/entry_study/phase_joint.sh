#!/bin/bash
# Serial validation on the Pi. No other measurement may own CPU 3.
set -euo pipefail
cd "$(dirname "$0")/../.."
base=$(realpath "$1")
dest=$(realpath -m "$2")
export PYTHONPATH=$PWD PYTHONDONTWRITEBYTECODE=1
export KF_LET_PLUGIN="$dest/KFusionLETJointPass.so"
mode=${3:-check}
test "$(uname -m)" = aarch64
test "$(cat "$base/queue.exit")" = 0
test ! -d /sys/module/kf_rosace
exec 8>"$HOME/kfusion_results/.supplement-cpu3.lock"
flock -n 8
if [[ $mode == extend ]];then
  # Keep both original rounds, rotate every arm through every position
  # once and pool all six rounds. No candidate-dependent stopping.
  previous=$(realpath "$4")
  pair=$5
  case "$pair" in cpu-shared4|ipc-shared4) ;; *) exit 2;; esac
  train="$previous/$pair-train"
  git diff --exit-code "$(cat "$train/revision")" HEAD -- backend scripts/let_feedback.py scripts/entry_study/run.sh
  mkdir "$dest"
  git rev-parse HEAD >"$dest/revision"
  export KF_SWEEP_DIR="$dest/training" PRESSURE=${pair%%-*} KF_SECONDS=60 KF_MONITOR=1 KF_BOTH_RESPONSES=1
  cp -a "$train/training" "$KF_SWEEP_DIR"
  for arm in baseline guard48 guard52 edge;do
    for rnd in 1 2;do test -f "$KF_SWEEP_DIR/formal/r$rnd/shared4/$arm/checked";done
  done
  arms=(baseline guard48 guard52 edge)
  for ((r=3;r<=6;r++));do
    for ((k=0;k<4;k++));do
      printf 'shared4\t%s\t%s\n' "$r" "${arms[(k+r-3)%4]}" >>"$KF_SWEEP_DIR/matrix.tsv"
    done
  done
  KF_PARENT_LOCK=8 bash scripts/entry_study/run.sh "$(realpath ..)" formal
  python3 -c 'from scripts.let_feedback import replay_joint; from pathlib import Path; import sys; replay_joint(*map(Path,sys.argv[1:]))' "$KF_SWEEP_DIR" "$dest/profile"
  echo EXTENDED_OK
  exit
fi
if [[ $mode == refresh || $mode == calibrate ]];then
  # A separate fixed-length training matrix. Use the uniform grid edge
  # and its highest suggested interior probe from the prior compilation.
  previous=$(realpath "$4")
  pair=$5
  case "$pair" in cpu-shared4|ipc-shared4) ;; *) exit 2;; esac
  name=${pair#*-}
  mkdir "$dest"
  git rev-parse HEAD >"$dest/revision"
  git diff --exit-code "$(cat "$previous/revision")" HEAD -- backend/pass backend/synthesis/let_joint_pass.py backend/synthesis/versioned_irq.py
  sha256sum -c "$previous/compiler.sha256"
  cp "$previous/KFusionLETJointPass.so" "$KF_LET_PLUGIN"
  sha256sum "$KF_LET_PLUGIN" >"$dest/compiler.sha256"
  export KF_SWEEP_DIR="$dest/training" PRESSURE=${pair%%-*} KF_SECONDS=24 KF_MONITOR=1 KF_BOTH_RESPONSES=1
  if [[ $mode == calibrate ]];then export KF_SECONDS=60;fi
  mkdir "$KF_SWEEP_DIR"
  python3 - "$base" "$previous" "$pair" "$KF_SWEEP_DIR" "$mode" <<'PY'
import sys
from pathlib import Path
from scripts.entry_study.phase_joint import obj, emit_versioned, Budget
base,previous,pair,dest,mode=sys.argv[1:]
base,previous,dest=map(Path,(base,previous,dest))
name=pair.split("-")[1]
old=previous/pair/"build"/name/"bounded"
req=obj(old/"guard_search.json")
prior=obj(old/"versioned_contract.json")
if any(x["guard_limit_ns"]!=int((previous/"guard-limit-ns").read_text())
       for x in prior["rt_analysis"]["peers"] if x["priority"]==40):
    raise ValueError("incorrect prior guard limit")
edge=req["grid_limit_ns"]
interior=max(x for x in req["next_calibration_ns"] if 0<x<edge)
plan=obj(base/"plans"/(name+".json"))
pool=prior["pool_limit_bytes"]
arms={"baseline":0,"interior":interior,"edge":edge}
if mode=="calibrate":
    if edge!=56000:
        raise ValueError("this paired calibration expects a 56 us feasible limit")
    arms={"baseline":0,"guard48":48000,"guard52":52000,"edge":edge}
for arm,lead in arms.items():
    c=emit_versioned(plan,dest/"build"/name/arm,"irq-budget",Budget(20000),pool,base/"plans",
                     optimize=True,guard_budget_ns=lead,max_cycles=300000)
    if c.get("entry_guard",{}).get("lead_ns",0)!=lead:
        raise ValueError("unexpected fixed lead")
with (dest/"matrix.tsv").open("w") as out:
    out.write("case\tround\tarm\n")
    for rnd,order in ((1,arms),(2,reversed(arms))):
        for arm in order:
            out.write(f"{name}\t{rnd}\t{arm}\n")
print(arms,flush=True)
PY
  for bin in "$KF_SWEEP_DIR/build/$name/"*;do
    make -s -C "$bin"
    (cd "$bin";sha256sum *.json *.h *.c *.ko *.inc runner Makefile >experiment-build.sha256)
  done
  gcc -O2 -Wall -Wextra -Werror -DKF_RESPONSE_PROBE scripts/versioned_victim.c -o "$KF_SWEEP_DIR/monitor"
  cp "$KF_SWEEP_DIR/monitor" "$KF_SWEEP_DIR/victim"
  KF_PARENT_LOCK=8 bash scripts/entry_study/run.sh "$(realpath ..)" formal
  python3 -c 'from scripts.let_feedback import replay_joint; from pathlib import Path; import sys; replay_joint(*map(Path,sys.argv[1:]))' "$KF_SWEEP_DIR" "$dest/profile"
  if [[ $mode == calibrate ]];then echo CALIBRATION_OK; exit;fi
  python3 scripts/entry_study/phase_joint.py "$base" "$dest" --guard-limit-ns "$(cat "$previous/guard-limit-ns")" --refresh "$pair" "$dest/profile/$name.guard.json"
  cat "$dest/choices.csv"
  echo REFRESH_OK
  exit
fi
if [[ $mode == check ]];then
  mkdir "$dest"
  git rev-parse HEAD >"$dest/revision"
  clang++ -fPIC -shared backend/pass/KFusionLETJointPass.cpp $(llvm-config --cxxflags --ldflags --libs core passes) -std=c++17 -O2 -o "$KF_LET_PLUGIN"
  python3 -B -m unittest -v backend.synthesis.test_phase_joint backend.synthesis.test_let_phase backend.synthesis.test_let_rt backend.synthesis.test_let_oracle backend.synthesis.test_let_joint backend.synthesis.test_let_coloring backend.synthesis.test_versioned_let backend.synthesis.test_version_equivalence scripts.test.test_versioned_peaks scripts.test.test_let_feedback backend.synthesis.test_block_irq backend.synthesis.test_let_emitter backend.synthesis.test_let_ready_gate
  python3 scripts/entry_study/phase_check.py "$base" "$dest/legacy"
  args=()
  if [[ -n ${KF_GUARD_LIMIT_NS:-} ]];then args=(--guard-limit-ns "$KF_GUARD_LIMIT_NS");fi
  if [[ -n ${KF_ROBUST_SLACK_NS:-} ]];then args+=(--multi-slack-ns "$KF_ROBUST_SLACK_NS" "${KF_PHASE_SLACK_NS:-0}");fi
  if [[ -n ${KF_LOCAL_SLACK_NS:-} ]];then : "${KF_ROBUST_SLACK_NS:?}";args+=("$KF_LOCAL_SLACK_NS");fi
  if [[ -n ${KF_REFINE_FROM:-} ]];then args+=(--refine-from "$KF_REFINE_FROM");fi
  if [[ -n ${KF_SHORTER_FROM:-} ]];then args+=(--shorter-from "$KF_SHORTER_FROM");fi
  if [[ -n ${KF_PROFILES:-} ]];then args+=(--profiles "$KF_PROFILES");fi
  python3 scripts/entry_study/phase_joint.py "$base" "$dest" "${args[@]}"
  sha256sum "$KF_LET_PLUGIN" >"$dest/compiler.sha256"
  echo CHECK_OK
  exit
fi
test "$mode" = live
test "$(git rev-parse HEAD)" = "$(cat "$dest/revision")"
sha256sum -c "$dest/compiler.sha256"
export KF_SECONDS=${KF_SECONDS:-12} KF_MONITOR=1 KF_BOTH_RESPONSES=1
first=scalar; second=joint
if [[ -s "$dest/guard-limit-ns" ]];then first=joint; second=bounded;fi
if [[ -s "$dest/refresh.json" ]];then first=bounded; second=refreshed;fi
if [[ -s "$dest/multi.json" ]];then first=bounded; second=multi;fi
rounds=${KF_ROUNDS:-2}
[[ "$rounds" = 2 || "$rounds" = 3 ]] || exit 2
if [[ ! -f "$dest/rounds" ]];then echo "$rounds" >"$dest/rounds";fi
test "$(cat "$dest/rounds")" = "$rounds"
for pair in "${@:4}";do
  if [[ "$second" == refreshed ]] && [[ ! -d "$dest/$pair/build" ]];then exit 2;fi
  case "$pair" in
    cpu-waters_chain|ipc-waters_chain|cpu-shared4|ipc-shared4|ipc-single) ;;
    *) exit 2;;
  esac
  study="$dest/$pair"
  name=${pair#*-}
  export KF_SWEEP_DIR="$study" PRESSURE=${pair%%-*}
  if [[ ! -e "$study/matrix.tsv" ]];then
    for arm in "$first" "$second";do
      bin="$study/build/$name/$arm"
      make -s -C "$bin"
      (cd "$bin";sha256sum *.json *.h *.c *.ko *.inc runner Makefile >experiment-build.sha256)
    done
    gcc -O2 -Wall -Wextra -Werror -DKF_RESPONSE_PROBE scripts/versioned_victim.c -o "$study/monitor"
    cp "$study/monitor" "$study/victim"
    a=$first; b=$second
    if [[ "$rounds" = 3 && "$PRESSURE" = ipc ]];then a=$second; b=$first;fi
    printf 'case\tround\tarm\n' >"$study/matrix.tsv"
    for ((r=1;r<=rounds;r++));do
      printf '%s\t%s\t%s\n' "$name" "$r" "$a" "$name" "$r" "$b" >>"$study/matrix.tsv"
      tmp=$a; a=$b; b=$tmp
    done
    echo "$KF_SECONDS" >"$study/seconds"
  fi
  test "$KF_SECONDS" = "$(cat "$study/seconds")"
  # run.sh owns the same flock; pass our already locked descriptor through.
  KF_PARENT_LOCK=8 bash scripts/entry_study/run.sh "$(realpath ..)" formal
  python3 scripts/entry_study/phase_joint.py "$base" "$study" --seconds "$KF_SECONDS"
  cat "$study/joint.csv"
done
python3 scripts/entry_study/phase_joint.py "$base" "$dest" --summary
echo LIVE_OK
