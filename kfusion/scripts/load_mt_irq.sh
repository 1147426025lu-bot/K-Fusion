#!/bin/bash
set -eu
B=$1
R=$2
test ! -e "$R"
test ! -e "$R.hackbench"
command -v hackbench
cat /sys/class/thermal/thermal_zone0/temp
# Bound each load run and the whole loop. Only normal scheduling.
(
    end=$((SECONDS + 180))
    while [ "$SECONDS" -lt "$end" ] && [ ! -f "$R.done" ]; do
        date +%s.%N
        taskset -c 3 timeout 12s hackbench -T -g 1 -f 10 -l 200
    done
) > "$R.hackbench" 2>&1 &
loadpid=$!
trap 'touch "$R.done"; wait "$loadpid"' EXIT
sleep 1
kill -0 "$loadpid"
bash "$(dirname "$0")/run_mt_irq.sh" "$B" "$R"
kill -0 "$loadpid"
cat /sys/class/thermal/thermal_zone0/temp
