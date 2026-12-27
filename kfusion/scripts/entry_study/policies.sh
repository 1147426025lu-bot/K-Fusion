#!/usr/bin/env bash
# Run only after the main matrix and the unmodified compiler regression.
set -euo pipefail
base=$PWD
exec >>policies.log 2>&1
trap 'echo $? > "$base/policies.exit"' EXIT
test ! -d /sys/module/kf_rosace
test -s coverage.exit
test "$(cat coverage.exit)" = 0
export PYTHONDONTWRITEBYTECODE=1
src=$base/standard-src
cd "$src/kfusion"
test -z "$(git status --porcelain)"
export KF_LET_PLUGIN="$base/standard-cmake/KFusionLETJointPass.so"
python3 -B backend/synthesis/check_versioned_codegen.py gcc
for old in "$base"/matrix/train-*;do
 pair=${old##*/train-}
 name=${pair#*-}
 replay="$base/standard/training/$pair"
 out="$base/standard/candidates/$pair"
 if [[ ! -s "$replay/raw.sha256" ]];then
  python3 scripts/kfusion.py replay-joint --data "$old" --out "$replay"
 fi
 if [[ ! -s "$out/experiment-build.sha256" ]];then
  python3 scripts/kfusion.py compile-let "$base/matrix/plans/$name.json" --optimize --guard-budget-ns 80000 --max-cycles 300000 --feedback "$replay/$name.guard.json" --out "$out"
  (cd "$out"; sha256sum *.json *.h *.c *.ko *.inc runner Makefile >experiment-build.sha256)
 fi
 echo "POLICY $pair"
 grep -A37 '"guard_choice"' "$out/versioned_contract.json"
 for arm in baseline guard80 auto;do
  ref="$base/matrix/test-$pair/build/$name/$arm"
  if cmp -s "$out/runner" "$ref/runner" && cmp -s "$out/kf_rosace.ko" "$ref/kf_rosace.ko";then echo "IDENTICAL $pair matrix-$arm";fi
 done
 ref="$base/coverage/candidates/$pair"
 if cmp -s "$out/runner" "$ref/runner" && cmp -s "$out/kf_rosace.ko" "$ref/kf_rosace.ko";then echo "IDENTICAL $pair coverage-auto";fi
done
echo "POLICIES_VERIFIED $(date -Is)"
