#!/bin/bash
# W5 多任务正式矩阵的"脱会话"启动器。
#
# 为什么需要它：soak 格位用 L2 隔离会 `ip link set eth0 down`，而 SSH 正走 eth0，
# 交互会话一断整条脚本就跟着 SIGHUP 死掉。正式矩阵必须 setsid 脱离会话。
#
# 2026-12-06 实测教训：第一格结束 teardown 只做了 `ip link set up`，L3（地址/默认
# 路由）没恢复 → SSH 永久失联 2 小时，而板子其实一直活着并跑完了全部 12 格。
# 隔离脚本现已补 L3 回填 + 载波重协商（见 tune/rt_host_isolate__CPU隔离.sh）。
#
# 用法（板上，root）：
#   sudo -n setsid nohup bash kfusion/scripts/paper/mt_launch__矩阵后台启动.sh \
#       > /home/pi/mt_matrix.log 2>&1 < /dev/null &
#   # 之后用 ping + tail 日志观察进度，别用交互会话直接跑
set -u

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
KF_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"   # → kfusion/
cd "$KF_ROOT" || exit 1

PAPER_RUNS="${PAPER_RUNS:-3}"
DURATION_SEC="${DURATION_SEC:-120}"

exec env PAPER_RUNS="$PAPER_RUNS" DURATION_SEC="$DURATION_SEC" \
    bash "$SCRIPT_DIR/run_paper_multitask__论文多任务.sh"
