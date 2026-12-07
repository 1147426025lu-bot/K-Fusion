#!/usr/bin/env bash
# run_let_four_arms_load__四组负载梯度.sh — A/B/C/D 四臂 × 负载梯度
#
# 为什么需要这个脚本：四组主表（A 8.31 / B 7.95 / C 1.25 / D 1.28 µs）全是**空载**测的。
# "瓶颈在唤醒路径/跨界"这个论断恰恰要在负载下才受检验：负载一上来，hrtimer 到期后的
# 唤醒延迟会被 ksoftirqd / RCU / 内存带宽挤长，而不同臂被挤的程度不一样。
#
# 负载位置：只压非隔离核（Pi4 online=0-3, isolated=3 → 0,1,2）。CPU3 上只跑测量。
#   cmdline 里 irqaffinity=0-2 / workqueue.cpumask=7，所以中断与工作队列本来就在负载核上，
#   这是"外部干扰"而不是"测量核被抢"，语义清楚。
# 梯度语义：stress-ng --cpu N --cpu-load P → N 个 worker，**每个 worker 忙 P%**，
#   即"每核占用 P%"，不是"整机 P%"。load_config.txt 里记的是 per-worker 值。
#
# 与 run_four_arms_v2 的唯一差别是「加了负载」：同一份 SRC、同一份 CONTRACT、
# 同一份宿主、同一批读写实现（C 组走 build_hand_host，D 组走 KF_LET_STUB_SEAM），
# 所有档位复用同一份构建 → 档间唯一变量只有负载。
#
# 用法（板端）：
#   OUT=/home/pi/kfusion_results/four_arms_load \
#     LOADS=0,25,50,75,100 REPS=3 DURATION=60 bash run_let_four_arms_load__四组负载梯度.sh
#   # 复用已有构建（只换梯度/轮数，不重编）：
#   REUSE_BUILD=/home/pi/kfusion_results/four_arms_v2 OUT=... bash ...
#   # 单档烟测：
#   LOADS=100 REPS=1 DURATION=5 OUT=/tmp/smoke bash ...
#
# 环境：LOADS(0,25,50,75,100) REPS(3) DURATION(60) KF_WARMUP(10) KF_CPU(3)
#       TIER_OVERHEAD(45) REUSE_BUILD() ARM_ONLY()
set -uo pipefail

KF="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SRC="$KF/examples/ecos/let_pc_shared__LET产消共享.c"
CONTRACT="$KF/contracts/examples/let_pc_shared.time.json"

OUT="${OUT:?需要 OUT=<产物根目录>}"
LOADS="${LOADS:-0,25,50,75,100}"
REPS="${REPS:-3}"
DURATION="${DURATION:-60}"
WARMUP="${KF_WARMUP:-10}"
CPU="${KF_CPU:-3}"
OVERHEAD="${TIER_OVERHEAD:-45}"
REUSE_BUILD="${REUSE_BUILD:-}"
ARM_ONLY="${ARM_ONLY:-}"

ARMS=(A B C D)
if [ -n "$ARM_ONLY" ]; then
  IFS=',' read -r -a ARMS <<<"$ARM_ONLY"
fi
# 内核三臂单独列出：它们的执行顺序按轮次轮换，A 组另起一段
KARMS=()
HAS_A=0
for arm in "${ARMS[@]}"; do
  if [ "$arm" = "A" ]; then HAS_A=1; else KARMS+=("$arm"); fi
