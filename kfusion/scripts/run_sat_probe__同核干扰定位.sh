#!/usr/bin/env bash
# run_sat_probe__同核干扰定位.sh — 用可调工作集的忙循环定位"同核干扰"的机制
#
# 背景：`saturate` 档（stress-ng --cpu 100% 钉 cpu3）让四臂一致慢 19–29%，
# **包括 SCHED_FIFO(80) 的 A**。FIFO 的时间片抢不走，所以不是调度抢占；
# 剩下两个候选：① 同核 L1/L2 私有缓存被污染 ② 同核 tick/IPI/流水线共享。
# stress-ng 同时具备两者，分不开。本脚本用 kfusion/src/sat_probe__同核干扰源.c
# 只改"工作集大小"这一个自变量：
#
#   none     不起干扰源 → 基线，用来把"测量自身"（insmod/rmmod、日志写盘）
#                               产生的中断与抖动减掉
#   reg      kb=0       纯寄存器，不碰 D-cache，但仍有 tick、仍占流水线
#   l1       kb=32      32 KiB，L1D 满载
#   l2       kb=512     512 KiB，L2 内
#   dram     kb=8192    8 MiB，超出 1 MiB L2，必然走 DRAM
#
# 判读（写在这里便于事后证伪）：
#   reg 就劣化             → 中断/流水线是主因，缓存不是
#   reg 不动、l1 才劣化     → L1D 污染是主因
#   只有 dram 才劣化        → 必须走 DRAM 才伤，与本地缓存无关
#
# 同时采 /proc/interrupts 的 cpu3 列与 /proc/stat 的 cpu3 行：
#   前者证明"干扰源确实在往 cpu3 投中断"，后者证明干扰源确实 100% 占用了 cpu3。
#
# 用法（板端）：
#   REUSE_BUILD=/home/pi/kfusion_results/four_arms_load \
#   OUT=/home/pi/kfusion_results/sat_probe \
#     bash run_sat_probe__同核干扰定位.sh
#
# 环境：REPS_C(5) REPS_A(3) DURATION(60) KF_WARMUP(10) KF_CPU(3)
#       A_TIERS("none l1") TIER_OVERHEAD(60)
set -uo pipefail

KF="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OUT="${OUT:?需要 OUT=<产物根目录>}"
REUSE_BUILD="${REUSE_BUILD:?需要 REUSE_BUILD=<含 build_c 的主矩阵产物根>}"
REPS_C="${REPS_C:-5}"
REPS_A="${REPS_A:-3}"
DURATION="${DURATION:-60}"
WARMUP="${KF_WARMUP:-10}"
CPU="${KF_CPU:-3}"
OVERHEAD="${TIER_OVERHEAD:-60}"
A_TIERS="${A_TIERS:-none l1_32k}"

# label:kb —— none 用负值表示"不起干扰源"
TIERS=("none:-1" "reg:0" "l1_32k:32" "l2_512k:512" "dram_8m:8192")

mkdir -p "$OUT"
log() { echo "[$(date +%H:%M:%S)] $*"; }

if [ "$(id -u)" = 0 ]; then SUDO=(); else SUDO=(sudo -n); fi
"${SUDO[@]}" bash -c 'for c in /sys/devices/system/cpu/cpu[0-9]*/cpufreq/scaling_governor; do echo performance > "$c" 2>/dev/null || true; done'

KO_C="$REUSE_BUILD/build_c/kmod_hrtimer/kf_task.ko"
[ -f "$KO_C" ] || { echo "❌ 缺 $KO_C" >&2; exit 1; }

{
  echo "date=$(date -Is)"
  echo "kernel=$(uname -r)"
  echo "cmdline=$(cat /proc/cmdline)"
  echo "isolated=$(cat /sys/devices/system/cpu/isolated 2>/dev/null)"
  echo "reps_c=$REPS_C reps_a=$REPS_A duration=${DURATION}s warmup=${WARMUP}s cpu=$CPU"
  echo "a_tiers=$A_TIERS"
  echo "reuse_build=$REUSE_BUILD"
  echo "ko_c_sha=$(sha256sum "$KO_C" | cut -d' ' -f1)"
  for c in 0 1 2 3; do
    echo "cpu${c}_governor=$(cat /sys/devices/system/cpu/cpu${c}/cpufreq/scaling_governor 2>/dev/null)"
    echo "cpu${c}_cur_freq=$(cat /sys/devices/system/cpu/cpu${c}/cpufreq/scaling_cur_freq 2>/dev/null)"
  done
} >"$OUT/platform_start.txt" 2>&1
cat "$OUT/platform_start.txt"

