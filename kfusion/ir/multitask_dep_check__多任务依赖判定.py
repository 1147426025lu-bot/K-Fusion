#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""multitask_dep_check__多任务依赖判定.py — 按绝对释放时刻判定每条数据边的数据年龄

为什么要它
----------
`mt_let_jobs[]` 只说"谁什么时候跑"，不说"谁读谁写的变量"。任务之间靠
pthread_mutex + 全局变量拿最新值，代码隐含假定 lag=0（同拍可见）。但

    pid 每 20 ms 才更新 g_alarm_active，watchdog 每 5 ms 读一次

中间三拍必然重复读同一版本。把"读到 15 ms 前的值"当成"最新值"，看门狗
告警响应的隐含假设就不成立。

本脚本做两件事：
  1. **算出**每条跨任务边的实际数据年龄（不是拍数，拍数依赖消费者周期，
     换个周期语义就变了；µs 是绝对量）；
  2. **比对**实现里声明的 `mt_dep_edges[].max_age_ns` 与算出来的名义值。
     不等就非 0 退出——改 period/phase/let 却忘了改声明，会被这里拦下。

真值来源
--------
直接解析 `plc_multitask_scheduler__调度器.c` 里的 `mt_let_jobs[]`、
`mt_job_io[]`、`mt_dep_edges[]`。**不另抄一份 job 表**：以前手抄的快照
会跟代码漂移，2026-12-12 那次 20 ms / 15 ms 之争就是抄错算错造成的。

判据（与 mt_dep_check_config() 里的 C 实现同一算法）
---------------------------------------------------
消费者第 k 拍 release 于 t_c = phase_c + k·P_c；
能读到的最新版本 commit 于 t_p + let_p <= t_c，其中 t_p = phase_p + m·P_p；
    age = t_c - (t_p + let_p)
取各拍最坏值。age >= P_c ⇒ 本拍读的是上一拍之前的数据（prev_period）；
age < P_c ⇒ 同拍数据（same_period）。

注意：这里算的是**名义**年龄（不超期、无抖动）。超期由运行时
let_overruns 单独计；抖动由逐拍 trace 的 late/exec 分位看。

用法
----
    python3 multitask_dep_check__多任务依赖判定.py
    python3 multitask_dep_check__多任务依赖判定.py --json out.json
    python3 multitask_dep_check__多任务依赖判定.py --src ../examples/.../x.c
    python3 multitask_dep_check__多任务依赖判定.py --horizon 16

退出码：0 = 全部边已声明且年龄与声明一致、FP 符合 RM；1 = 有偏差；2 = 解析失败。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_SRC = os.path.join(
    HERE, "..", "examples", "plc_multitask__多任务示例",
    "plc_multitask_scheduler__调度器.c")
# M1b 起两张表由编译器抽取生成，调度器里只剩 #include
DEFAULT_HDR = os.path.join(
    HERE, "..", "examples", "plc_multitask__多任务示例",
    "mt_contract_generated__任务契约自动生成.h")

LOOP_MS = 1  # 与 plc_multitask__多任务.h 的 MT_LOOP_MS 一致


class ParseError(Exception):
    pass


def _block(text: str, marker: str) -> str:
    """取 `marker ... = {` 之后到配对的 `};` 之间的文本。"""
    i = text.find(marker)
    if i < 0:
        raise ParseError("找不到 %r" % marker)
    j = text.find("{", i)
    depth = 0
    k = j
    while k < len(text):
        if text[k] == "{":
            depth += 1
        elif text[k] == "}":
            depth -= 1
            if depth == 0:
                return text[j + 1:k]
        k += 1
    raise ParseError("%r 的大括号未闭合" % marker)


def _eval_ns(expr: str) -> int:
    """把 MT_MS_TO_NS(...) / 整数常量表达式求值成 ns。"""
    expr = expr.strip().rstrip(",")
    m = re.fullmatch(r"MT_MS_TO_NS\((.*)\)", expr, re.S)
    if m:
        inner = m.group(1).replace("MT_LOOP_MS", str(LOOP_MS))
        if not re.fullmatch(r"[0-9+\-*/ ()]+", inner):
            raise ParseError("无法求值的 ns 表达式：%s" % expr)
        return int(eval(inner, {"__builtins__": {}}, {})) * 1_000_000
    if re.fullmatch(r"[0-9ULLul]+", expr):
        return int(re.sub(r"[^0-9]", "", expr))
    raise ParseError("无法求值的 ns 表达式：%s" % expr)


