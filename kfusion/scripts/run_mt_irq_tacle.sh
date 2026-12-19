#!/bin/bash
set -euo pipefail
P=$(cd "$(dirname "$0")/.." && pwd)
B=$1
R=${2:?supply the result directory}
mkdir -p "$R"
test ! -e "$R/results" && test ! -e "$R/load"
D=/sys/kernel/debug/kf_mt_irq
G=/sys/devices/system/cpu/cpu3/cpufreq/scaling_governor
old=$(cat "$G")
cleanup() {
    local rc=$?
    trap - EXIT
    if [ "$(cat "$G")" != "$old" ]; then printf '%s\n' "$old" | sudo -n tee "$G" >/dev/null; fi
    printf 'restored_governor=%s\n' "$(cat "$G")"
    printf 'final_exit=%d\n' "$rc"
    exit "$rc"
}
trap cleanup EXIT
test ! -d /sys/module/kf_mt_irq
test "$(cat /sys/devices/system/cpu/isolated)" = 3
echo "original_governor=$old"
printf 'performance\n' | sudo -n tee "$G" >/dev/null
test "$(cat "$G")" = performance
uname -a
date --iso-8601=seconds
modinfo -F vermagic "$B/kf_mt_irq.ko"
(cd "$B" && sha256sum *.c compute.h layout.h schedule.h contract.json kf_mt_irq.ko)
smoke() (
    sudo -n insmod "$B/kf_mt_irq.ko" cpu=3 irq_io="$1" repeats=1
    trap 'sudo -n rmmod kf_mt_irq' EXIT
    sleep 0.7
    sudo -n cat "$D/report" >"$R/smoke-m$1.txt"
    cat "$R/smoke-m$1.txt"
    grep -q 'slots=1000/1000 samples=1352/1352' "$R/smoke-m$1.txt"
    test "$(grep -c 'selftest=0 ' "$R/smoke-m$1.txt")" -eq 5
)
smoke 1
smoke 0
test ! -d /sys/module/kf_mt_irq
echo start_idle
bash "$P/scripts/run_mt_irq.sh" "$B" "$R/results"
echo start_hackbench
bash "$P/scripts/load_mt_irq.sh" "$B" "$R/load"
test ! -d /sys/module/kf_mt_irq
echo module_unloaded
date --iso-8601=seconds