# ── 编译干扰源 ──────────────────────────────────────────────────────────────
PROBE="$OUT/sat_probe"
SRC="$KF/src/sat_probe__同核干扰源.c"
gcc -O2 -Wall -o "$PROBE" "$SRC" || { echo "❌ sat_probe 编译失败" >&2; exit 1; }
log "sat_probe 编译完成（sha=$(sha256sum "$PROBE" | cut -d' ' -f1 | cut -c1-12)）"

irq_cpu3() { awk 'NR>1 && NF>=5 {s+=$5} END{printf "%d", s+0}' /proc/interrupts; }
cpu3_stat() { awk '/^cpu3 /{t=0; for(i=2;i<=9;i++) t+=$i; printf "%d %d", t, $5+$6}' /proc/stat; }

TIER_SEC=$(( REPS_C * (DURATION + OVERHEAD) + 240 ))
log "每档预算 ${TIER_SEC}s（C 臂 ${REPS_C} 轮 × ${DURATION}s）"

idx=0
for spec in "${TIERS[@]}"; do
  label="${spec%%:*}"; kb="${spec##*:}"
  tier="$OUT/probe_$(printf '%02d' "$idx")_${label}"
  idx=$((idx + 1))
  mkdir -p "$tier"
  log "──── 档 $label（工作集 kb=$kb）→ $tier"

  sudo pkill -x sat_probe 2>/dev/null
  sleep 2
  read -r t0 i0 <<<"$(cpu3_stat)"
  irq0=$(irq_cpu3)

  lpid=""
  if [ "$kb" -ge 0 ]; then
    taskset -c "$CPU" "$PROBE" "$kb" "$TIER_SEC" >"$tier/probe.log" 2>&1 &
    lpid=$!
    sleep 8
    if ! kill -0 "$lpid" 2>/dev/null; then
      log "❌ 干扰源未启动（见 $tier/probe.log）"
      continue
    fi
  fi

  for r in $(seq 1 "$REPS_C"); do
    sudo rmmod kf_task 2>/dev/null
    KO="$KO_C" TAG=C OUT="$tier/C" REPS=1 DURATION="$DURATION" KF_HRD=1 \
      KF_REP_TAG="rep$r" KF_WARMUP="$WARMUP" \
      bash "$KF/scripts/run_let_arm__单臂N轮.sh" >>"$tier/arm_C.log" 2>&1
    rc=$?
    log "  C rep$r rc=$rc"
    [ "$rc" = "0" ] || echo "C rep$r rc=$rc" >>"$tier/fails.txt"
  done

  case " $A_TIERS " in
    *" $label "*)
      OUT="$tier/A" DURATION_SEC="$DURATION" REPS="$REPS_A" WARMUP_SEC="$WARMUP" \
        bash "$KF/scripts/run_let_userspace__A组用户态实验.sh" >"$tier/A.log" 2>&1
      rc=$?
      log "  A rc=$rc"
      [ "$rc" = "0" ] || echo "A rc=$rc" >>"$tier/fails.txt"
      ;;
  esac

  read -r t1 i1 <<<"$(cpu3_stat)"
  irq1=$(irq_cpu3)
  [ -n "$lpid" ] && { kill "$lpid" 2>/dev/null; wait "$lpid" 2>/dev/null; }

  dt=$((t1 - t0)); didle=$((i1 - i0))
  busy=0
  [ "$dt" -gt 0 ] && busy=$(( 100 * (dt - didle) / dt ))
  {
    echo "label=$label"
    echo "workset_kb=$kb"
    echo "measure_cpu=$CPU"
    echo "cpu3_busy_pct=$busy"
    echo "irq_cpu3_delta=$((irq1 - irq0))"
    echo "wall_s=$(( dt / 100 ))"   # USER_HZ=100 → jiffies
  } | tee "$tier/probe_config.txt"

  sleep 15
  log "──── 档 $label 完成（cpu3 忙 ${busy}%，cpu3 中断 +$((irq1 - irq0))）"
done

log "全部档位结束，开始汇总"
python3 "$KF/scripts/paper/summarize_four_arms_load__负载梯度汇总.py" \
  --root "$OUT" --prefix "probe_" --baseline-dir "$OUT/probe_00_none" || true
log "ALL DONE → $OUT"
