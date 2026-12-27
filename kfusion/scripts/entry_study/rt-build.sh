#!/usr/bin/env bash
# Start from the Pi study directory. Keep both program and measurements isolated.
set -euo pipefail
root=$PWD
rev=$1
name=rt-$rev
d=$root/$name
mkdir "$d"
exec >"$d/build.log" 2>&1
trap 'echo $? > "$d/build.exit"' EXIT
export PYTHONDONTWRITEBYTECODE=1
while ! test -s balanced/status;do sleep 8;done
test "$(cat balanced/status)" = 0
test ! -d /sys/module/kf_rosace
date -Is
git clone -q --shared --no-checkout standard-src "$d/source"
git -C "$d/source" fetch -q "$root/robust.bundle" HEAD
git -C "$d/source" checkout -q --detach FETCH_HEAD
cd "$d/source/kfusion"
git rev-parse HEAD
test "$(git rev-parse --short=7 HEAD)" = "$rev"
test -z "$(git status --porcelain)"
cmake -S . -B "$d/build" -DKF_LET_PASS_ONLY=ON -DCMAKE_CXX_COMPILER=clang++ -DLLVM_DIR="$(llvm-config --cmakedir)" -DCMAKE_BUILD_TYPE=Release
cmake --build "$d/build" -j2
export KF_LET_PLUGIN="$d/build/KFusionLETJointPass.so"
sha256sum "$KF_LET_PLUGIN"
python3 -B -m unittest backend.synthesis.test_let_rt backend.synthesis.test_let_oracle backend.synthesis.test_let_joint backend.synthesis.test_let_coloring backend.synthesis.test_versioned_let backend.synthesis.test_version_equivalence scripts.test.test_versioned_peaks scripts.test.test_let_feedback backend.synthesis.test_block_irq backend.synthesis.test_let_emitter backend.synthesis.test_let_ready_gate
python3 -B scripts/entry_study/rt_cases.py "$d/rt_cases.json"
python3 -B backend/synthesis/check_versioned_codegen.py gcc
graph=examples/versioned_let/waters_chain.json
model=examples/versioned_let/models/waters_rt_model.json
fb="$root/standard/training/cpu-waters_chain/waters_chain.guard.json"
study="$d/study"
mkdir -p "$study/build/waters_chain"
cp "$fb" "$study/"
cp "$root/victim" "$study/"
for arm in baseline guard80 auto;do
 out="$study/build/waters_chain/$arm"
 flags=()
 if [[ $arm != baseline ]]; then flags+=(--guard-budget-ns 80000);fi
 if [[ $arm == auto ]];then flags+=(--feedback "$fb" --rt-model "$model");fi
 python3 scripts/kfusion.py compile-let "$graph" --out "$out" --optimize --max-cycles 300000 "${flags[@]}"
 (cd "$out";sha256sum *.json *.h *.c *.ko *.inc runner Makefile >experiment-build.sha256)
done
for x in kf_rosace.ko exchange.h jobs.c.inc;do
 cmp "$study/build/waters_chain/guard80/$x" "$study/build/waters_chain/baseline/$x"
done
python3 - "$study/build/waters_chain" <<'PY'
from scripts.let_feedback import _check_storage_only
import sys
from pathlib import Path
build=Path(sys.argv[1])
_check_storage_only(build/"baseline",build/"auto")
print("STORAGE_ONLY_VERIFIED")
PY
grep -A24 '"rt_analysis"' "$study/build/waters_chain/auto/versioned_contract.json"
# Isolate the effect of the observer deadline with the same cost assumptions.
for dl in 230000 320000;do
 python3 - "$model" "$dl" >"$d/model-$dl.json" <<'PY'
import json,sys
m=json.load(open(sys.argv[1]))
m['peers'][1]['deadline_ns']=int(sys.argv[2])
print(json.dumps(m))
PY
 python3 scripts/kfusion.py compile-let "$graph" --optimize --max-cycles 300000 --guard-budget-ns 80000 --feedback "$fb" --rt-model "$d/model-$dl.json" --out "$d/dl-$dl" --emit-only
done
test -z "$(git status --porcelain)"
echo "BUILD_VERIFIED $(date -Is)"
