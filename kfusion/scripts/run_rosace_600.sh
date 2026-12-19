#!/bin/bash
set -euo pipefail
if (( $# != 2 )); then echo "usage: bash $0 BUILD_DIR RUN_DIR" >&2; exit 2; fi
build=$(realpath "$1")
mkdir -- "$2"
cd "$2"
commit=$(cat "$build/commit.txt")
test "${#commit}" = 40
(
    cd "$build"
    sha256sum -c build.sha256
)
cp "$build"/rosace/{runner,kf_rosace.ko,plan.json} .
cp "$build"/{build.sha256,commit.txt} .
sed -n 's|  rosace/|  |p' build.sha256 | sha256sum -c -
printf 'GIT_COMMIT %s\n' "$commit"
export LC_ALL=C
home_run="$PWD"
gov=/sys/devices/system/cpu/cpu3/cpufreq/scaling_governor
old=$(cat "$gov")
own=0
pressure_pid=
stop_pressure() {
    : > "$home_run/stop-pressure"
    if [[ -n $pressure_pid ]]; then wait "$pressure_pid" || true; fi
    pressure_pid=
}
cleanup(){
    status=$?
    set +e
    stop_pressure
    if ((own)); then sudo -n rmmod kf_rosace || status=1; fi
    echo "$old" | sudo -n tee "$gov" || status=1
    echo "SESSION_END $status $(date -Is)"
    exit "$status"
}
test ! -d /sys/module/kf_rosace
test "$(cat /sys/devices/system/cpu/isolated)" = 3
trap cleanup EXIT
trap 'exit 130' INT TERM
echo performance | sudo -n tee "$gov"
date -Is
uname -a
cat "$gov"
cat /proc/cmdline
cat /proc/sys/kernel/sched_rt_runtime_us
sha256sum ./runner ./kf_rosace.ko
printf '%s\n' "Order: B E A D C. 120000 periods per mode."
sudo -n insmod ./kf_rosace.ko
own=1
status_all=0
for mode in 1 4 0 3 2; do
    sleep 2
    group="group-$mode"
    mkdir "$group"
    rm -f stop-pressure
    sudo -n vcgencmd get_throttled >"$group/pre.txt" || true
    cat /sys/class/thermal/thermal_zone0/temp >>"$group/pre.txt"
    cat /sys/devices/system/cpu/cpu3/cpufreq/scaling_cur_freq >>"$group/pre.txt"
    (
      while [[ ! -e "$home_run/stop-pressure" ]]; do
        printf 'P_START %s\n' "$(date +%s.%N)"
        rc=0
        taskset -c 3 timeout 8s hackbench -T -g 1 -f 10 -l 200 || rc=$?
        printf 'P_END %s %s\n' "$(date +%s.%N)" "$rc"
        if ((rc));then exit "$rc";fi
      done
    ) >"$group/pressure.log" 2>&1 &
    pressure_pid=$!
    sleep 2
    kill -0 "$pressure_pid"
    printf 'BEGIN %s %s\n' "$mode" "$(date +%s.%N)"
    rc=0
    sudo -n timeout 615 ./runner "$mode" 120000 0 "$group/trace.bin" >"$group/runner.log" 2>&1 || rc=$?
    printf 'END %s %s %s\n' "$mode" "$rc" "$(date +%s.%N)"
    if ((rc)) || [[ ! -s "$group/trace.bin.tasks.csv" ]];then status_all=1;fi
    alive=0
    kill -0 "$pressure_pid" || alive=$?
    printf 'PRESSURE_ALIVE %s %s\n' "$mode" "$alive"
    if ((alive));then status_all=1;fi
    stop_pressure
    cat "$group/runner.log"
    sudo -n vcgencmd get_throttled >"$group/post.txt" || true
    cat /sys/class/thermal/thermal_zone0/temp >>"$group/post.txt"
    cat /sys/devices/system/cpu/cpu3/cpufreq/scaling_cur_freq >>"$group/post.txt"
done
exit "$status_all"