def _strip_prio_branch(text: str, legacy: bool) -> str:
    """调度器里 prio 有两套值（#ifdef MT_LEGACY_PRIO / #else），只留要判的那支。"""
    m = re.search(r"#ifdef\s+MT_LEGACY_PRIO(.*?)#else(.*?)#endif", text, re.S)
    if not m:
        return text
    keep = m.group(1) if legacy else m.group(2)
    return text[:m.start()] + keep + text[m.end():]


def _parse_prio_macros(text: str):
    return {k: int(v) for k, v in
            re.findall(r"#define\s+(MT_PRIO_\w+)\s+(\d+)", text)}


def parse_jobs(text: str):
    body = _block(text, "mt_let_jobs[MT_LET_JOB_COUNT]")
    macros = _parse_prio_macros(text)
    jobs = []
    for chunk in re.split(r"\},\s*\{|\},?\s*$", body):
        if ".name" not in chunk:
            continue
        def field(name):
            m = re.search(r"\.%s\s*=\s*([^,\n]+)" % name, chunk)
            return m.group(1).strip() if m else None

        name = field("name")
        if not name:
            continue
        raw_prio = field("prio") or "0"
        if raw_prio in macros:
            prio = macros[raw_prio]
        else:
            prio = int(re.sub(r"[^0-9]", "", raw_prio) or 0)
        jobs.append(dict(
            name=name.strip('"'),
            period=_eval_ns(field("period_ns")) / 1000.0,
            phase=_eval_ns(field("phase_ns")) / 1000.0,
            let_us=_eval_ns(field("let_ns")) / 1000.0,
            prio=prio,
            flags=field("flags") or "0",
        ))
    if not jobs:
        raise ParseError("mt_let_jobs[] 解析出 0 个作业")
    return jobs


def _str_list(raw: str):
    return [s for s in re.findall(r'"([^"]+)"', raw)]


def _match_brace(text: str, start: int) -> int:
    """从 text[start] == '{' 起找配对的 '}'，返回其下标。"""
    depth = 0
    for k in range(start, len(text)):
        if text[k] == "{":
            depth += 1
        elif text[k] == "}":
            depth -= 1
            if depth == 0:
                return k
    raise ParseError("大括号未闭合")


def parse_io(text: str):
    body = _block(text, "mt_job_io[MT_LET_JOB_COUNT]")
    out = {}
    for m in re.finditer(r"\[\s*(\d+)\s*\]\s*=\s*\{", body):
        idx = int(m.group(1))
        open_at = body.index("{", m.end() - 1)
        close_at = _match_brace(body, open_at)
        chunk = body[open_at + 1:close_at]
        nm = re.search(r'\.name\s*=\s*"([^"]+)"', chunk)
        rd = re.search(r"\.reads\s*=\s*\{(.*?)\}", chunk, re.S)
        wr = re.search(r"\.writes\s*=\s*\{(.*?)\}", chunk, re.S)
        if not nm:
            continue
        out[idx] = dict(name=nm.group(1),
                        reads=_str_list(rd.group(1)) if rd else [],
                        writes=_str_list(wr.group(1)) if wr else [])
    if not out:
        raise ParseError("mt_job_io[] 解析出 0 条")
    return out


def parse_edges(text: str):
    body = _block(text, "mt_dep_edges[]")
    out = []
    for m in re.finditer(r"\{([^{}]*\.var\s*=[^{}]*)\}", body, re.S):
        chunk = m.group(1)
        def f(n):
            mm = re.search(r'\.%s\s*=\s*"([^"]*)"' % n, chunk)
            return mm.group(1) if mm else None
        age = re.search(r"\.max_age_ns\s*=\s*([0-9ULLul]+)", chunk)
        if not f("var") or not age:
            continue
        out.append(dict(var=f("var"), prod=f("prod"), cons=f("cons"),
                        max_age_ns=int(re.sub(r"[^0-9]", "", age.group(1)))))
    return out


