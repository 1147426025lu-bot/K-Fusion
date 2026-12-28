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
if [[ $mode == check ]];then
  mkdir "$dest"
  git rev-parse HEAD >"$dest/revision"
  clang++ -fPIC -shared backend/pass/KFusionLETJointPass.cpp $(llvm-config --cxxflags --ldflags --libs core passes) -std=c++17 -O2 -o "$KF_LET_PLUGIN"
  python3 -B -m unittest -v backend.synthesis.test_phase_joint backend.synthesis.test_let_phase backend.synthesis.test_let_rt backend.synthesis.test_let_oracle backend.synthesis.test_let_joint backend.synthesis.test_let_coloring backend.synthesis.test_versioned_let backend.synthesis.test_version_equivalence scripts.test.test_versioned_peaks scripts.test.test_let_feedback backend.synthesis.test_block_irq backend.synthesis.test_let_emitter backend.synthesis.test_let_ready_gate
  python3 scripts/entry_study/phase_check.py "$base" "$dest/legacy"
  python3 scripts/entry_study/phase_joint.py "$base" "$dest"
  sha256sum "$KF_LET_PLUGIN" >"$dest/compiler.sha256"
  echo CHECK_OK
  exit
fi
test "$mode" = live
test "$(git rev-parse HEAD)" = "$(cat "$dest/revision")"
sha256sum -c "$dest/compiler.sha256"
export KF_SECONDS=${KF_SECONDS:-12} KF_MONITOR=1 KF_BOTH_RESPONSES=1
for pair in "${@:4}";do
  case "$pair" in
    cpu-waters_chain|ipc-waters_chain|cpu-shared4|ipc-shared4|ipc-single) ;;
    *) exit 2;;
  esac
  study="$dest/$pair"
  name=${pair#*-}
  export KF_SWEEP_DIR="$study" PRESSURE=${pair%%-*}
  if [[ ! -e "$study/matrix.tsv" ]];then
    for arm in scalar joint;do
      bin="$study/build/$name/$arm"
      make -s -C "$bin"
      (cd "$bin";sha256sum *.json *.h *.c *.ko *.inc runner Makefile >experiment-build.sha256)
    done
    gcc -O2 -Wall -Wextra -Werror -DKF_RESPONSE_PROBE scripts/versioned_victim.c -o "$study/monitor"
    cp "$study/monitor" "$study/victim"
    printf 'case\tround\tarm\n%s\t1\tscalar\n%s\t1\tjoint\n%s\t2\tjoint\n%s\t2\tscalar\n' "$name" "$name" "$name" "$name" >"$study/matrix.tsv"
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
