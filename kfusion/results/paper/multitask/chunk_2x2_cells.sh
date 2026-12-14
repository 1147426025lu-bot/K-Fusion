#!/bin/bash
# 2x2：同一份 .ko 只改 insmod 两个参数（睡眠分块 / 调度类）。
# 每格 dmesg -C 后立刻抓，杜绝跨格污染（第一版没清，三格互相串了）。
set -u
PRJ=/home/pi/kf-chunk/kfusion
KO="$PRJ/test/plc_multitask_mod.ko"
OUT="$PRJ/results/paper/multitask"
MOD=plc_multitask_mod
DUR="${1:-60}"

cell() {
    local name=$1 chunk=$2 prio=$3
    echo "### cell $name chunk=$chunk prio=$prio dur=$DUR"
    dmesg -C
    if ! insmod "$KO" fused_cpu=3 fused_hrtimer_cpu=3 \
            "fused_prio=$prio" "fused_sleep_chunk_us=$chunk"; then
        echo "insmod FAILED $name" >&2
        return 1
    fi
    sleep 10
    sleep "$DUR"
    echo 1 > "/sys/module/$MOD/parameters/shutdown_request"
    sleep 6
    dmesg | grep -E "sleep_chunk_us|worker policy|MtWinHost|MtWin:|MtWinTotal|MtCell:" \
        | sed 's/^\[[0-9. ]*\] //' > "$OUT/cell_$name.txt" 2>&1
    rmmod "$MOD" 2>/dev/null
    sleep 3
    echo "### done $name -> $(grep -c '^MtWin:' "$OUT/cell_$name.txt") 行"
}

cell "A_chunk0_prio99"     0  99
cell "B_chunk100_prio99" 100  99
cell "C_chunk0_prio0"      0   0
cell "D_chunk100_prio0"  100   0
echo "ALL DONE"