def edges_from_io(jobs, io):
    """由 reads/writes 反推跨任务边（生产者 → 消费者, 变量）。"""
    out = []
    for pi, jp in enumerate(jobs):
        for var in io.get(pi, {}).get("writes", []):
            for ci, jc in enumerate(jobs):
                if ci == pi:
                    continue
                if var in io.get(ci, {}).get("reads", []):
                    out.append((jp, jc, var))
    return out


def age_at(prod, cons, k):
    """消费者第 k 拍能拿到的最新版本的数据年龄（µs）。

    返回 (t_cons, t_commit, age_us)；生产者尚未跑过时 t_commit 为 None。
    """
    t_c = cons["phase"] + k * cons["period"]
    num = t_c - prod["let_us"] - prod["phase"]
    if num < 0:
        return t_c, None, None
    m = int(num // prod["period"])
    t_p = prod["phase"] + m * prod["period"]
    commit = t_p + prod["let_us"]
    if commit > t_c + 1e-9:          # 本拍还没提交 → 只能用上一拍
        m -= 1
        if m < 0:
            return t_c, None, None
        t_p = prod["phase"] + m * prod["period"]
        commit = t_p + prod["let_us"]
    return t_c, commit, t_c - commit


def analyze(jobs, io, horizon):
    rows = []
    for prod, cons, var in edges_from_io(jobs, io):
        ages = []
        for k in range(horizon):
            _, _, a = age_at(prod, cons, k)
            if a is not None:
                ages.append(a)
        if not ages:
            rows.append(dict(var=var, prod=prod["name"], cons=cons["name"],
                             age_max=None, verdict="no_data"))
            continue
        worst = max(ages)
        rows.append(dict(
            var=var, prod=prod["name"], cons=cons["name"],
            age_max=worst, age_min=min(ages),
            cons_period=cons["period"],
            stale_periods=worst / cons["period"],
            verdict="same_period" if worst < cons["period"] else "prev_period",
        ))
    return rows


def check_fp(jobs):
    """固定优先级是否 rate-monotonic：周期越短 prio 越高。"""
    order = sorted(jobs, key=lambda j: j["period"])
    return [(a["name"], a["period"], a["prio"], b["name"], b["period"], b["prio"])
            for a, b in zip(order, order[1:]) if a["prio"] <= b["prio"]]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", default=DEFAULT_SRC, help="调度器源码路径（取 mt_let_jobs）")
    ap.add_argument("--hdr", default=DEFAULT_HDR,
                    help="契约生成头（M1b 起 mt_job_io[]/mt_dep_edges[] 在这里）")
    ap.add_argument("--horizon", type=int, default=16, help="每个消费者看前多少拍")
    ap.add_argument("--legacy", action="store_true",
                    help="按 -DMT_LEGACY_PRIO 那支判（复现 M1a 之前的 FP 顺序）")
    ap.add_argument("--json", help="把结果写成 JSON")
    args = ap.parse_args()

    try:
        with open(args.src, encoding="utf-8") as f:
            text = _strip_prio_branch(f.read(), args.legacy)
        jobs = parse_jobs(text)
        # 表可能还在调度器里（M1a 之前），也可能已移到生成头（M1b 之后）
        try:
            io = parse_io(text)
            declared = parse_edges(text)
            table_src = args.src
        except ParseError:
            with open(args.hdr, encoding="utf-8") as f:
                hdr_text = f.read()
            io = parse_io(hdr_text)
            declared = parse_edges(hdr_text)
            table_src = args.hdr
    except (OSError, ParseError) as e:
        print("解析失败：%s" % e, file=sys.stderr)
        return 2

    rows = analyze(jobs, io, args.horizon)

    # 声明索引
    dmap = {(e["prod"], e["cons"], e["var"]): e for e in declared}

    print("== 数据边判定（按绝对释放时刻，age = t_cons − t_commit）==")
    print("  作业表：%s" % os.path.relpath(args.src))
    print("  依赖表：%s" % os.path.relpath(table_src))
    print("  job 数 %d，跨任务边 %d 条（来自 mt_job_io[] 的 reads/writes）"
          % (len(jobs), len(rows)))
    print()
    hdr = "%-16s %-14s %-12s %10s %8s %10s  %s"
    print(hdr % ("变量", "生产者", "消费者", "最坏 age", "折合拍数",
                 "运行上界", "判定"))
    print("-" * 108)
    bad = 0
    for r in rows:
        if r["verdict"] == "no_data":
            print(hdr % (r["var"], r["prod"], r["cons"], "-", "-", "首拍前无数据"))
            continue
        note = ("same_period ✅" if r["verdict"] == "same_period"
                else "prev_period ⚠")
        # 运行上界：声明的 age 按"let 结束才可见"算，实现是"算完即发布"，
        # 故实测 age 的最坏值 = 声明 + 生产者 let（M1c 的运行时判据取这个上界）
        let_prod = next((j["let_us"] for j in jobs if j["name"] == r["prod"]), 0.0)
        print(hdr % (r["var"], r["prod"], r["cons"],
                     "%.0f µs" % r["age_max"], "%.2f" % r["stale_periods"],
                     "%.0f µs" % (r["age_max"] + let_prod), note))
        key = (r["prod"], r["cons"], r["var"])
        d = dmap.get(key)
        if d is None:
            print("    ⚠ 未在 mt_dep_edges[] 中声明")
            bad += 1
        elif abs(d["max_age_ns"] / 1000.0 - r["age_max"]) > 1.0:
            print("    ⚠ 声明 %.0f µs，实际算出 %.0f µs（改配置忘了改声明）"
                  % (d["max_age_ns"] / 1000.0, r["age_max"]))
            bad += 1

    # 反向：声明了但读写表里没有
    io_keys = {(r["prod"], r["cons"], r["var"]) for r in rows}
    for e in declared:
        if (e["prod"], e["cons"], e["var"]) not in io_keys:
            print("    ⚠ 声明了 %s %s→%s，但读写表里并非这条边"
                  % (e["var"], e["prod"], e["cons"]))
            bad += 1

    print()
    print("== 固定优先级 vs rate-monotonic ==")
    fpbad = check_fp(jobs)
    if not fpbad:
        print("  ✅ 周期越短优先级越高：" + " > ".join(
            "%s(%gµs)" % (j["name"], j["period"])
            for j in sorted(jobs, key=lambda x: -x["prio"])))
    else:
        for a, pa, apri, b, pb, bpri in fpbad:
            print("  ⚠ %s(P=%.0fµs,prio=%d) 优先级不高于 %s(P=%.0fµs,prio=%d) → 违反 RM"
                  % (a, pa, apri, b, pb, bpri))
        bad += len(fpbad)

    print()
    print("== 说明 ==")
    print("  · 「运行上界」= age + 生产者 let：声明按 LET 提交语义（let 结束才可见），")
    print("    实现是算完即发布，所以实测 age 的最坏值是上界那一列；")
    print("    运行时 mt_cell_observe() 用它判 over（超了=生产者晚提交/丢拍）。")
    print("  · age 是**名义**值（不超期、无抖动）；超期看 let_overruns，")
    print("    抖动看逐拍 trace 的 late/exec 分位。")
    print("  · 本脚本不判可调度性：LET 下 let_ns 是提交期限而非执行时间，")
    print("    Σ(let/T) 不是 C/T，不能当利用率用。")
    print("  · prev_period 不是 bug——是配置的必然结果。判据要求它**被声明**，")
    print("    而不是被当成 same_period 用。")

    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump(dict(src=args.src, jobs=jobs, edges=rows,
                           declared=declared, fp_violations=fpbad),
                      f, ensure_ascii=False, indent=2)
        print("\n→ 已写 %s" % args.json)

    if bad:
        print("\n结果：%d 处与声明不符" % bad)
        return 1
    print("\n结果：%d 条边全部已声明，年龄与声明一致，RM 顺序成立" % len(rows))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
