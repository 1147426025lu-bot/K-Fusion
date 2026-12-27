#!/usr/bin/env bash
set -euo pipefail
root=$PWD
d=$root/rt-$1
s=$d/study
test "$(cat "$d/build.exit")" = 0
test ! -d /sys/module/kf_rosace
test ! -e "$s/matrix.tsv"
test -f "$s/waters_chain.guard.json"
exec >"$d/live.log" 2>&1
trap 'echo $? > "$d/live.exit"' EXIT
mkdir "$d/instruments"
tar xzf rt-instruments.tar.gz -C "$d/instruments"
export PYTHONDONTWRITEBYTECODE=1 KF_LET_PLUGIN="$d/build/KFusionLETJointPass.so"
cd "$d/source/kfusion"
# Separate deployment assumptions from the tight, synthetic boundary cases.
# Reserve 120 us of release jitter for each Linux observer. The earlier
# 27-run series included wake delays over 100 us on this host.
python3 - > "$d/live-model.json" <<'PY'
import json
m=json.load(open("examples/versioned_let/models/waters_rt_model.json"))
for t in m["peers"]:
 t["release_jitter_ns"]=120000
m["peers"][1]["deadline_ns"]=390000
print(json.dumps(m,indent=2))
PY
python3 scripts/kfusion.py compile-let examples/versioned_let/waters_chain.json --optimize --max-cycles 300000 --guard-budget-ns 80000 --feedback "$s/waters_chain.guard.json" --rt-model "$d/live-model.json" --out "$d/live-auto"
for f in runner kf_rosace.ko exchange.h jobs.c.inc;do
 cmp "$d/live-auto/$f" "$s/build/waters_chain/auto/$f"
done
mkdir "$d/sensitivity"
mv "$s/build/waters_chain/auto" "$d/sensitivity/auto"
cp -r "$d/live-auto" "$s/build/waters_chain/auto"
(cd "$s/build/waters_chain/auto";sha256sum *.json *.h *.c *.ko *.inc runner Makefile >experiment-build.sha256)
cd "$d/instruments"
gcc -O2 -Wall -Wextra -Werror -DKF_RESPONSE_PROBE versioned_victim.c -o "$s/monitor"
sha256sum "$s/monitor" "$s/victim" *.py *.c *.sh
printf 'case\tround\tarm\n' >"$s/matrix.tsv"
for r in 1 2;do
 order="baseline guard80 auto"
 if [[ $r == 2 ]];then order="auto guard80 baseline";fi
 for a in $order;do printf 'waters_chain\t%s\t%s\n' "$r" "$a" >> "$s/matrix.tsv";done
done
export PRESSURE=cpu KF_SECONDS=60 KF_MONITOR=1 KF_SWEEP_DIR=$s PYTHONDONTWRITEBYTECODE=1
bash run.sh "$d/source" formal
cd "$d/source/kfusion"
python3 scripts/kfusion.py replay-joint --data "$s" --out "$s/replay"
(cd "$s";sha256sum -c --status replay/raw.sha256)
cat "$s/replay/across_rounds.csv"
test ! -d /sys/module/kf_rosace
echo "VERIFIED $(date -Is)"
