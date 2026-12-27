#!/usr/bin/env bash
# Clean build and regression checks. Do not start while a board trial is running.
set -euo pipefail
base=$PWD
exec >>standard.log 2>&1
trap 'echo $? > "$base/standard.exit"' EXIT
test ! -d /sys/module/kf_rosace
export PYTHONDONTWRITEBYTECODE=1
if [[ ! -d standard-src ]];then
 git clone --shared --no-checkout -q guard-phase standard-src
 git -C standard-src fetch -q "$base/wilson.bundle" HEAD
 git -C standard-src checkout --detach -q FETCH_HEAD
fi
cd standard-src/kfusion
git rev-parse HEAD
test "$(git rev-parse --short=7 HEAD)" = 0d9cf6c
test -z "$(git status --porcelain)"
cmake -S . -B "$base/standard-cmake" -DKF_LET_PASS_ONLY=ON -DCMAKE_CXX_COMPILER=clang++ -DLLVM_DIR="$(llvm-config --cmakedir)" -DCMAKE_BUILD_TYPE=Release
cmake --build "$base/standard-cmake" -j1
export KF_LET_PLUGIN="$base/standard-cmake/KFusionLETJointPass.so"
sha256sum "$KF_LET_PLUGIN"
python3 -B -m unittest backend.synthesis.test_let_oracle backend.synthesis.test_let_joint backend.synthesis.test_let_coloring backend.synthesis.test_versioned_let backend.synthesis.test_version_equivalence scripts.test.test_versioned_peaks scripts.test.test_let_feedback backend.synthesis.test_block_irq backend.synthesis.test_let_emitter backend.synthesis.test_let_ready_gate
python3 scripts/kfusion.py compile-let examples/rosace_let/plan.json --optimize --max-cycles 300000 --out "$base/flight-emit-$BASHPID" --guard-budget-ns 80000 --emit-only
test -z "$(git status --porcelain)"
echo "VERIFIED $(date -Is)"
