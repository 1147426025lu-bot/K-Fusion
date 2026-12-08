#!/bin/bash
# ============================================================================
# run_paper_multitask__论文多任务.sh — W5 多任务 STRICT LET 测量矩阵
# ============================================================================
# 设计来源: docs/paper/MULTITASK_EVAL__多任务评估.md §3 实验矩阵
#   baseline      userspace（gcc 同源码） / fused（.ko）
#   measure_kind  soak（L2 安静） / stress（L1 + CPU0-2 hackbench）
#   重复          PAPER_RUNS（默认 3）
#   时长          DURATION_SEC（默认 120）
#   CPU           CPU3 隔离；测量前 PRE_IDLE_SEC（默认 90，profile 可覆盖）
#
# 产物:
#   results/paper/multitask/paper_multitask_merged.csv   ← 汇总脚本的输入
#   results/paper/multitask/<STAMP>_<baseline>_<kind>_r<N>.log
#
# 用法:
#   sudo PAPER_RUNS=3 DURATION_SEC=120 \
#     bash scripts/paper/run_paper_multitask__论文多任务.sh
#
# 快速烟测（跳过环境隔离与重建，只验通路）:
#   sudo MT_SKIP_ENV=1 MT_REUSE_BUILD=1 PAPER_RUNS=1 DURATION_SEC=10 \
#        MEASURE_KINDS=soak BASELINES=fused \
#     bash scripts/paper/run_paper_multitask__论文多任务.sh
# ============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
# shellcheck source=paper_common__论文公共.sh
source "$SCRIPT_DIR/paper_common__论文公共.sh"

PAPER_RUNS="${PAPER_RUNS:-3}"
DURATION_SEC="${DURATION_SEC:-120}"
MEASURE_KINDS="${MEASURE_KINDS:-soak,stress}"
BASELINES="${BASELINES:-userspace,fused}"
MT_CPU="${MT_CPU:-3}"
# 两臂调度类必须同值，否则测的是"CFS 唤醒延迟 vs FIFO 唤醒延迟"，不是运行位置。
# 历史数据（2026-12-06）两臂不同：userspace 走 chrt -f 99，fused 是裸 kthread（CFS）。
# 那批 8.7× 因此混入了调度类变量，只能说明"CFS 比 FIFO 差"，不能说明内核化好坏。
MT_USER_PRIO="${MT_USER_PRIO:-99}"
MT_FUSED_PRIO="${MT_FUSED_PRIO:-99}"
# 宿主睡眠分块（µs）。0 = 整段一次睡，与用户态 clock_nanosleep 语义等价；
# 历史默认 100 µs 会把 1 ms 睡眠切成 10 段，每段白付一次唤醒延迟（实测 +~100 µs）。
MT_SLEEP_CHUNK_US="${MT_SLEEP_CHUNK_US:-0}"
MT_TRACE_DIR="${MT_TRACE_DIR:-}"
# fused 臂 insmod 后到写 shutdown_request 之间的稳定期。
# 注意：模块的 cycles/abs_max 计数器**从 insmod 起算**，这段稳定期实际也被计入。
# 2026-12-06 实测：fused cycles=130007 vs userspace cycles=119994 —— 两臂窗口不等，
# 融合臂多吃了 10 s 预热（r1 的 252 µs 就是预热残留）。所以 userspace 臂跑同样长的
# 总窗口，两臂才对等：WINDOW = DURATION_SEC + MT_SETTLE_SEC。
MT_SETTLE_SEC="${MT_SETTLE_SEC:-10}"
WIN_SEC="$((DURATION_SEC + MT_SETTLE_SEC))"
# 写 shutdown_request 到主循环退出之间等多久
MT_STOP_WAIT_SEC="${MT_STOP_WAIT_SEC:-6}"
# 1 = 跳过 env_setup/teardown（隔离不生效，只用于烟测）
MT_SKIP_ENV="${MT_SKIP_ENV:-0}"
# 1 = 复用已有二进制与 .ko，不重建
MT_REUSE_BUILD="${MT_REUSE_BUILD:-0}"

