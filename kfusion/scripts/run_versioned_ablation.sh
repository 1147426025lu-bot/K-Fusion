#!/usr/bin/env bash
# Run compiler ablations on the reserved Pi real-time CPU.
set -euo pipefail
export LC_ALL=C PYTHONDONTWRITEBYTECODE=1
repo=$(cd "$(dirname "$0")/.." && pwd)
phase=${1:?expected build, pilot or formal}
root=$(realpath "${2:?expected evidence directory}")
profile=${3:-probe}
build="$root/build"
cpu=3
period_us=997
arms=(thread-copy irq-copy irq-ref-fixed irq-ref-live irq-budget)
case "$profile" in
    probe) workloads=(single waters_chain);;
    rosace) workloads=(rosace);;
    *) exit 2;;
esac

if [[ "$phase" = build ]]; then
    mkdir "$build"
    for workload in "${workloads[@]}"; do
        mkdir "$build/$workload"
        plan="$repo/examples/versioned_let/$workload.json"
        if [[ "$workload" = rosace ]]; then plan="$repo/examples/rosace_let/plan.json"; fi
        for arm in "${arms[@]}"; do
            python3 "$repo/scripts/kfusion.py" compile-let "$plan" \
                --out "$build/$workload/$arm" --arm "$arm" --budget-ns 20000
        done
    done
    gcc -std=gnu11 -O2 -Wall -Wextra -Werror "$repo/scripts/versioned_victim.c" -o "$build/victim"
    if [[ "$profile" = probe ]]; then
        gcc -std=gnu11 -O2 -Wall -Wextra -Werror -I "$build/single/irq-budget" \
            "$repo/backend/synthesis/versioned_deadline_test.c" -o "$build/deadline_test"
        "$build/deadline_test" > "$build/deadline_test.txt"
    fi
    (cd "$build"; find . -type f \( -name '*.ko' -o -name 'runner' -o -name 'victim' \
        -o -name '*.json' -o -name '*.h' -o -name '*.inc' -o -name '*.c' -o -name 'Makefile' \) \
        -print0 | sort -z | xargs -0 sha256sum) > "$root/build.sha256"
    exit 0
fi

case "$phase" in
    pilot) seconds=2; orders=('0 1 2 3 4');;
    formal) seconds=20; orders=('0 1 2 3 4' '4 3 2 1 0' '2 4 0 3 1');;
    validation) seconds=10; orders=('0 1 2 3 4' '4 3 2 1 0' '2 4 0 3 1');;
    *) exit 2;;
esac
sudo -n true
test "$(cat /sys/devices/system/cpu/isolated)" = "$cpu"
test ! -d /sys/module/kf_rosace
(cd "$build"; sha256sum -c "$root/build.sha256" >/dev/null)
out="$root/$phase"
mkdir "$out"
gov="/sys/devices/system/cpu/cpu$cpu/cpufreq/scaling_governor"
old=$(cat "$gov")
owner=0
pressure_pid=
probe_pid=
group=

stop_pressure() {
    if [[ -n "$pressure_pid" ]]; then
        touch "$group/stop-pressure"
        local running="$pressure_pid"
        pressure_pid=
        wait "$running"
    fi
}

unload() {
    if (( owner )); then
        sudo -n rmmod kf_rosace
        owner=0
    fi
}

cleanup() {
    local rc=$?
    trap - EXIT
    set +e
    if [[ -n "$probe_pid" ]]; then
        sudo -n kill -TERM "$probe_pid" 2>/dev/null
        wait "$probe_pid" 2>/dev/null
    fi
    stop_pressure || rc=1
    unload || rc=1
    echo "$old" | sudo -n tee "$gov" >/dev/null || rc=1
    printf '%s\n' "$rc" > "$out/exit.txt"
    printf 'SESSION_END %s %s\n' "$rc" "$(date -Is)"
    exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT TERM
echo performance | sudo -n tee "$gov" >/dev/null
{
    printf 'seconds=%s\ncpu=%s\nprobe_priority=95\nprobe_period_us=%s\n' "$seconds" "$cpu" "$period_us"
    printf 'order=%s\n' "${orders[@]}"
    printf 'workloads=%s\n' "${workloads[*]}"
    printf 'pressure=hackbench -T -g 1 -f 10 -l 200\n'
    uname -a
    cat /proc/cmdline /proc/sys/kernel/sched_rt_runtime_us
} > "$out/environment.txt"

temperature() {
    sudo -n vcgencmd get_throttled
    cat /sys/class/thermal/thermal_zone0/temp "${gov%/*}/scaling_cur_freq"
}

samples=$(((seconds + 3) * 1000000 / period_us + 1))
for index in "${!orders[@]}"; do
    round=$((index + 1))
    read -r -a order <<< "${orders[index]}"
    for workload in "${workloads[@]}"; do
        cycles=$((seconds * 500))
        if [[ "$workload" = rosace ]]; then cycles=$((seconds * 200)); fi
        for i in "${order[@]}"; do
            arm=${arms[i]}
            mode=3
            if (( i == 0 )); then mode=1; fi
            bin="$build/$workload/$arm"
            group="$out/r$round/$workload/$arm"
            mkdir -p "$group"
            sudo -n insmod "$bin/kf_rosace.ko"
            owner=1
            temperature > "$group/pre.txt"
            (
                while [[ ! -e "$group/stop-pressure" ]]; do
                    printf 'P_START %s\n' "$(date +%s.%N)"
                    rc=0
                    taskset -c "$cpu" timeout 8 hackbench -T -g 1 -f 10 -l 200 || rc=$?
                    printf 'P_END %s %s\n' "$(date +%s.%N)" "$rc"
                    ((rc == 0)) || exit "$rc"
                done
            ) > "$group/pressure.log" 2>&1 &
            pressure_pid=$!
            sudo -n timeout "$((seconds + 8))" "$build/victim" "$cpu" 95 "$period_us" \
                "$samples" "$group/victim.bin" "$group/ready" > "$group/victim.log" 2>&1 &
            probe_pid=$!
            for attempt in {1..30}; do
                [[ ! -e "$group/ready" ]] || break
                sleep 0.1
            done
            test -f "$group/ready"
            sleep 0.6
            kill -0 "$probe_pid"
            kill -0 "$pressure_pid"
            echo "BEGIN $round $workload $arm $(date -Is)"
            date +%s.%N > "$group/start.txt"
            rc=0
            sudo -n timeout "$((seconds + 7))" "$bin/runner" "$mode" "$cycles" 0 \
                "$group/trace.bin" > "$group/runner.log" 2>&1 || rc=$?
            date +%s.%N > "$group/end.txt"
            printf '%s\n' "$rc" > "$group/runner.exit"
            kill -0 "$pressure_pid"
            wait "$probe_pid"
            probe_pid=
            stop_pressure
            temperature > "$group/post.txt"
            unload
            echo "END $round $workload $arm $rc $(date -Is)"
        done
    done
done
