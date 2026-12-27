#!/usr/bin/env bash
# Run from the calibration directory. Only start after independent training.
set -euo pipefail
base=$PWD
d=$base/matrix
export PYTHONDONTWRITEBYTECODE=1
exec >>long-matrix.log 2>&1
trap 'echo $? > "$base/long-matrix.exit"' EXIT
exec 8>"$base/long-matrix.lock"
flock -n 8
while [[ ! -s pilot.exit ]];do sleep 10;done
test "$(cat pilot.exit)" = 0
test ! -d /sys/module/kf_rosace
test -z "$(git -C guard-phase status --porcelain)"
test "$(git -C guard-phase rev-parse --short=7 HEAD)" = 432d01c
date -Is
sha256sum long.sh run.sh replay_versioned.py let_feedback.py
# One occurrence of each of ABC, BCA, CAB, CBA, ACB and BAC.
while read -r env name a b c;do
 root=$d/test-$env-$name
 if test -s "$root/verified"; then continue;fi
 echo "CONDITION $env $name $(date -Is)"
 if [[ ! -f "$root/matrix.tsv" ]];then
  mkdir -p "$root/build/$name"
  cp "$base/victim" "$root/"
  cp -r "$d/binaries/$name/baseline" "$d/binaries/$name/guard80" "$root/build/$name/"
  cp -r "$d/auto/$env/$name" "$root/build/$name/auto"
  cp "$d/train-$env-$name/replay/$name.guard.json" "$root/"
  printf 'case\tround\tarm\n' >"$root/order.tmp"
  for arm in "$a" "$b" "$c";do
   printf '%s\t1\t%s\n' "$name" "$arm" >> "$root/order.tmp"
   sha256sum "$root/build/$name/$arm/runner" "$root/build/$name/$arm/kf_rosace.ko"
  done
  mv "$root/order.tmp" "$root/matrix.tsv"
 fi
 PRESSURE=$env KF_SWEEP_DIR="$root" KF_SECONDS=600 bash "$base/run.sh" "$base/guard-phase" formal </dev/null
 if [[ ! -e "$root/replay" ]];then
  PYTHONPATH="$base/guard-phase/kfusion/scripts" python3 -B -c 'from pathlib import Path;import let_feedback as lf,sys; root=Path(sys.argv[1]);lf.replay_joint(root,root/"replay")' "$root"
 fi
 cat "$root/replay/across_rounds.csv"
 (cd "$root";sha256sum -c --status replay/raw.sha256)
 sha256sum "$root"/replay/*.csv >"$root/verified"
 echo "VERIFIED $env $name $(date -Is)"
done <<'MATRIX'
ipc waters_chain baseline guard80 auto
cpu single guard80 auto baseline
ipc shared4 auto baseline guard80
cpu waters_chain auto guard80 baseline
ipc single baseline auto guard80
cpu shared4 guard80 baseline auto
MATRIX
echo "MATRIX_COMPLETE $(date -Is)"
