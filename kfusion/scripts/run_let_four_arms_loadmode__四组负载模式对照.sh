#!/usr/bin/env bash
# run_let_four_arms_loadmode__四组负载模式对照.sh — A/B/C/D 四臂 × 负载「类型」对照
#
# 为什么需要这个脚本：负载梯度（run_let_four_arms_load__四组负载梯度.sh）改的是
# stress-ng --cpu-load P，即"每核忙 P%"。它回答的是"忙得更多会不会更差"，但压不到
# 两类真正可能伤害实时路径的资源：
#   ① 内存带宽 / 末级缓存 —— --cpu 只做整数运算，工作集小，几乎不碰 DRAM；
#   ② 测量核自身被同核 CFS 任务抢占 —— --cpu 只压 0–2，CPU3 全程独占。
# 于是本脚本不改"压多狠"，只改"压什么、压在哪"，两档：
#
#   bandwidth  3 个 --vm worker（各 256 MiB，--vm-keep，pin 在 0–2）
#              语义：非隔离核跑内存密集负载，挤 DRAM 带宽与 L3；测量核不直接参与
#   saturate   1 个 --cpu worker 100% 钉在 CPU3（测量核本身）
#              语义：同核 CFS 满载，量化 isolcpus=3 与 SCHED_FIFO 的实际价值
#
# 预期写在这里是为了事后能证伪，不是为了先入为主：
#   - bandwidth：若 C/D 的 p99 明显劣化而 A/B 相对稳 → 内核路径的临界区被 cache
#     驱逐拉长；若四臂同步劣化 → 公共的 hrtimer 到期/入口段受累。
#   - saturate：A 组是 SCHED_FIFO(80)，CFS 的 stress-ng 抢不动它，A 应当基本不动；
#     若 A 明显劣化，说明瓶颈落在 FIFO 也保护不到的位置（唤醒源、中断投递）。
#     内核三臂的定时器回调跑在硬/软中断上下文，CFS 同样抢不动；若它们也劣化，
#     则劣化来自 cache/带宽，不是调度。
#
# 关键约束：本脚本**不重新构建**，强制复用主矩阵的 build_c/build_d，并校验 .ko 与
# 宿主源码的 sha256 与主矩阵 build_manifest.txt 完全一致。两档与主矩阵 0% 档之间
# 因此只差"负载类型"，不掺第二次编译。
#
# 用法（板端）：
#   REUSE_BUILD=/home/pi/kfusion_results/four_arms_load \
#   OUT=/home/pi/kfusion_results/four_arms_loadmode \
#     MODES=bandwidth,saturate REPS=5 DURATION=60 bash run_let_four_arms_loadmode__四组负载模式对照.sh
#   # 单档烟测：
#   MODES=saturate REPS=1 DURATION=5 OUT=/tmp/smoke bash ...
#
# 环境：MODES(bandwidth,saturate) REPS(5) DURATION(60) KF_WARMUP(10) KF_CPU(3)
#       VM_BYTES(256M) TIER_OVERHEAD(60) REUSE_BUILD(必填) ARM_ONLY() BASELINE_DIR()
set -uo pipefail

KF="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OUT="${OUT:?需要 OUT=<产物根目录>}"
REUSE_BUILD="${REUSE_BUILD:?需要 REUSE_BUILD=<主矩阵产物根，含 build_c/build_d>}"
MODES="${MODES:-bandwidth,saturate}"
REPS="${REPS:-5}"
DURATION="${DURATION:-60}"
WARMUP="${KF_WARMUP:-10}"
CPU="${KF_CPU:-3}"
OVERHEAD="${TIER_OVERHEAD:-60}"
VM_BYTES="${VM_BYTES:-256M}"
ARM_ONLY="${ARM_ONLY:-}"
BASELINE_DIR="${BASELINE_DIR:-}"

