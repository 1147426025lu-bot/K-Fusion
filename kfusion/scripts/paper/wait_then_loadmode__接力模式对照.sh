#!/usr/bin/env bash
# 等主矩阵（四组负载梯度）自然结束，再接力跑两档负载模式对照。
# 单独放成脚本文件：调用它的命令行不含被 pgrep 的模式串，避免自匹配死循环。
set -uo pipefail
OUT=/home/pi/kfusion_results/four_arms_load
MODE_OUT=/home/pi/kfusion_results/four_arms_loadmode
LOG=/home/pi/loadmode_matrix.log
MAINLOG=/home/pi/load4_matrix.log

echo "[$(date +%H:%M:%S)] 等待器启动，监视主矩阵…" >>"$LOG"
while pgrep -f "[r]un_let_four_arms_load__" >/dev/null 2>&1; do sleep 20; done
sleep 45

{
  echo "[$(date +%H:%M:%S)] 主矩阵已退出"
  echo "--- 主矩阵尾部 ---"
  tail -12 "$MAINLOG" 2>/dev/null
  echo "--- 各档失败记录 ---"
  for d in "$OUT"/load_*; do
    [ -d "$d" ] || continue
    if [ -s "$d/fails.txt" ]; then
      echo "$(basename "$d"): $(tr '\n' ' ' <"$d/fails.txt")"
    else
      echo "$(basename "$d"): (无)"
    fi
  done
  echo "--- 主矩阵构建 sha ---"
  cat "$OUT/build_manifest.txt" 2>/dev/null
  echo "------------------"
} >>"$LOG" 2>&1

cd /home/pi/K-Fusion || exit 1
echo "[$(date +%H:%M:%S)] 启动模式对照：bandwidth,saturate（复用主矩阵构建）" >>"$LOG"
sudo -n env REUSE_BUILD="$OUT" OUT="$MODE_OUT" BASELINE_DIR="$OUT/load_0" \
  MODES=bandwidth,saturate REPS=5 DURATION=60 KF_WARMUP=10 TIER_OVERHEAD=60 \
  bash "kfusion/scripts/run_let_four_arms_loadmode__四组负载模式对照.sh" >>"$LOG" 2>&1
rc=$?
echo "[$(date +%H:%M:%S)] 模式对照结束 rc=$rc" >>"$LOG"