PRJ="$(paper_root)"
OUT="$(paper_results_dir multitask)"
STAMP="mt_$(date +%Y%m%d_%H%M%S)"
CSV="$OUT/paper_multitask_merged.csv"
USPACE_BIN="$OUT/plc_multitask_uspace"
KO="$PRJ/test/plc_multitask_mod.ko"
MOD="plc_multitask_mod"
LOCK="$OUT/.multitask.lock"
SYS_SHUTDOWN="/sys/module/$MOD/parameters/shutdown_request"

EX_DIR="$PRJ/examples/plc_multitask__多任务示例"
PAPER_MANIFEST="$PRJ/manifests/manifest_plc_multitask_paper__论文多任务测量.env"

paper_csv_header "$CSV"

# ---------------------------------------------------------------- 前置检查
preflight() {
    local fail=0

    if [ "$(id -u)" -ne 0 ]; then
        echo "❌ 需要 root（chrt / insmod / 隔离都需要）" >&2
        return 1
    fi
    if [ -e "$LOCK" ]; then
        echo "❌ 已有测量在进行（$LOCK）。确认无进程后再删掉它。" >&2
        return 1
    fi
    command -v gcc >/dev/null 2>&1 || { echo "❌ 缺 gcc" >&2; fail=1; }
    command -v taskset >/dev/null 2>&1 || { echo "❌ 缺 taskset（util-linux）" >&2; fail=1; }
    command -v chrt >/dev/null 2>&1 || { echo "❌ 缺 chrt（util-linux）" >&2; fail=1; }
    [ -f "$PAPER_MANIFEST" ] || { echo "❌ 缺 manifest: $PAPER_MANIFEST" >&2; fail=1; }

    for kind in ${MEASURE_KINDS//,/ }; do
        if [ "$kind" = "stress" ] && ! command -v hackbench >/dev/null 2>&1; then
            echo "❌ stress 需要 hackbench（apt install rt-tests）" >&2
            fail=1
        fi
    done

    echo "=== cmdline 隔离检查 ==="
    if grep -qE '(^| )isolcpus=' /proc/cmdline; then
        echo "   ✅ isolcpus"
    else
        echo "   ⚠️ 缺 isolcpus（CPU${MT_CPU} 未被隔离，尾部会变差）"
    fi
    echo "   governor(CPU${MT_CPU}) = $(cat "/sys/devices/system/cpu/cpu${MT_CPU}/cpufreq/scaling_governor" 2>/dev/null || echo n/a)"

    return "$fail"
}

# ---------------------------------------------------------------- 构建
build_uspace() {
    echo "=== [build] userspace 二进制（gcc，同源码）==="
    # 与 paper manifest 的 clang flags 对齐：-O2 -fno-builtin -ffp-contract=off
    # MT_RUN_LOOPS=0 → 时长由外部信号结束
    # MT_PAPER_BASELINE：demo 默认打 "app"，这里显式钉成 "userspace" 与 CSV 口径一致
    gcc -O2 -fno-builtin -D_GNU_SOURCE -ffp-contract=off -DMT_RUN_LOOPS=0 \
        '-DMT_PAPER_BASELINE="userspace"' \
        -I"$EX_DIR" -I"$PRJ/include" \
        "$EX_DIR/plc_multitask_demo__主程序.c" \
        "$EX_DIR/plc_multitask_scheduler__调度器.c" \
        "$EX_DIR/plc_multitask_tasks__任务集.c" \
        "$EX_DIR/plc_multitask_uspace_stubs__用户态桩.c" \
        "$PRJ/src/runtime/plc_let__LET.c" \
        -lpthread -lm \
        -o "$USPACE_BIN"
    echo "    → $USPACE_BIN ($(stat -c %s "$USPACE_BIN") B)"
}

build_fused() {
    echo "=== [build] fused .ko（paper manifest）==="
    ( cd "$PRJ" && FORCE_REBUILD_KERNEL_O=0 \
        bash scripts/ignite_fused__通用ko构建.sh "$PAPER_MANIFEST" )
    [ -f "$KO" ] || { echo "❌ 构建后仍无 $KO" >&2; return 1; }
    echo "    → $KO ($(stat -c %s "$KO") B)"
}

# ---------------------------------------------------------------- 运行
# userspace：FIFO 绑 CPU，到点 SIGTERM，main 收尾打印 MtSummary + 落逐拍轨迹
run_userspace_cell() {
    local log="$1" pid rc=0 trace="${1%.log}.trace"

    [ -n "$MT_TRACE_DIR" ] && trace="$MT_TRACE_DIR/$(basename "${1%.log}").trace"
    KF_MT_TRACE="$trace" taskset -c "$MT_CPU" chrt -f "$MT_USER_PRIO" \
        "$USPACE_BIN" >"$log" 2>&1 &
    pid=$!
    # 与 fused 臂等长：fused 的计数器含 MT_SETTLE_SEC 预热，见文件头 WINDOW 说明
    sleep "$WIN_SEC"
    kill -TERM "$pid" 2>/dev/null || true
    wait "$pid" || rc=$?
    return "$rc"
}

# fused：insmod → 稳定 → 计时 → shutdown_request → 抓轨迹/dmesg → rmmod
run_fused_cell() {
    local log="$1" prio="${2:-$MT_FUSED_PRIO}" rc=0 trace="${1%.log}.trace"

    [ -n "$MT_TRACE_DIR" ] && trace="$MT_TRACE_DIR/$(basename "${1%.log}").trace"

    if lsmod | grep -q "^${MOD} "; then
        echo "    ⚠️ ${MOD} 已在位，先卸载" >&2
        rmmod "$MOD" 2>/dev/null || return 1
    fi

    dmesg -C 2>/dev/null || true
    # fused_cpu 钉的是宿主 kthread（main 入口），fused_hrtimer_cpu 钉的是 hrtimer 睡眠路径，
    # 两个参数各管一段，必须同时给；fused_prio 与用户态臂的 chrt -f N 对齐。
    if ! insmod "$KO" "fused_cpu=$MT_CPU" "fused_hrtimer_cpu=$MT_CPU" \
                  "fused_prio=$prio" "fused_sleep_chunk_us=$MT_SLEEP_CHUNK_US"; then
        echo "❌ insmod 失败" >&2
        return 1
    fi
    sleep "$MT_SETTLE_SEC"

    sleep "$DURATION_SEC"

    # 优雅停机：写 module_param_cb 让主循环退出并打印 MtSummary
    if [ -w "$SYS_SHUTDOWN" ]; then
        echo 1 >"$SYS_SHUTDOWN" 2>/dev/null || rc=1
        sleep "$MT_STOP_WAIT_SEC"
    else
        echo "    ⚠️ 无 shutdown_request 参数，直接 rmmod（summary 可能缺失）" >&2
        rc=1
    fi

    # 逐拍轨迹必须在 rmmod 之前抓（环在模块内存里）；主循环已退出，环不再变化
    if [ -r /sys/kernel/debug/fused_mt_trace ]; then
        cat /sys/kernel/debug/fused_mt_trace >"$trace" 2>/dev/null || rc=1
        echo "    → trace=$(wc -l <"$trace" 2>/dev/null || echo 0) 行  $trace"
    else
        echo "    ⚠️ 无 /sys/kernel/debug/fused_mt_trace（debugfs 未挂或未链接 LET 运行时）" >&2
    fi

    # 先抓一次（主循环若已退出，summary 就在这里）
    dmesg >"$log" 2>&1 || true

    rmmod "$MOD" 2>/dev/null || true
    # rmmod 后 ring buffer 仍在，再抓一次把 exit 路径的输出收进来
    dmesg >>"$log" 2>&1 || true

    if ! grep -q "MtSummary:" "$log"; then
        echo "    ⚠️ 日志里没有 MtSummary（检查 dmesg）" >&2
        rc=1
    fi
    return "$rc"
}

# ---------------------------------------------------------------- 单 cell
run_cell() {
    local baseline="$1" kind="$2" idx="$3"
    local log="$OUT/${STAMP}_${baseline}_${kind}_r${idx}.log"
    local rc=0 fprio_used="$MT_FUSED_PRIO"

    [ "$baseline" = "fused_cfs" ] && fprio_used=0

    echo ""
    echo "=== [$baseline / $kind] run $idx/$PAPER_RUNS（窗口 ${WIN_SEC}s，CPU${MT_CPU}）==="

    if [ "$MT_SKIP_ENV" != "1" ]; then
        paper_env_setup "$kind" || echo "    ⚠️ env_setup 有告警，继续" >&2
    fi
    if [ "$kind" = "stress" ]; then
        paper_stress_start || echo "    ⚠️ 背景加压未起，继续" >&2
        sleep 5
    fi

    if [ "$baseline" = "userspace" ]; then
        run_userspace_cell "$log" || rc=$?
    elif [ "$baseline" = "fused_cfs" ]; then
        # 第三臂：同一份 .ko，只把调度类退化回 SCHED_OTHER。
        # 用来把"运行位置"与"调度类"分开——历史 8.7× 的差额主要来自这里。
        run_fused_cell "$log" 0 || rc=$?
    else
        run_fused_cell "$log" "$MT_FUSED_PRIO" || rc=$?
    fi

    if [ "$kind" = "stress" ]; then
        paper_stress_stop || true
    fi
    if [ "$MT_SKIP_ENV" != "1" ]; then
        paper_env_teardown || true
    fi

    # 回填 CSV：duration 用分钟（与 header 字段一致），notes 记实际窗口秒数与两臂调度类
    paper_append_csv "$CSV" "$STAMP" "$baseline" "$kind" \
        "${ISOLATION_LEVEL:-na}" "$idx" "$((WIN_SEC / 60))" "$log" "$rc" \
        "window=${WIN_SEC}s uprio=${MT_USER_PRIO} fprio=${fprio_used} chunk_us=${MT_SLEEP_CHUNK_US}"

    local abs
    abs=$(paper_parse_abs_max "$log" | cut -d'|' -f1)
    echo "    → abs_max_ns=${abs:-（空）}  rc=$rc  log=$log"
}

# ---------------------------------------------------------------- 主流程
main() {
    preflight
    trap 'rm -f "$LOCK"' EXIT
    : >"$LOCK"

    echo "════ W5 多任务测量 STAMP=$STAMP ════"
    echo "  baseline:    $BASELINES"
    echo "  measure:     $MEASURE_KINDS"
    echo "  runs×时长:   ${PAPER_RUNS} × ${WIN_SEC}s（两臂等长窗口：DURATION_SEC+MT_SETTLE_SEC）"
    echo "  CPU:         $MT_CPU   PRE_IDLE=${PRE_IDLE_SEC:-90}s"
    echo "  skip_env:    $MT_SKIP_ENV   reuse_build: $MT_REUSE_BUILD"
    echo "  CSV:         $CSV"

    if [ "$MT_REUSE_BUILD" != "1" ]; then
        build_uspace
        build_fused
    else
        [ -x "$USPACE_BIN" ] || { echo "❌ MT_REUSE_BUILD=1 但缺 $USPACE_BIN" >&2; exit 1; }
        [ -f "$KO" ] || { echo "❌ MT_REUSE_BUILD=1 但缺 $KO" >&2; exit 1; }
        echo "=== 复用已有产物（未重建）==="
    fi

    for kind in ${MEASURE_KINDS//,/ }; do
        for baseline in ${BASELINES//,/ }; do
            for idx in $(seq 1 "$PAPER_RUNS"); do
                run_cell "$baseline" "$kind" "$idx" || true
            done
        done
    done

    echo ""
    echo "════ 完成 ════"
    echo "CSV:  $CSV"
    echo "汇总: python3 scripts/paper/paper_summarize_multitask__多任务汇总.py \\"
    echo "        --csv $CSV --out $OUT/paper_multitask_summary.md"
}

main "$@"
