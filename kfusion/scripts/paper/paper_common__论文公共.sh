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

# 批次产物指纹（2026-12-13 加）。
# 为什么必须进 CSV：§5.15 审计两批多任务数据时，只能靠"每批单一 run_id + .ko 里有三个
# fail-loud 特征 + 用当时源码复建得同一字节数"反推"跑的是哪份代码"。那套推理能救一次
# 数据，但每批都要重做，而且永远无法排除"两个版本字节数恰好相同"。把 `.ko` 的 sha256
# 与字节数写进每一行，审计就退化成一次比对：同批次内 sha 必须唯一且等于源码构建的 sha。
#
# 列只在 fused 臂上有值。userspace 臂没有 `.ko`，两列留空——**空不是"未知"，
# 是"不适用"**，别把空当 0，也别拿它去比大小。
paper_sha256_file() {
    local f="$1" h=""
    [ -f "$f" ] || return 1
    if command -v sha256sum >/dev/null 2>&1; then
        h="$(sha256sum "$f" 2>/dev/null | awk '{print $1}')"
        # GNU coreutils 在文件名含反斜杠/换行时给**整行**加前缀 `\`，于是 $1 成了
        # "\<hash>"（Windows 路径常见）。不去掉就会往 CSV 里写 65 个字符的"sha"。
        h="${h#\\}"
    elif command -v openssl >/dev/null 2>&1; then
        h="$(openssl dgst -sha256 "$f" 2>/dev/null | sed 's/.*=[[:space:]]*//')"
    fi
    # 只认 64 位小写十六进制。宁可返回失败让调用方喊出来，也不要写一个"看起来像
    # sha"的串——那会让审计以为指纹存在。
    case "$h" in *[!0-9a-f]*) h="" ;; esac
    [ "${#h}" -eq 64 ] || h=""
    [ -n "$h" ] || return 1
    printf '%s\n' "$h"
}

paper_csv_header() {
    local f="$1" hdr=""
    if [ ! -f "$f" ]; then
        echo "run_id,timestamp,baseline,measure_kind,isolation,run_idx,duration_min,abs_max_ns,min_ns,max_ns,cycles,spike_resync,exit_code,raw_log,notes,ko_sha256,ko_size" >"$f"
        return 0
    fi
    # 表头判定用 shell 内置读，不用 `head | grep -q`：pipefail 下 grep 提前退出会让
    # head 吃 SIGPIPE，整条管道返回非 0 → "有列"被误判成"没列"，指纹静默消失。
    IFS= read -r hdr <"$f" || true
    case "$hdr" in
        *ko_sha256*) : ;;
        *)
            # 旧表头（2026-12-13 之前）没有这两列。往旧文件里补列会让按位置读的脚本整体错位，
            # 所以宁可不写指纹，也要把"这一批没有指纹"喊出来。
            echo "⚠️ $(basename "$f") 是旧表头（无 ko_sha256/ko_size 列）；本批指纹不会写入。" >&2
            echo "   要留指纹：先跑 csv_fp_migrate__补指纹列.py --apply \"$f\"，或换文件（MT_CSV=<新路径>）。" >&2
            ;;
    esac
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
    local log="$8" rc="$9" notes="${10:-}" ko_file="${11:-}"
    local parsed abs_max min_ns max_ns cycles resync
    IFS='|' read -r abs_max min_ns max_ns cycles resync <<< "$(paper_parse_abs_max "$log")"
    # 列序必须与 paper_csv_header 一致：run_id(=STAMP) 在前，wall-clock 在后。
    # 2026-12-06 前的旧写法先把 date 写进第 1 列，导致表头与数据整体错位一列；
    # 那批 CSV 已归档为 paper_multitask_merged_20261206_1537.csv。
    local row
    row="${run_id},$(date -Iseconds),${baseline},${kind},${iso},${idx},${mins},${abs_max:-},${min_ns:-},${max_ns:-},${cycles:-},${resync:-},${rc},${log},${notes}"

    # 指纹列：只有表头带 ko_sha256 才写（旧表头补列会让按位置读的脚本错位）。
    # 每格现算，不缓存——中途被重建的 .ko 会在同一批次里留下两个 sha，这正是要抓的。
    local hdr=""
    if [ -s "$csv" ]; then
        IFS= read -r hdr <"$csv" || true
    fi
    case "$hdr" in
        *ko_sha256*)
            local ko_sha="" ko_size=""
            if [ -n "${ko_file:-}" ] && [ -f "$ko_file" ]; then
                ko_sha="$(paper_sha256_file "$ko_file" || true)"
                ko_size="$(stat -c %s "$ko_file" 2>/dev/null || true)"
                if [ -z "$ko_sha" ] || [ -z "$ko_size" ]; then
                    echo "⚠️ 取 $ko_file 指纹失败（sha='$ko_sha' size='$ko_size'）；该行指纹留空，请不要当'不适用'" >&2
                fi
            fi
            row="${row},${ko_sha},${ko_size}"
            ;;
    esac
    echo "$row" >>"$csv"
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