done
NK=${#KARMS[@]}

mkdir -p "$OUT"
log() { echo "[$(date +%H:%M:%S)] $*"; }

if [ "$(id -u)" = 0 ]; then SUDO=(); else SUDO=(sudo -n); fi

# ── 调频口径 ────────────────────────────────────────────────────────────────
# ondemand 在隔离核空转时会把频率压到 600–700 MHz，同一份代码时延高 2.6×
# （2026-11-21 A/C/D 比值 2.58–2.60 就是 ondemand/performance 的对照）。
# 梯度实验里 25% 与 100% 负载的自然频率轨迹完全不同，不钉死 governor 就分不清
# "负载的影响"和"频率的影响"。
"${SUDO[@]}" bash -c 'for c in /sys/devices/system/cpu/cpu[0-9]*/cpufreq/scaling_governor; do echo performance > "$c" 2>/dev/null || true; done'

{
  echo "date=$(date -Is)"
  echo "kernel=$(uname -r)"
  echo "cmdline=$(cat /proc/cmdline)"
  echo "isolated=$(cat /sys/devices/system/cpu/isolated 2>/dev/null)"
  echo "online=$(cat /sys/devices/system/cpu/online)"
  echo "loads=$LOADS reps=$REPS duration=${DURATION}s warmup=${WARMUP}s measure_cpu=$CPU"
  for c in 0 1 2 3; do
    echo "cpu${c}_governor=$(cat /sys/devices/system/cpu/cpu${c}/cpufreq/scaling_governor 2>/dev/null)"
    echo "cpu${c}_cur_freq=$(cat /sys/devices/system/cpu/cpu${c}/cpufreq/scaling_cur_freq 2>/dev/null)"
  done
} >"$OUT/platform_start.txt" 2>&1
cat "$OUT/platform_start.txt"

# ── 负载核 = 所有存在且非测量核 ─────────────────────────────────────────────
LOAD_CPUS=""
for c in 0 1 2 3 4 5 6 7; do
  [ -d "/sys/devices/system/cpu/cpu$c" ] || continue
  [ "$c" = "$CPU" ] && continue
  LOAD_CPUS="${LOAD_CPUS:+$LOAD_CPUS,}$c"
done
[ -n "$LOAD_CPUS" ] || { echo "❌ 找不到负载核" >&2; exit 1; }
NLOAD=$(( $(echo "$LOAD_CPUS" | tr -cd ',' | wc -c) + 1 ))
log "负载核=$LOAD_CPUS（$NLOAD 个），测量核=cpu$CPU"

# ── 构建（一次，全档复用）────────────────────────────────────────────────────
if [ -n "$REUSE_BUILD" ]; then
  log "复用构建 $REUSE_BUILD（跳过重编）"
  BUILDD="$REUSE_BUILD/build_d"
  BUILDC="$REUSE_BUILD/build_c"
else
  BUILDD="$OUT/build_d"
  BUILDC="$OUT/build_c"
  log "构建 D（seam：宿主 + 生成读写实现）"
  KF_LET_STUB_SEAM=1 FORCE_CHOSEN=D@linux_kernel TIME_CONTRACT="$CONTRACT" \
    OUT_DIR="$BUILDD" OUT="$BUILDD" \
    bash "$KF/scripts/kf_unify__统一流水线.sh" "$SRC" >"$BUILDD.log" 2>&1 || {
      tail -15 "$BUILDD.log" >&2; echo "❌ D 构建失败"; exit 1; }
  log "构建 C（同一宿主，let_impl.c 换手写版）"
  FORCE_CHOSEN=D@linux_kernel TIME_CONTRACT="$CONTRACT" OUT_DIR="$BUILDC" \
    bash "$KF/scripts/build_hand_host__C组共用宿主.sh" "$SRC" >"$BUILDC.log" 2>&1 || {
      tail -15 "$BUILDC.log" >&2; echo "❌ C 构建失败"; exit 1; }
fi

KO_D="$BUILDD/kmod_hrtimer/kf_task.ko"
KO_C="$BUILDC/kmod_hrtimer/kf_task.ko"
[ -f "$KO_D" ] && [ -f "$KO_C" ] || { echo "❌ 缺 .ko"; exit 1; }
{
  echo "ko_d_sha=$(sha256sum "$KO_D" | cut -d' ' -f1)"
  echo "ko_c_sha=$(sha256sum "$KO_C" | cut -d' ' -f1)"
  echo "host_d_sha=$(sha256sum "$BUILDD/kmod_hrtimer/ecos_fused_linux.c" | cut -d' ' -f1)"
  echo "host_c_sha=$(sha256sum "$BUILDC/kmod_hrtimer/ecos_fused_linux.c" | cut -d' ' -f1)"
} | tee "$OUT/build_manifest.txt"

# 单档预算：4 臂 × REPS 轮 ×（测量 + 导出/装卸余量）+ 收尾缓冲
TIER_SEC=$(( REPS * (DURATION + OVERHEAD) * 4 + 120 ))
log "每档预算 ${TIER_SEC}s（${REPS} 轮 × ${DURATION}s，余量 ${OVERHEAD}s/轮）"

run_arm_one() {
  local tier="$1" arm="$2" rep="$3" ko hrd
  case "$arm" in
    B) ko="$KO_D"; hrd=0 ;;   # 同一宿主，读写走工作线程
    C) ko="$KO_C"; hrd=1 ;;   # 同一宿主，手写读写实现
    D) ko="$KO_D"; hrd=1 ;;   # 同一宿主，生成读写实现
    *) echo "unknown arm $arm" >&2; return 2 ;;
  esac
  sudo rmmod kf_task 2>/dev/null
  KO="$ko" TAG="$arm" OUT="$tier/$arm" REPS=1 DURATION="$DURATION" \
    KF_HRD="$hrd" KF_REP_TAG="rep$rep" KF_WARMUP="$WARMUP" \
    bash "$KF/scripts/run_let_arm__单臂N轮.sh" >>"$tier/arm_${arm}.log" 2>&1
}

