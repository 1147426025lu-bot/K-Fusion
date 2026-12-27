#!/usr/bin/env bash
set -euo pipefail
base=$PWD
exec > pilot.log 2>&1
trap 'echo $? > "$base/pilot.exit"' EXIT
export PYTHONDONTWRITEBYTECODE=1
src=$base/guard-phase
export KF_LET_PLUGIN="$base/phase-cmake/KFusionLETJointPass.so"
test "$(git -C "$src" rev-parse --short=7 HEAD)" = 432d01c
test -z "$(git -C "$src" status --porcelain)"
test ! -e matrix
mkdir -p matrix/plans
d=$base/matrix
cd "$src/kfusion"
cp examples/versioned_let/{waters_chain,single}.json "$d/plans/"
python3 - "$d" <<'PY'
import json,pathlib,sys
p=json.load(open('examples/versioned_let/shared_feedback.json'))
p['batch_us']*=4
for t in p['tasks']:
 for k in ('period_us','phase_us','let_us'):
  if k in t:t[k]*=4
(pathlib.Path(sys.argv[1])/'plans/shared4.json').write_text(json.dumps(p,indent=2)+'\n')
PY
{
 date -Is; uname -a; git rev-parse HEAD; opt --version
 stress-ng --version
 sha256sum "$base"/{victim,pilot.sh,run.sh,replay_versioned.py} "$KF_LET_PLUGIN" "$d"/plans/*
 time taskset -c 3 timeout 8 stress-ng --cpu 1 --cpu-method int64 --cpu-ops 500 --quiet
} > "$d/environment.txt" 2>&1
for name in waters_chain single shared4;do
 for lead in 0 32 56 80; do
  arm=guard$lead
  if ((lead==0));then arm=baseline;fi
  out=$d/binaries/$name/$arm
  echo build "$out" "$(date -Is)"
  python3 scripts/kfusion.py compile-let "$d/plans/$name.json" --optimize --guard-budget-ns "$((lead*1000))" --max-cycles 300000 --out "$out" >"$base/last-build.log" 2>&1 || { cat "$base/last-build.log"; exit 1; }
  (cd "$out"; sha256sum *.json *.h *.c *.ko *.inc runner Makefile >experiment-build.sha256)
  for file in exchange.h jobs.c.inc kf_rosace.ko;do cmp "$out/$file" "$d/binaries/$name/baseline/$file";done
 done
done
for env in ipc cpu;do
 for name in waters_chain single shared4; do
  root=$d/train-$env-$name
  mkdir -p "$root/build"
  cp -r "$d/binaries/$name" "$root/build/"
  cp "$base/victim" "$root/"
  order="baseline guard32 guard56 guard80"
  if [[ $env == cpu ]]; then order="guard80 guard56 guard32 baseline"; fi
  printf 'case\tround\tarm\n' >"$root/matrix.tsv"
  for arm in $order;do printf '%s\t1\t%s\n' "$name" "$arm" >> "$root/matrix.tsv"; done
  echo "CALIBRATION $env $name $(date -Is)"
  PRESSURE=$env KF_SWEEP_DIR="$root" KF_SECONDS=24 bash "$base/run.sh" "$src" formal
  python3 scripts/kfusion.py replay-joint --data "$root" --out "$root/replay"
  out=$d/auto/$env/$name
  python3 scripts/kfusion.py compile-let "$d/plans/$name.json" --optimize --guard-budget-ns 80000 --feedback "$root/replay/$name.guard.json" --max-cycles 300000 --out "$out" >"$base/auto-last.log" 2>&1 || { cat "$base/auto-last.log";exit 1; }
  (cd "$out";sha256sum *.json *.h *.c *.ko *.inc runner Makefile >experiment-build.sha256)
  grep -A9 '"guard_choice"' "$out/versioned_contract.json"
 done
done
echo "CALIBRATION_COMPLETE $(date -Is)"
