#!/bin/bash
# M4c 姿势门禁验证（第二版）：一份 .ko 三格
#   A 规范姿势      chunk=0  prio=99            → 通过，窗口判据有效
#   B 缺省参数      chunk=100 prio=0            → 拒启，main rc=1
#   C 逃生开关      chunk=100 prio=0 allow=1    → 放行，verdict=UNAVAILABLE
set -u
KO=/home/pi/kf-chunk/kfusion/test/plc_multitask_mod.ko
MOD=plc_multitask_mod
SYS=/sys/module/$MOD/parameters/shutdown_request
CELL=/home/pi/m4d_cells
mkdir -p "$CELL"

lsmod | grep -q "^$MOD " && rmmod $MOD

cell() {
	local tag="$1"; shift
	echo "########## $tag ${*:-(无额外参数)}"
	dmesg -C 2>/dev/null
	if insmod "$KO" fused_cpu=3 fused_hrtimer_cpu=3 "$@" 2>"$CELL/$tag.err"; then
		echo "  insmod rc=0"
		sleep 3
		if [ -w "$SYS" ]; then echo 1 > "$SYS"; sleep 2; fi
	else
		echo "  insmod rc!=0"
	fi
	dmesg | sed 's/^\[[^]]*\] //' |
		grep -E "MtWinHost|mt-win:|MtWinTotal|sleep_chunk_us|worker policy|fused main rc|PLCFusion: loaded" \
		> "$CELL/$tag.txt"
	cat "$CELL/$tag.txt"
	[ -s "$CELL/$tag.err" ] && { echo "  --- insmod stderr ---"; cat "$CELL/$tag.err"; }
	lsmod | grep -q "^$MOD " && rmmod $MOD
	echo
}

cell A_canonical fused_prio=99 fused_sleep_chunk_us=0
cell B_default
cell C_escape fused_prio=0 fused_sleep_chunk_us=100 fused_win_allow_noncanonical=1
echo "=== done ==="
