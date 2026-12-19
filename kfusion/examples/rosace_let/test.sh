#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
out=$1
ticks=$2
mkdir "$out"
gov=/sys/devices/system/cpu/cpu3/cpufreq/scaling_governor
old=$(cat "$gov")
own=0
cleanup(){
    touch "$out/stop"
    if ((own));then sudo -n rmmod kf_rosace;fi
    echo "$old" | sudo -n tee "$gov"
}
test ! -d /sys/module/kf_rosace
test "$(cat /sys/devices/system/cpu/isolated)" = 3
trap cleanup EXIT
echo performance | sudo -n tee "$gov"
date -Is
uname -a
sha256sum runner kf_rosace.ko
for m in 0 4;do ./runner "$m" 120000 1 "$out/model-$m.bin";done
sudo -n insmod ./kf_rosace.ko
own=1
sleep .3
once(){
    echo "$1 $2 $(date +%s.%N)"
    sudo -n timeout "$((ticks/200+6))" ./runner "$2" "$ticks" 0 "$out/$1-$2.bin"
}
for m in 0 1 2 3 4;do once quiet "$m";done
(
 for i in {1..2500};do
   test ! -f "$out/stop" || break
   date +%s.%N
   taskset -c 3 timeout 8s hackbench -T -g 1 -f 10 -l 200
 done
) >"$out/hack.log" 2>&1 &
hp=$!
sleep .25
for m in 4 3 2 1 0;do
    kill -0 "$hp"
    once stress "$m"
    kill -0 "$hp"
done
touch "$out/stop"
wait "$hp"
date -Is

