#!/bin/bash
# ============================================================================
# ab_m1a_prio__重排前后对照.sh — M1a 的"改动是否伤性能"单变量对照
# ============================================================================
# 背景：M1a 把 dispatch 顺序改成 rate-monotonic（watchdog 5 ms 提到 sensor
# 10 ms 之前），并给 5 条跨任务数据边加了显式滞后声明。声明是纸面判据，
# **顺序却是运行时会变的东西**：同一个 tick 里多个 job 就绪时，prio 决定谁先跑。
# 所以必须回答一句：重排之后 late / exec 有没有变差。
#
# 设计（唯一自变量）
#   同一份源码、同一组编译选项、同一个 CPU、同一个调度类，
#   只有 -DMT_LEGACY_PRIO 有无 → 两臂 prio 表不同，其余逐字节相同。
#
# 为什么必须这样比
#   拿"改前的二进制"与"改后的二进制"比是错的三变量对照（声明表、priority、
#   以及顺带修掉的 alarm_log 竞态都会变）。这里两臂都含声明表与竞态修复。
#
# 产物
#   $OUT/<tag>_r<N>.trace  逐拍轨迹（seq job release dispatch finish）
#   $OUT/<tag>_r<N>.log    stdout（含 MtSummary）
#   $OUT/summary.md        两臂逐 job 的 late p50/p99/p99.9/max 与 exec p99
#
# 用法（板端, root）
#   sudo RUNS=3 DUR=60 IDLE=15 bash scripts/paper/ab_m1a_prio__重排前后对照.sh
#
# 判读
#   · late = dispatch − release 是唤醒路径，**理论上与 dispatch 顺序无关**
#     （每个 job 的 release 是绝对网格点，顺序只决定谁先被看到）。若 late 变了，
#     说明出现了"同拍排队把某个 job 推出下一拍"的耦合，必须查。
#   · exec = finish − dispatch 含同拍排队，**本来就会变**：把 watchdog 提前，
#     排在其后的 sensor/pid 的 exec 会变大，watchdog 自己变小。这是预期的，
#     关键是不能让 exec 越过 let_ns（越过就是提交超期，比顺序问题严重）。
# ============================================================================
set -euo pipefail

PRJ="${PRJ:-$HOME/K-Fusion/kfusion}"
OUT="${OUT:-$PRJ/results/paper/multitask/m1a_prio}"
RUNS="${RUNS:-3}"
DUR="${DUR:-60}"
IDLE="${IDLE:-15}"
CPU="${CPU:-3}"
UPRIO="${UPRIO:-99}"

EX_DIR="$PRJ/examples/plc_multitask__多任务示例"
SRCS=(
    "$EX_DIR/plc_multitask_demo__主程序.c"
    "$EX_DIR/plc_multitask_scheduler__调度器.c"
    "$EX_DIR/plc_multitask_tasks__任务集.c"
    "$EX_DIR/plc_multitask_uspace_stubs__用户态桩.c"
    "$PRJ/src/runtime/plc_let__LET.c"
)
CFLAGS=(-O2 -fno-builtin -D_GNU_SOURCE -ffp-contract=off -DMT_RUN_LOOPS=0
        "-DMT_PAPER_BASELINE=\"userspace\"" -I"$EX_DIR" -I"$PRJ/include")

mkdir -p "$OUT"

need_root() { [ "$(id -u)" -eq 0 ] || { echo "需要 root（chrt / governor）" >&2; exit 1; }; }

build_arm() {
    local tag="$1"; shift
    echo "=== [build] $tag（额外宏: ${*:-无}）==="
    gcc "${CFLAGS[@]}" "$@" "${SRCS[@]}" -lpthread -lm -o "$OUT/mt_$tag"
    echo "    → $OUT/mt_$tag"
}

run_arm() {
    local tag="$1"
    local idx="$2"
    local log="$OUT/${tag}_r${idx}.log"
    local trace="$OUT/${tag}_r${idx}.trace"

    taskset -c "$CPU" chrt -f "$UPRIO" env KF_MT_TRACE="$trace" \
        "$OUT/mt_$tag" >"$log" 2>&1 &
    local pid=$!
    sleep "$DUR"
    kill -TERM "$pid" 2>/dev/null || true
    wait "$pid" 2>/dev/null || true
    printf '    %-8s r%d  trace=%s 行  %s\n' "$tag" "$idx" \
        "$(wc -l <"$trace" 2>/dev/null || echo 0)" "$(grep -o 'MtSummary:.*' "$log" | head -1 | cut -c1-60)"
}

