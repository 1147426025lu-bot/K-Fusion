#!/usr/bin/env bash
set -euo pipefail
export LC_ALL=C PYTHONDONTWRITEBYTECODE=1
root=$(cd "$(dirname "$0")"; pwd)
checkout=$1
stage=$2
filter=${3:-}
sweep=${KF_SWEEP_DIR:-"$root/versioned-sweep"}
case "$stage" in
  pilot) seconds=4;;
  formal) seconds=${KF_SECONDS:?};;
  *) exit 2;;
esac
test -z "$filter" || [[ "$filter" == payload || "$filter" == scale ]]
test "$(cat /sys/devices/system/cpu/isolated)" = 3
test ! -d /sys/module/kf_mt_irq && test ! -d /sys/module/kf_rosace
sudo -n true
if [[ "${KF_PARENT_LOCK:-}" == 8 ]]; then
 test /proc/self/fd/8 -ef "$HOME/kfusion_results/.supplement-cpu3.lock"
 exec 9>&8
else
 exec 9>"$HOME/kfusion_results/.supplement-cpu3.lock"
fi
flock -n 9
out="$sweep/$stage"
mkdir -p "$out"
gov="/sys/devices/system/cpu/cpu3/cpufreq/scaling_governor"
orig=$(cat "$gov")
owner=0
pressure_pid=
probe_pid=
monitor_pid=
group=
stop_pressure() {
 if [[ -n "$pressure_pid" ]]; then
  touch "$group/stop-pressure"
  local p=$pressure_pid
  pressure_pid=
  wait "$p"
 fi
}
cleanup() {
 local status=$?
 trap - EXIT
 set +e
 if [[ -n "$probe_pid" ]]; then sudo -n kill -TERM "$probe_pid" 2>/dev/null; wait "$probe_pid" 2>/dev/null; fi
 if [[ -n "$monitor_pid" ]]; then sudo -n kill -TERM "$monitor_pid" 2>/dev/null; wait "$monitor_pid" 2>/dev/null; fi
 stop_pressure || status=1
 if ((owner)); then sudo -n rmmod kf_rosace || status=1; fi
 echo "$orig" | sudo -n tee "$gov" >/dev/null || status=1
 echo "$status" >"$out/exit-${filter:-all}.txt"
 echo "SESSION_END $stage ${filter:-all} $status $(date -Is)"
 exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT TERM
echo performance | sudo -n tee "$gov" >/dev/null

samples=$(((seconds + 3)*1000000/997 + 1))
failures=0
while IFS=$'\t' read -r name round arm; do
 [[ "$name" == case ]] && continue
 [[ "$name" == "$filter"* ]] || continue
 if [[ "$stage" == pilot ]]; then
  [[ "$round" == 1 && "$name" =~ $KF_SWEEP_PILOT ]] || continue
 fi
 group="$out/r$round/$name/$arm"
 if [[ -e "$group/checked" && -s "$group/runner.exit" && "$(cat "$group/runner.exit")" == 0 ]]; then
  continue
 fi
 if [[ -e "$group/start.txt" ]]; then
  archived="$group.interrupted-$(date +%s%N)"
  mv "$group" "$archived"
  for raw in trace.bin victim.bin; do
   if [[ -s "$archived/$raw" && ! -e "$archived/$raw.gz" ]]; then
    gzip -1 -- "$archived/$raw"
   fi
  done
  (cd "$archived"; if compgen -G '*.gz' >/dev/null; then sha256sum *.gz >recovery-sha256.txt; fi)
 fi
 mkdir -p "$group"
 bin="$sweep/build/$name/$arm"
 read -r record_bytes work_size batch_ns < <(python3 - "$bin/measurement.json" "$bin/plan.json" <<'PY'
import json,struct,sys
x=json.load(open(sys.argv[1])); p=json.load(open(sys.argv[2]))
print(struct.calcsize(x["trace"]["format"]),len(p["tasks"]),x["target"]["batch_ns"])
PY
 )
 cycles=$((seconds*1000000000/batch_ns))
 available=$(df --output=avail -B1 "$out" | tail -1)
 minimum=$(( (cycles+1)*record_bytes*2+150000000 ))
 if ((available<minimum)); then
  echo "DISK_RESERVE $name $arm $available $minimum"
  exit 81
 fi
 (cd "$bin"; sha256sum -c experiment-build.sha256 >/dev/null)
 sudo -n insmod "$bin/kf_rosace.ko"
 owner=1
 sudo -n vcgencmd get_throttled >"$group/pre.txt"
 cat /sys/class/thermal/thermal_zone0/temp >>"$group/pre.txt"
 (
  while [[ ! -e "$group/stop-pressure" ]]; do
   printf 'P_START %s\n' "$(date +%s.%N)"
   rc=0
   case "${PRESSURE:?}" in
    ipc) taskset -c 3 timeout 8 hackbench -T -g 1 -f 10 -l 200 || rc=$? ;;
    cpu) taskset -c 3 timeout 8 stress-ng --cpu 1 --cpu-method int64 --cpu-ops 500 --quiet || rc=$? ;;
    *) exit 2 ;;
   esac
   printf 'P_END %s %s\n' "$(date +%s.%N)" "$rc"
   ((rc == 0)) || exit "$rc"
  done
 ) >"$group/pressure.log" 2>&1 &
 pressure_pid=$!
 if [[ "${KF_MONITOR:-0}" == 1 ]]; then
  sudo -n timeout "$((seconds+15))" "$sweep/monitor" 3 40 1501 "$(((seconds+3)*1000000/1501+1))" "$group/monitor.bin" "$group/monitor.ready" >"$group/monitor.log" 2>&1 &
  monitor_pid=$!
 fi
 sudo -n timeout "$((seconds + 15))" "$sweep/victim" 3 95 997 "$samples" "$group/victim.bin" "$group/ready" >"$group/victim.log" 2>&1 &
 probe_pid=$!
 for attempt in {1..30}; do [[ -e "$group/ready" ]] && break; sleep .1; done
 test -f "$group/ready"
 sleep .6
 kill -0 "$probe_pid"
 if [[ -n "$monitor_pid" ]];then test -f "$group/monitor.ready"; kill -0 "$monitor_pid";fi
 kill -0 "$pressure_pid"
 mode=3
 [[ "$arm" != thread-copy ]] || mode=1
 echo "BEGIN $stage $name $round $arm $(date -Is)"
 date +%s.%N >"$group/start.txt"
 rc=0
 # The absolute batch count fixes the measurement length. The outer timeout
 # also has to let the runner finish writing a large trace to the SD card.
 sudo -n timeout "$((seconds + 120))" "$bin/runner" "$mode" "$cycles" 0 "$group/trace.bin" >"$group/runner.log" 2>&1 || rc=$?
 date +%s.%N >"$group/end.txt"
 echo "$rc" >"$group/runner.exit"
 wait "$probe_pid"
 probe_pid=
 if [[ -n "$monitor_pid" ]];then wait "$monitor_pid";monitor_pid=;fi
 stop_pressure
 sudo -n vcgencmd get_throttled >"$group/post.txt"
 cat /sys/class/thermal/thermal_zone0/temp >>"$group/post.txt"
 sudo -n rmmod kf_rosace
 owner=0
 if [[ -s "$group/trace.bin" ]]; then
  if [[ "${KF_BOTH_RESPONSES:-0}" == 1 ]]; then
   # Both observers use KF_RESPONSE_PROBE. Keep the complete record and
   # project the two legacy columns only after all processes have stopped.
   mv "$group/victim.bin" "$group/high.bin"
   python3 - "$group" <<'PY'
import struct,sys
from pathlib import Path
path=Path(sys.argv[1])
with (path/"victim.bin").open("xb") as out:
    for due,wake,done,_ in struct.iter_unpack("<4Q",(path/"high.bin").read_bytes()):
        if not due<=wake<=done:
            raise ValueError("invalid FIFO 95 trace")
        out.write(struct.pack("<2Q",due,wake))
PY
   gzip -1 "$group/high.bin"
  fi
  python3 -B "$root/replay_versioned.py" "$checkout" "$group" "$bin" "$seconds" | tee "$group/replay.log"
  gzip -1 "$group/trace.bin" "$group/victim.bin"
  if [[ -f "$group/monitor.bin" ]];then gzip -1 "$group/monitor.bin";fi
  (cd "$group"; sha256sum *.gz *.csv > sha256.txt)
 fi
 test "$rc" = 0
 test -s "$group/per_trial.csv"
 grep -qx 'throttled=0x0' "$group/post.txt"
 touch "$group/checked"
 echo "END $stage $name $round $arm $rc $(date -Is)"
 if ((rc != 0)); then failures=$((failures+1)); fi
done <"$sweep/matrix.tsv"
echo "incomplete_cases=$failures"
