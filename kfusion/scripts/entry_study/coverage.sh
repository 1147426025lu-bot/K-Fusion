#!/usr/bin/env bash
# Build the coverage-aware compiler after the existing queue releases the CPU.
set -euo pipefail
base=$PWD
rev=d77852fe28f8e9e865517845adf6bf64e497bd31
export PYTHONDONTWRITEBYTECODE=1
exec >>coverage.log 2>&1
trap 'echo $? > "$base/coverage.exit"' EXIT
while [[ ! -s reverse1/test-ipc-waters_chain/status ]];do
 if [[ -s long-matrix.exit ]] && [[ $(cat long-matrix.exit) != 0 ]]; then exit 3; fi
 sleep 10
done
test "$(cat reverse1/test-ipc-waters_chain/status)" = 0
test ! -d /sys/module/kf_rosace
if [[ ! -d coverage-src ]];then
 git clone --shared --no-checkout -q guard-phase coverage-src
 git -C coverage-src fetch -q "$base/coverage.bundle" HEAD
 git -C coverage-src checkout --detach -q FETCH_HEAD
fi
src=$base/coverage-src
cd "$src/kfusion"
test "$(git rev-parse HEAD)" = "$rev"
test -z "$(git status --porcelain)"
git rev-parse HEAD
cmake -S . -B "$base/coverage-cmake" -DKF_LET_PASS_ONLY=ON -DCMAKE_CXX_COMPILER=clang++ -DLLVM_DIR="$(llvm-config --cmakedir)" -DCMAKE_BUILD_TYPE=Release
cmake --build "$base/coverage-cmake" -j2
export KF_LET_PLUGIN="$base/coverage-cmake/KFusionLETJointPass.so"
sha256sum "$KF_LET_PLUGIN"
python3 -B -m unittest backend.synthesis.test_let_joint backend.synthesis.test_let_coloring backend.synthesis.test_versioned_let backend.synthesis.test_version_equivalence scripts.test.test_versioned_peaks scripts.test.test_let_feedback backend.synthesis.test_block_irq backend.synthesis.test_let_emitter backend.synthesis.test_let_ready_gate
python3 -B backend/synthesis/check_versioned_codegen.py gcc
test -z "$(git status --porcelain)"
for old in "$base"/matrix/train-*; do
 pair=${old##*/train-}
 name=${pair#*-}
 env=${pair%%-*}
 replay="$base/coverage/training/$pair"
 if [[ ! -s "$replay/raw.sha256" ]];then
  python3 scripts/kfusion.py replay-joint --data "$old" --out "$replay"
 fi
 out=$base/coverage/candidates/$pair
 if [[ ! -s "$out/experiment-build.sha256" ]];then
  python3 scripts/kfusion.py compile-let "$base/matrix/plans/$name.json" --optimize --guard-budget-ns 80000 --max-cycles 300000 --feedback "$replay/$name.guard.json" --out "$out"
  (cd "$out"; sha256sum *.json *.h *.c *.ko *.inc runner Makefile >experiment-build.sha256)
 fi
 echo "POLICY $pair"
 grep -A14 '"guard_choice"' "$out/versioned_contract.json"
done
for pair in cpu-single ipc-shared4;do
 name=${pair#*-}
 env=${pair%%-*}
 old=$base/matrix/test-$pair
 out=$base/coverage/candidates/$pair
 root=$base/coverage/test-$pair
 if [[ -s "$root/verified" ]];then continue;fi
 if cmp -s "$out/runner" "$old/build/$name/auto/runner" && cmp -s "$out/kf_rosace.ko" "$old/build/$name/auto/kf_rosace.ko";then
  echo "UNCHANGED $pair"; continue
 fi
 if [[ ! -f "$root/matrix.tsv" ]];then
  mkdir -p "$root/build/$name"
  cp -r "$old/build/$name/baseline" "$old/build/$name/guard80" "$root/build/$name/"
  cp -r "$out" "$root/build/$name/auto"
  cp "$base/coverage/training/$pair/$name.guard.json" "$root/"
  cp "$base/victim" "$root/"
  { head -1 "$old/matrix.tsv"; tail -n+2 "$old/matrix.tsv"|tac; } > "$root/matrix.tsv"
 fi
 echo "ITERATION $pair $(date -Is)"
 PRESSURE=$env KF_SWEEP_DIR="$root" KF_SECONDS=600 bash "$base/run.sh" "$src" formal </dev/null
 if [[ ! -f "$root/replay/raw.sha256" ]];then
  python3 scripts/kfusion.py replay-joint --data "$root" --out "$root/replay"
 fi
 cat "$root/replay/across_rounds.csv"
 (cd "$root";sha256sum -c --status replay/raw.sha256)
 sha256sum "$root"/replay/*.csv >"$root/verified"
 echo "VERIFIED $pair $(date -Is)"
done
echo "COMPLETE $(date -Is)"