run_tier() {
  local p="$1"
  local tier="$OUT/load_${p}"
  local lpid="" r i off rc arm
  mkdir -p "$tier"
  log "──── 负载 ${p}% → $tier"

  if [ "$p" -gt 0 ]; then
    taskset -c "$LOAD_CPUS" stress-ng --cpu "$NLOAD" --cpu-load "$p" \
      --timeout "${TIER_SEC}s" --quiet >"$tier/load.log" 2>&1 &
    lpid=$!
    sleep 5
    if ! kill -0 "$lpid" 2>/dev/null; then
      log "❌ 负载进程未启动（见 $tier/load.log）"
      return 1
    fi
  fi
  {
    echo "load_pct=$p"
    echo "load_cpus=$LOAD_CPUS"
    echo "load_workers=$NLOAD"
    echo "load_cmd=taskset -c $LOAD_CPUS stress-ng --cpu $NLOAD --cpu-load $p --timeout ${TIER_SEC}s"
    echo "measure_cpu=$CPU"
  } >"$tier/load_config.txt"

  if [ "$HAS_A" = "1" ]; then
    OUT="$tier/A" DURATION_SEC="$DURATION" REPS="$REPS" WARMUP_SEC="$WARMUP" \
      bash "$KF/scripts/run_let_userspace__A组用户态实验.sh" >"$tier/A.log" 2>&1
    rc=$?
    log "  A rc=$rc"
    [ "$rc" = "0" ] || echo "A rc=$rc" >>"$tier/fails.txt"
  fi

  # 内核三臂按轮次轮换（B→C→D / C→D→B / …），避免单臂连续跑把热漂移记到臂头上
  if [ "$NK" -gt 0 ]; then
    for r in $(seq 1 "$REPS"); do
      off=$(( (r - 1) % NK ))
      for i in $(seq 0 $((NK - 1))); do
        arm="${KARMS[$(((off + i) % NK))]}"
        run_arm_one "$tier" "$arm" "$r"
        rc=$?
        log "  $arm rep$r rc=$rc"
        [ "$rc" = "0" ] || echo "$arm rep$r rc=$rc" >>"$tier/fails.txt"
      done
    done
  fi

  if [ -n "$lpid" ]; then
    kill "$lpid" 2>/dev/null
    wait "$lpid" 2>/dev/null
  fi
  sleep 10   # 让 ksoftirqd / RCU 回落，避免上一档的尾巴带进下一档
  log "──── 档 ${p}% 完成"
}

for p in ${LOADS//,/ }; do
  run_tier "$p" || log "⚠️ 档 $p% 有失败，继续下一档"
done

log "全部档位结束，开始汇总"
python3 "$KF/scripts/paper/summarize_four_arms_load__负载梯度汇总.py" --root "$OUT" || true
log "ALL DONE → $OUT"
