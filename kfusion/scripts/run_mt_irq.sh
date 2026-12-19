#!/bin/bash
# Run as the normal build user. The only sudo operations are module and debugfs access.
set -eu
B=$(realpath "$1")
R=$2
D=/sys/kernel/debug/kf_mt_irq
mkdir "$R"
uname -a > "$R/system.txt"
cat /sys/devices/system/cpu/isolated /sys/devices/system/cpu/cpu3/cpufreq/scaling_governor >> "$R/system.txt"
(cd "$B" && sha256sum kf_mt_irq.ko kf_mt_irq.c layout.h compute.h schedule.h contract.json Kbuild) > "$R/build.sha256"
cp "$B"/{layout.h,compute.h,schedule.h,contract.json} "$R/"
trial() (
    set -e
    name="$R/r$1-m$2"
    sudo -n insmod "$B/kf_mt_irq.ko" cpu=3 irq_io="$2" repeats=20
    trap 'sudo -n rmmod kf_mt_irq' EXIT
    sleep 10.12
    sudo -n cat "$D/report" > "$name.txt"
    head -n1 "$name.txt"
    sudo -n cat "$D/trace" > "$name.bin"
)
for r in 1 2 3 4 5 6; do
    trial "$r" "$((1-r%2))"
    trial "$r" "$((r%2))"
done

