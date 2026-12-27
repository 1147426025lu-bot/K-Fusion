#!/usr/bin/env bash
# Fixed sample size, independent of the observed outcomes. Do not stop early.
set -euo pipefail
base=$PWD
export PYTHONDONTWRITEBYTECODE=1
export KF_LET_PLUGIN="$base/standard-cmake/KFusionLETJointPass.so"
src=$base/standard-src
d=$base/balanced
mkdir "$d"
exec > "$d/session.log" 2>&1
trap 'echo $? > "$d/status"' EXIT
test ! -d /sys/module/kf_rosace
test -z "$(git -C "$src" status --porcelain)"
name=shared4
cd "$src/kfusion"
train="$d/train-ipc-$name"
testset="$d/test-ipc-$name"
mkdir -p "$train/build" "$testset/build/$name"
cp -r "$base/matrix/binaries/$name" "$train/build/"
cp "$base/victim" "$train/"
printf 'case\tround\tarm\n' > "$train/matrix.tsv"
arms=(baseline guard32 guard56 guard80)
for r in 0 1 2 3; do
 for j in 0 1 3 2; do
  printf '%s\t%s\t%s\n' "$name" "$((r+1))" "${arms[(r+j)%4]}" >> "$train/matrix.tsv"
 done
done
for root in "$train" "$testset"; do
 seconds=24
 if [[ "$root" == "$testset" ]];then
  seconds=600
  cp "$base/victim" "$root/"
  cp -r "$train/build/$name/baseline" "$train/build/$name/guard80" "$root/build/$name/"
  cp "$train/replay/$name.guard.json" "$root/"
  out="$root/build/$name/auto"
  python3 scripts/kfusion.py compile-let "$base/matrix/plans/$name.json" --optimize --guard-budget-ns 80000 --max-cycles 300000 --feedback "$root/$name.guard.json" --out "$out"
  (cd "$out";sha256sum *.json *.h *.c *.ko *.inc runner Makefile >experiment-build.sha256)
  grep -A38 '"guard_choice"' "$out/versioned_contract.json"
  printf 'case\tround\tarm\n' >"$root/matrix.tsv"
  for arm in baseline guard80 auto;do printf '%s\t1\t%s\n' "$name" "$arm" >>"$root/matrix.tsv";done
 fi
 PRESSURE=ipc KF_SWEEP_DIR="$root" KF_SECONDS=$seconds bash "$base/run.sh" "$src" formal </dev/null
 python3 scripts/kfusion.py replay-joint --data "$root" --out "$root/replay"
 cat "$root/replay/across_rounds.csv"
 (cd "$root";sha256sum -c --status replay/raw.sha256)
 sha256sum "$root"/replay/*.csv >"$root/verified"
done
echo "DONE $name $(date -Is)"