analyze() {
    python3 - "$OUT" "$RUNS" <<'PY'
import glob, os, statistics as st, sys

out, runs = sys.argv[1], int(sys.argv[2])
JOBS = ["supervisor", "watchdog", "sensor_fusion", "pid_control", "alarm_log", "stats_heap"]

def q(v, p):
    if not v:
        return float("nan")
    s = sorted(v)
    i = min(len(s) - 1, int(round((len(s) - 1) * p)))
    return s[i]

def load(path):
    late = {j: [] for j in range(len(JOBS))}
    exe = {j: [] for j in range(len(JOBS))}
    with open(path, errors="replace") as f:
        for line in f:
            p = line.split()
            if len(p) != 5 or not p[0].isdigit():
                continue
            j, rel, dis, fin = int(p[1]), int(p[2]), int(p[3]), int(p[4])
            late[j].append(dis - rel)
            exe[j].append(fin - dis)
    return late, exe

print("# M1a dispatch 顺序重排前后对照（late/exec，µs）\n")
print("两臂唯一差异：`-DMT_LEGACY_PRIO`（旧顺序 watchdog< sensor）。")
print("late = dispatch−release；exec = finish−dispatch。\n")

for tag in ("legacy", "rm"):
    files = sorted(glob.glob(os.path.join(out, "%s_r*.trace" % tag)))
    files = [f for f in files if not os.path.getsize(f) == 0][:runs]
    if not files:
        print("## %s: 无轨迹\n" % tag)
        continue
    print("## %s（%d 轮）\n" % (tag, len(files)))
    print("| job | late p50 | late p99 | late p99.9 | late max | exec p50 | exec p99 | exec max |")
    print("|---|---|---|---|---|---|---|---|")
    agg = {j: {"l": [], "e": []} for j in range(len(JOBS))}
    for fn in files:
        l, e = load(fn)
        for j in agg:
            agg[j]["l"] += l[j]
            agg[j]["e"] += e[j]
    for j, name in enumerate(JOBS):
        l, e = agg[j]["l"], agg[j]["e"]
        if not l:
            continue
        print("| %s | %.2f | %.2f | %.2f | %.2f | %.2f | %.2f | %.2f |" % (
            name, q(l, .5) / 1e3, q(l, .99) / 1e3, q(l, .999) / 1e3, max(l) / 1e3,
            q(e, .5) / 1e3, q(e, .99) / 1e3, max(e) / 1e3))
    print()

# RM 臂的 exec 是否越 let
LET_US = {"supervisor": 800, "watchdog": 2000, "sensor_fusion": 3000,
          "pid_control": 5000, "alarm_log": 15000, "stats_heap": 30000}
files = sorted(glob.glob(os.path.join(out, "rm_r*.trace")))
files = [f for f in files if os.path.getsize(f) > 0][:runs]
if files:
    agg = {j: [] for j in range(len(JOBS))}
    for fn in files:
        _, e = load(fn)
        for j in agg:
            agg[j] += e[j]
    print("## RM 臂 exec max vs let_ns（提交期限）\n")
    print("| job | exec max | let_ns | 余量 |")
    print("|---|---|---|---|")
    for j, name in enumerate(JOBS):
        if not agg[j]:
            continue
        m = max(agg[j]) / 1e3
        print("| %s | %.1f | %d | %.1f× |" % (name, m, LET_US[name], LET_US[name] / m))
PY
}

main() {
    need_root
    local gov="/sys/devices/system/cpu/cpu${CPU}/cpufreq/scaling_governor"
    [ -w "$gov" ] && { echo performance >"$gov"; echo "governor(cpu$CPU)=performance"; }
    echo "实测频率(cpu$CPU)=$(cat "/sys/devices/system/cpu/cpu${CPU}/cpufreq/scaling_cur_freq" 2>/dev/null || echo n/a)"

    build_arm legacy -DMT_LEGACY_PRIO
    build_arm rm

    echo
    echo "=== 预热（${IDLE}s 空闲，等干扰沉下去）==="
    sleep "$IDLE"

    for tag in legacy rm; do
        for i in $(seq 1 "$RUNS"); do
            echo "=== [$tag] run $i/$RUNS（${DUR}s, cpu$CPU, chrt -f $UPRIO）==="
            run_arm "$tag" "$i"
        done
    done

    echo
    analyze | tee "$OUT/summary.md"
    echo
    echo "→ $OUT/summary.md"
}

main "$@"
