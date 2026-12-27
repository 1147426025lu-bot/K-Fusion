#!/usr/bin/env bash
# Replicate an existing 600 s holdout using the original binaries, in reverse order.
set -euo pipefail
base=$PWD
old=$1
new=$2
[[ "$old" =~ ^matrix/test-(ipc|cpu)-(waters_chain|single|shared4)$ ]]
env=${BASH_REMATCH[1]}
name=${BASH_REMATCH[2]}
[[ "$new" =~ ^[a-z0-9_]+$ ]]
test -s "$old/verified"
mkdir -p "$new"
out=$base/$new/test-$env-$name
mkdir "$out"
exec >"$out/session.log" 2>&1
trap 'echo $? > "$out/status"' EXIT
cp -r "$old"/{build,victim,*.guard.json} "$out/"
{ head -1 "$old/matrix.tsv"; tail -n+2 "$old/matrix.tsv"|tac; } > "$out/matrix.tsv"
PRESSURE=$env KF_SWEEP_DIR="$out" KF_SECONDS=600 bash run.sh "$base/guard-phase" formal
PYTHONPATH="$base/guard-phase/kfusion/scripts" python3 -B -c 'from pathlib import Path;import let_feedback as lf,sys; root=Path(sys.argv[1]);lf.replay_joint(root,root/"replay")' "$out"
cat "$out/replay/across_rounds.csv"
(cd "$out";sha256sum -c --status replay/raw.sha256)
sha256sum "$out"/replay/*.csv >"$out/verified"
echo "DONE $name $(date -Is)"
