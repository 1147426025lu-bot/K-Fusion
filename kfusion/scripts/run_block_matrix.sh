#!/bin/bash
set -euo pipefail
cd "$1"
g=/sys/devices/system/cpu/cpu3/cpufreq/scaling_governor
old=$(cat "$g")
own=0
cleanup(){
 touch data/stop
 if ((own));then sudo -n rmmod kf_wave;fi
 echo "$old"|sudo -n tee "$g"
}
test ! -d /sys/module/kf_wave
test "$(cat /sys/devices/system/cpu/isolated)" = 3
mkdir data
trap cleanup EXIT
echo performance|sudo -n tee "$g"
date -Is
uname -a
for module in [0-9]*-?/kf_wave.ko; do
 test -f "${module%/*}.skipped" || sha256sum "$module"
done
once(){
 if [[ -f $2-$3.skipped ]]; then echo "skipped $1 $2 $3 (IRQ copy budget)"; return; fi
 if [[ $1 != smoke ]];then kill -0 "$hp"; fi
 f=data/$1-$2-$3
 echo "$f $(date +%s.%N)"
 sudo -n insmod "./$2-$3/kf_wave.ko" frames=$4
 own=1
 if [[ $1 = smoke ]];then sleep .45
 else
  sleep .12
  sudo -n cyclictest -a3 -p95 -m -i997 -t1 -l1800 -q > "$f.ct"
  sleep .25
 fi
 sudo -n cat /sys/kernel/debug/kf_wave/report > "$f.txt"
 if [[ -e /sys/kernel/debug/kf_wave/budget ]]; then
  sudo -n cat /sys/kernel/debug/kf_wave/budget > "$f.budget"
 fi
 sudo -n rmmod kf_wave
 own=0
 echo "$f $(head -1 "$f.txt")"
 grep -q "n=$4 .*bad=0 .*halt=0" "$f.txt"
}
for m in 0 1 2;do once smoke 4096 "$m" 24;done
(for i in {1..1400};do
 test ! -f data/stop || break
 date +%s.%N
 taskset -c 3 timeout 8s hackbench -T -g 1 -f 10 -l 200
done) >hack.log 2>&1 &
hp=$!
sleep .4
for r in 1 2;do
 sizes="64 1024 4096 16384 65536 262144"; modes="0 1 2"
 if ((r==2));then sizes="262144 65536 16384 4096 1024 64"; modes="2 1 0";fi
 for b in $sizes;do for m in $modes;do once "$r" "$b" "$m" 200;done;done
done
kill -0 "$hp"
touch data/stop
wait "$hp"
date -Is
echo complete
