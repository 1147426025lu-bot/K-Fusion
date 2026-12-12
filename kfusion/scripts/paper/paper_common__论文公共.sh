#!/bin/bash
# ============================================================================
# paper_common__论文公共.sh — 论文实验共享函数
# ============================================================================
paper_root() {
    cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd
}

paper_results_dir() {
    local sub="${1:-paper}"
    local d
    d="$(paper_root)/results/paper"
    mkdir -p "$d/$sub"
    echo "$d/$sub"
}

paper_csv_header() {
    local f="$1"
    if [ ! -f "$f" ]; then
        echo "run_id,timestamp,baseline,measure_kind,isolation,run_idx,duration_min,abs_max_ns,min_ns,max_ns,cycles,spike_resync,exit_code,raw_log,notes" >"$f"
    fi
}

paper_parse_abs_max() {
    local log="$1"
    local abs_max min_ns max_ns cycles resync
    abs_max=$(grep -E 'BaselineSummary:|FusedSummary:|TimedCSummary:|MtSummary:|Max:' "$log" 2>/dev/null | tail -1 | sed -n 's/.*abs_max_ns=\([0-9]*\).*/\1/p')
    if [ -z "$abs_max" ]; then
        abs_max=$(grep -E 'Max:' "$log" 2>/dev/null | tail -1 | sed -n 's/.*Max:[[:space:]]*\([0-9]*\).*/\1/p')
    fi
    if [ -z "$abs_max" ]; then
        local max_us
        max_us=$(grep -E '# Max Latencies:' "$log" 2>/dev/null | tail -1 | awk '{print $NF}' | sed 's/^0*//')
        if [ -n "$max_us" ] && [ "$max_us" -gt 0 ] 2>/dev/null; then
            abs_max=$((max_us * 1000))
        fi
    fi
    # min/max 一定要单独取：MtSummary/FusedSummary 同一行里三个量都有，
    # 但 abs_max 一旦取到，旧逻辑就不再填 min_ns/max_ns → CSV 里两列空着。
    min_ns=$(grep -E 'FusedSummary:|BaselineSummary:|TimedCSummary:|MtSummary:' "$log" 2>/dev/null | tail -1 | sed -n 's/.*min_ns=\(-[0-9]*\).*/\1/p')
    max_ns=$(grep -E 'FusedSummary:|BaselineSummary:|TimedCSummary:|MtSummary:' "$log" 2>/dev/null | tail -1 | sed -n 's/.*max_ns=\([0-9]*\).*/\1/p')
    if [ -z "$abs_max" ]; then
        if [ -n "$min_ns" ] && [ -n "$max_ns" ]; then
            abs_max=$max_ns
            if [ "${min_ns#-}" -gt "$abs_max" ] 2>/dev/null; then
                abs_max="${min_ns#-}"
            fi
        fi
    fi
    cycles=$(grep -E 'cycles=' "$log" 2>/dev/null | tail -1 | sed -n 's/.*cycles=\([0-9]*\).*/\1/p')
    if [ -z "$cycles" ]; then
        cycles=$(grep -E 'TimedCSummary:' "$log" 2>/dev/null | tail -1 | sed -n 's/.*cycles=\([0-9]*\).*/\1/p')
    fi
    resync=$(grep -oE 'spike_resync=[0-9]+' "$log" 2>/dev/null | tail -1 | sed 's/spike_resync=//' || true)
    echo "${abs_max:-}|${min_ns:-}|${max_ns:-}|${cycles:-0}|${resync:-0}"
}

paper_append_csv() {
    local csv="$1" run_id="$2" baseline="$3" kind="$4" iso="$5" idx="$6" mins="$7"
    local log="$8" rc="$9" notes="${10:-}"
    local parsed abs_max min_ns max_ns cycles resync
    IFS='|' read -r abs_max min_ns max_ns cycles resync <<< "$(paper_parse_abs_max "$log")"
    # 列序必须与 paper_csv_header 一致：run_id(=STAMP) 在前，wall-clock 在后。
    # 2026-12-06 前的旧写法先把 date 写进第 1 列，导致表头与数据整体错位一列；
    # 那批 CSV 已归档为 paper_multitask_merged_20261206_1537.csv。
    echo "${run_id},$(date -Iseconds),${baseline},${kind},${iso},${idx},${mins},${abs_max:-},${min_ns:-},${max_ns:-},${cycles:-},${resync:-},${rc},${log},${notes}" >>"$csv"
}

paper_env_setup() {
    local kind="${1:-soak}"
    # 第二个参数可覆盖 PRE_IDLE_SEC：profile 会把 PRE_IDLE_SEC 定成 90，
    # 多 cell 矩阵里每格白等 90 s（30 格 ≈ 45 min）。tier 档只有 5 档、干扰源
    # 本身已把核打满，10–15 s 足够稳定。
    local idle_override="${2:-}"
    local _saved_script_dir="${SCRIPT_DIR:-}"
    local deploy
    deploy="$(dirname "${BASH_SOURCE[0]}")/../deploy"
    if [ "$kind" = "stress" ]; then
        export PLC_PROFILE="$deploy/profiles/profile_stress_l2__背景加压.env.sh"
        export MEASURE_KIND=stress
    else
        export PLC_PROFILE="$deploy/profiles/profile_soak_l2_best__安静浸泡.env.sh"
        export MEASURE_KIND=soak
    fi
    # shellcheck source=../deploy/env_setup__测量环境.sh
    source "$deploy/env_setup__测量环境.sh"
    [ -n "$_saved_script_dir" ] && SCRIPT_DIR="$_saved_script_dir"
    env_setup_host >/dev/null 2>&1 || true
    env_mark_setup_done
    env_pre_measure_idle "${idle_override:-${PRE_IDLE_SEC:-60}}"
}

paper_env_teardown() {
    local deploy
    deploy="$(dirname "${BASH_SOURCE[0]}")/../deploy"
    # shellcheck source=../deploy/env_setup__测量环境.sh
    source "$deploy/env_setup__测量环境.sh"
    env_teardown_host
}

paper_stress_start() {
    [ "${STRESS_LOAD_ENABLE:-0}" = "1" ] || return 0
    bash "$(dirname "${BASH_SOURCE[0]}")/../tune/rt_background_load__背景加压.sh" start
}

paper_stress_stop() {
    bash "$(dirname "${BASH_SOURCE[0]}")/../tune/rt_background_load__背景加压.sh" stop 2>/dev/null || true
}