ARMS=(A B C D)
if [ -n "$ARM_ONLY" ]; then
  IFS=',' read -r -a ARMS <<<"$ARM_ONLY"
fi
KARMS=()
HAS_A=0
for arm in "${ARMS[@]}"; do
  if [ "$arm" = "A" ]; then HAS_A=1; else KARMS+=("$arm"); fi
done
NK=${#KARMS[@]}

mkdir -p "$OUT"
log() { echo "[$(date +%H:%M:%S)] $*"; }

if [ "$(id -u)" = 0 ]; then SUDO=(); else SUDO=(sudo -n); fi

# ── 调频口径（与梯度脚本一致：ondemand 在负载轨迹不同的档之间不可比）────────
"${SUDO[@]}" bash -c 'for c in /sys/devices/system/cpu/cpu[0-9]*/cpufreq/scaling_governor; do echo performance > "$c" 2>/dev/null || true; done'

# ── 负载核 = 所有存在且非测量核 ─────────────────────────────────────────────
LOAD_CPUS=""
for c in 0 1 2 3 4 5 6 7; do
  [ -d "/sys/devices/system/cpu/cpu$c" ] || continue
  [ "$c" = "$CPU" ] && continue
  LOAD_CPUS="${LOAD_CPUS:+$LOAD_CPUS,}$c"
done
[ -n "$LOAD_CPUS" ] || { echo "❌ 找不到负载核" >&2; exit 1; }
NLOAD=$(( $(echo "$LOAD_CPUS" | tr -cd ',' | wc -c) + 1 ))

{
  echo "date=$(date -Is)"
  echo "kernel=$(uname -r)"
  echo "cmdline=$(cat /proc/cmdline)"
  echo "isolated=$(cat /sys/devices/system/cpu/isolated 2>/dev/null)"
  echo "online=$(cat /sys/devices/system/cpu/online)"
  echo "modes=$MODES reps=$REPS duration=${DURATION}s warmup=${WARMUP}s measure_cpu=$CPU vm_bytes=$VM_BYTES"
  echo "reuse_build=$REUSE_BUILD"
  for c in 0 1 2 3; do
    echo "cpu${c}_governor=$(cat /sys/devices/system/cpu/cpu${c}/cpufreq/scaling_governor 2>/dev/null)"
    echo "cpu${c}_cur_freq=$(cat /sys/devices/system/cpu/cpu${c}/cpufreq/scaling_cur_freq 2>/dev/null)"
  done
} >"$OUT/platform_start.txt" 2>&1
cat "$OUT/platform_start.txt"
log "负载核=$LOAD_CPUS（$NLOAD 个），测量核=cpu$CPU"

# ── 构建校验：必须与主矩阵逐字节一致 ───────────────────────────────────────
BUILDD="$REUSE_BUILD/build_d"
BUILDC="$REUSE_BUILD/build_c"
KO_D="$BUILDD/kmod_hrtimer/kf_task.ko"
KO_C="$BUILDC/kmod_hrtimer/kf_task.ko"
for f in "$KO_D" "$KO_C" "$BUILDD/kmod_hrtimer/ecos_fused_linux.c" "$BUILDC/kmod_hrtimer/ecos_fused_linux.c"; do
  [ -f "$f" ] || { echo "❌ 缺 $f（REUSE_BUILD 指错？）" >&2; exit 1; }
done

{
  echo "ko_d_sha=$(sha256sum "$KO_D" | cut -d' ' -f1)"
  echo "ko_c_sha=$(sha256sum "$KO_C" | cut -d' ' -f1)"
  echo "host_d_sha=$(sha256sum "$BUILDD/kmod_hrtimer/ecos_fused_linux.c" | cut -d' ' -f1)"
  echo "host_c_sha=$(sha256sum "$BUILDC/kmod_hrtimer/ecos_fused_linux.c" | cut -d' ' -f1)"
} >"$OUT/build_manifest_reused.txt"
cat "$OUT/build_manifest_reused.txt"

if [ -f "$REUSE_BUILD/build_manifest.txt" ]; then
  if diff -q <(sort "$REUSE_BUILD/build_manifest.txt") <(sort "$OUT/build_manifest_reused.txt") >/dev/null; then
    log "✅ 构建 sha 与主矩阵一致（两档与主矩阵只差负载类型）"
  else
    log "❌ 构建 sha 与主矩阵不一致，会引入第二个变量，拒绝继续"
    diff <(sort "$REUSE_BUILD/build_manifest.txt") <(sort "$OUT/build_manifest_reused.txt") >&2
    exit 1
  fi
else
  log "⚠️ 主矩阵没有 build_manifest.txt，无法交叉校验（已记录本侧 sha 供事后比对）"
fi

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

run_mode() {
  local mode="$1"
  local tier="$OUT/mode_${mode}"
  local lpid="" r i off rc arm desc loadcmd
  mkdir -p "$tier"

  case "$mode" in
    bandwidth)
      desc="内存带宽：${NLOAD} 个 --vm worker × ${VM_BYTES}（--vm-keep），pin 在 $LOAD_CPUS"
      loadcmd="taskset -c $LOAD_CPUS stress-ng --vm $NLOAD --vm-bytes $VM_BYTES --vm-keep --timeout ${TIER_SEC}s --quiet"
      ;;
    saturate)
      desc="测量核饱和：1 个 --cpu worker 100% 钉在 cpu$CPU（与测量同核）"
      loadcmd="taskset -c $CPU stress-ng --cpu 1 --cpu-load 100 --timeout ${TIER_SEC}s --quiet"
      ;;
    *)
      log "❌ 未知模式 $mode（只支持 bandwidth / saturate）"
      return 1
      ;;
  esac

  log "──── 模式 $mode → $tier"
  log "     $desc"

  sudo pkill -x stress-ng 2>/dev/null
  sleep 2
  eval "$loadcmd" >"$tier/load.log" 2>&1 &
  lpid=$!
  sleep 8
  if ! kill -0 "$lpid" 2>/dev/null; then
    log "❌ 负载进程未启动（见 $tier/load.log）"
    return 1
  fi

  {
    echo "mode=$mode"
    echo "desc=$desc"
    echo "load_cpus=$LOAD_CPUS"
    echo "measure_cpu=$CPU"
    echo "vm_bytes=$VM_BYTES"
    echo "load_cmd=$loadcmd"
  } >"$tier/load_config.txt"

  if [ "$HAS_A" = "1" ]; then
    OUT="$tier/A" DURATION_SEC="$DURATION" REPS="$REPS" WARMUP_SEC="$WARMUP" \
      bash "$KF/scripts/run_let_userspace__A组用户态实验.sh" >"$tier/A.log" 2>&1
    rc=$?
    log "  A rc=$rc"
    [ "$rc" = "0" ] || echo "A rc=$rc" >>"$tier/fails.txt"
  fi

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
  sudo pkill -x stress-ng 2>/dev/null
  sleep 15   # 让 ksoftirqd / RCU / 页回收 回落，避免上一档的尾巴带进下一档
  log "──── 模式 $mode 完成"
}

IFS=',' read -r -a MODE_LIST <<<"$MODES"
for m in "${MODE_LIST[@]}"; do
  run_mode "$m" || log "⚠️ 模式 $m 有失败，继续下一档"
done

log "全部模式结束，开始汇总"
if [ -n "$BASELINE_DIR" ]; then
  python3 "$KF/scripts/paper/summarize_four_arms_load__负载梯度汇总.py" \
    --root "$OUT" --prefix "mode_" --baseline-dir "$BASELINE_DIR" || true
else
  python3 "$KF/scripts/paper/summarize_four_arms_load__负载梯度汇总.py" \
    --root "$OUT" --prefix "mode_" || true
fi
log "ALL DONE → $OUT"
