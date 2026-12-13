#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""mt_contract__任务契约抽取.py — 从 C 源抽出多任务 io 表与数据边（M1b）

为什么要有这个脚本
------------------
M1a 把跨任务依赖写成了两张手写表（mt_job_io[] 与 mt_dep_edges[]），并让运行时在
setup 阶段 fail-closed 复核。但"手写"本身就是漂移源：

  · 任务函数里多读一个全局，没人记得去表里加 → 漏登
  · 参数（period/phase/let）改了，max_age 忘了同步 → 自检虽然会拒，但人要回去改
  · 两张表与代码三处描述同一件事

本脚本把"代码事实"那一半自动化：从任务函数体静态分析出读/写集合，再自动配对成边、
按 period/phase/let 算出名义最坏 age。人只保留"设计决策"那一半（时序参数与函数指针，
这两者无法从代码推断）。

抽取规则（不可协商，改规则要重跑整条验收链）
--------------------------------------------
R1 变量域：只统计在任务集 .c 顶层定义、**非 static** 的全局变量。static 变量
   （g_sensors / g_pid_integral / Kp ...）是单个编译单元私有，不是跨任务数据。
R2 读写判定：按"简单语句"判断，先看赋值目标再看其余出现位置。
     NAME = ...          写（右侧若含 NAME 则为读+写）
     NAME++/--/op=       读+写
     &NAME（锁实参）      忽略
   其余出现             读
R3 调用闭包：从 job 的 wrap 函数出发，递归进入本文件与任务集里被调用的函数。
R4 记账白名单：g_mt_tick / g_mt_task_runs 是运行时计数，不构成任务间数据边，
   不进 io 表（否则 supervisor→所有人 会出现一堆假边）。
R5 边推导：同一变量有多于一个写者 → 直接报错（当前模型不支持多写者仲裁，
   fail-closed 而不是猜一个）。
R6 max_age：与 multitask_dep_check__多任务依赖判定.py、C 端 mt_dep_nominal_age_us()
   同一算法（消费者前 16 拍取 age 最大），三份独立实现互校。

用法
----
    python3 ir/mt_contract__任务契约抽取.py                  # 打印契约
    python3 ir/mt_contract__任务契约抽取.py --check          # 与手写表比对，差异 → 退出码 1
    python3 ir/mt_contract__任务契约抽取.py --emit-header F  # 生成 C 头（替换手写表）
    python3 ir/mt_contract__任务契约抽取.py --json F         # 机器可读
"""

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
EX = HERE.parent / "examples" / "plc_multitask__多任务示例"
DEFAULT_SCHED = EX / "plc_multitask_scheduler__调度器.c"
DEFAULT_TASKS = EX / "plc_multitask_tasks__任务集.c"
DEFAULT_MAIN = EX / "plc_multitask_demo__主程序.c"

# R4：运行时记账，不是任务间数据（时钟与运行计数：读者只用来打日志/扰动，
# 不依赖其"版本"，晚读一拍不影响任何判据）
ACCOUNTING = {"g_mt_tick", "g_mt_task_runs"}
# 运行时结构体本身不是数据边
NON_DATA = {"g_mt_let", "g_mt_period", "shutdown"}

HORIZON = 16  # 与 C 端 mt_dep_nominal_age_us 的 k<16 一致


class ParseError(RuntimeError):
    pass


# --------------------------------------------------------------------------
# 词法与结构
# --------------------------------------------------------------------------
def strip_comments(text):
    """去掉 /* */ 与 // 注释，保持字符数不变（便于定位）。"""
    out = list(text)
    i, n = 0, len(text)
    while i < n:
        if text[i] == "/" and i + 1 < n and text[i + 1] == "*":
            j = text.find("*/", i + 2)
            if j < 0:
                raise ParseError("块注释未闭合")
            for k in range(i, j + 2):
                if out[k] != "\n":
                    out[k] = " "
            i = j + 2
        elif text[i] == "/" and i + 1 < n and text[i + 1] == "/":
            j = text.find("\n", i)
            if j < 0:
                j = n
            for k in range(i, j):
                out[k] = " "
            i = j
        else:
            i += 1
    return "".join(out)


def match_brace(text, pos):
    """text[pos] == '{'，返回匹配的 '}' 下标。"""
    depth = 0
    for i in range(pos, len(text)):
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                return i
    raise ParseError("大括号未闭合（pos=%d）" % pos)


FUNC_RE = re.compile(
    r"(?m)^[ \t]*(?:static\s+)?(?:inline\s+)?(?:const\s+)?"
    r"[A-Za-z_][\w \t\*]*?\b([A-Za-z_]\w*)\s*\([^;{}]*\)\s*\{"
)


def parse_c(text):
    """返回 (functions: name -> body, globals: name -> {'static':bool})。

    先把函数体挖空再做变量声明解析，避免把函数内的局部变量当全局。
    """
    text = strip_comments(text)
    # 预处理行不是声明（#define MT_SETTLE 1000000ULL 里的 ULL 会被当成标识符）
    text = re.sub(r"(?m)^[ \t]*#.*$", lambda m: " " * len(m.group(0)), text)
    funcs = {}
    blanks = text
    for m in FUNC_RE.finditer(text):
        name = m.group(1)
        bpos = text.index("{", m.end() - 1)
        epos = match_brace(text, bpos)
        if name in funcs:
            raise ParseError("函数 %s 重复定义" % name)
        funcs[name] = text[bpos + 1:epos]
        blanks = blanks[:bpos] + " " * (epos - bpos + 1) + blanks[epos + 1:]

    # struct/union/enum 定义块里的是字段，不是全局变量
    while True:
        m = re.search(r"\b(?:struct|union|enum)\s*[A-Za-z_]\w*\s*\{", blanks)
        if not m:
            break
        bpos = blanks.index("{", m.end() - 1)
        epos = match_brace(blanks, bpos)
        blanks = blanks[:m.start()] + " " * (epos - m.start() + 1) + blanks[epos + 1:]

    globals_ = {}
    for stmt in split_statements(blanks):
        s = stmt.strip()
        if not s or "(" in s.split("=")[0]:
            continue
        # 类型与名字之间必须有空白：否则 "NULL" 会被拆成 类型 N + 名字 ULL
        m = re.match(
            r"^(static\s+)?(?:const\s+)?[A-Za-z_]\w*(?:[\w \t\*]*?)\s+\**\s*"
            r"([A-Za-z_]\w*)\s*(?:\[[^\]]*\])?\s*(?:=|;|$)", s)
        if not m:
            continue
        name = m.group(2)
        if name in ("typedef", "struct", "union", "enum", "return"):
            continue
        globals_[name] = {"static": bool(m.group(1))}
    return funcs, globals_


def split_statements(body):
    """按顶层 ';' 与 '{}' 切简单语句；'()' 内的 ';'（for 头）不切。"""
    out, cur, paren = [], [], 0
    for ch in body:
        if ch == "(":
            paren += 1
        elif ch == ")":
            paren = max(0, paren - 1)
        if paren == 0 and ch in "{};":
            out.append("".join(cur))
            cur = []
            continue
        cur.append(ch)
    out.append("".join(cur))
    return [s for s in out if s.strip()]


ASSIGN_RE = re.compile(r"(?<![\w.>])([A-Za-z_]\w*)\s*=(?!=)")
OPASSIGN_RE = re.compile(r"(?<![\w.>])([A-Za-z_]\w*)\s*(?:\+=|-=|\*=|/=|%=|&=|\|=|\^=|<<=|>>=)")
INCDEC_RE = re.compile(r"(?<![\w.>])([A-Za-z_]\w*)\s*(?:\+\+|--)|(?:\+\+|--)\s*([A-Za-z_]\w*)")
ADDR_RE = re.compile(r"&\s*([A-Za-z_]\w*)")
CALL_RE = re.compile(r"(?<![\w.])([A-Za-z_]\w*)\s*\(")
KEYWORDS = {"if", "while", "for", "switch", "return", "sizeof", "do", "else", "case"}


# R7：版本化单元的读写由宏表达（M1c）。语义是"第一参数是数据变量"，
# 与普通赋值的区别只在写法，所以在这里显式声明，别让通用标识符扫描猜。
CELL_PUB_RE = re.compile(r"MT_CELL_PUBLISH\s*\(\s*([A-Za-z_]\w*)")
CELL_RD_RE = re.compile(r"MT_CELL_READ\s*\(\s*([A-Za-z_]\w*)")


def scan_access(stmts, universe):
    """返回 (reads, writes)，只保留 universe 里的名字。"""
    reads, writes = set(), set()
    for stmt in stmts:
        # &NAME 传给 pthread_mutex_* → 锁，不算数据
        addr = {m.group(1) for m in ADDR_RE.finditer(stmt)}
        body = ADDR_RE.sub(" ", stmt)

        w = set()
        m = ASSIGN_RE.search(body)
        if m:
            w.add(m.group(1))
            body_after = body[m.end():]
        else:
            body_after = body
        for rx in (OPASSIGN_RE, INCDEC_RE):
            for mm in rx.finditer(stmt):
                w.add(mm.group(1) if mm.group(1) else mm.group(2))

        pub = {m.group(1) for m in CELL_PUB_RE.finditer(stmt)}
        rd = {m.group(1) for m in CELL_RD_RE.finditer(stmt)}
        writes |= {n for n in pub if n in universe}
        reads |= {n for n in rd if n in universe}

        names = set(re.findall(r"(?<![\w.])([A-Za-z_]\w*)", body_after))
        names |= set(re.findall(r"(?<![\w])([A-Za-z_]\w*)\s*\[", body))  # 数组下标表达式里的
        for name in names:
            if name in universe:
                if name in pub:
                    continue      # 宏的第一个参数是写目标，不是读
                if name in w:
                    writes.add(name)
                reads.add(name)
        for name in w:
            if name in universe and name not in addr:
                writes.add(name)
    return reads, writes


def callees(stmt, funcs):
    return {m.group(1) for m in CALL_RE.finditer(stmt)
            if m.group(1) in funcs and m.group(1) not in KEYWORDS}


# --------------------------------------------------------------------------
# 作业表（设计决策，人写）解析
# --------------------------------------------------------------------------
def _ns(expr):
    """把 MT_MS_TO_NS(10) / 0 / MT_LOOP_MS*8/10 这类表达式折成 ns。"""
    e = expr.strip()
    e = e.replace("MT_LOOP_MS", "1")
    m = re.match(r"MT_MS_TO_NS\s*\((.*)\)$", e)
    if m:
        val = _eval_num(m.group(1))
        return int(round(val * 1000000))
    return int(round(_eval_num(e)))


def _eval_num(expr):
    e = expr.strip().rstrip("ULL").rstrip("ul")
    if re.fullmatch(r"[0-9+\-*/() .]+", e):
        return eval(e, {"__builtins__": {}}, {})
    raise ParseError("无法折常量表达式：%r" % expr)


def parse_jobs(text):
    text = strip_comments(text)
    m = re.search(r"mt_let_jobs\[[^\]]*\]\s*=\s*\{", text)
    if not m:
        raise ParseError("找不到 mt_let_jobs[] 定义")
    bpos = text.index("{", m.end() - 1)
    body = text[bpos + 1:match_brace(text, bpos)]
    jobs = []
    for chunk in re.split(r"\},\s*\{", body):
        if ".name" not in chunk:
            continue
        def f(k):
            mm = re.search(r"\.%s\s*=\s*([^,\n]+)" % k, chunk)
            return mm.group(1).strip() if mm else None
        name = f("name").strip('"')
        jobs.append(dict(
            name=name,
            fn=re.sub(r"[^A-Za-z0-9_]", "", f("fn") or ""),
            period_us=round(_ns(f("period_ns")) / 1000.0, 3),
            phase_us=round(_ns(f("phase_ns")) / 1000.0, 3),
            let_us=round(_ns(f("let_ns")) / 1000.0, 3),
        ))
    if not jobs:
        raise ParseError("mt_let_jobs[] 解析出 0 个作业")
    return jobs


# --------------------------------------------------------------------------
# 契约推导
# --------------------------------------------------------------------------
def nominal_age_us(prod, cons):
    """与 C 端 mt_dep_nominal_age_us() 同一算法（ns 精度算，µs 返回）。"""
    worst = 0
    for k in range(HORIZON):
        t_c = cons["phase_us"] + k * cons["period_us"]
        num = t_c - prod["let_us"] - prod["phase_us"]
        if num < 0:
            continue
        m = int(num // prod["period_us"])
        t_p = prod["phase_us"] + m * prod["period_us"]
        commit = t_p + prod["let_us"]
        if commit > t_c:
            continue
        age = t_c - commit
        if age > worst:
            worst = age
    return round(worst, 3)


def build_contract(sched_text, tasks_text, main_text=""):
    sched_funcs, sched_globs = parse_c(sched_text)
    task_funcs, task_globs = parse_c(tasks_text)
    main_funcs, main_globs = parse_c(main_text) if main_text else ({}, {})
    funcs = {}
    funcs.update(task_funcs)
    funcs.update(sched_funcs)
    funcs.update(main_funcs)
    globs = {}
    globs.update(task_globs)
    globs.update(sched_globs)
    globs.update(main_globs)

    # 锁按后缀识别（g_state_lock 等）；static 是单编译单元私有，不是跨任务数据
    universe = {n for n, g in globs.items()
                if not g["static"] and n not in ACCOUNTING and n not in NON_DATA
                and not n.endswith("_lock")}
    if not universe:
        raise ParseError("没有可用的跨任务全局变量")

    jobs = parse_jobs(sched_text)
    per_job = {}
    for job in jobs:
        wrap = job["fn"]
        if wrap not in funcs:
            raise ParseError("job %s 的执行函数 %s 找不到" % (job["name"], wrap))
        seen, stack = set(), [wrap]
        reads, writes = set(), set()
        while stack:
            fn = stack.pop()
            if fn in seen or fn not in funcs:
                continue
            seen.add(fn)
            stmts = split_statements(funcs[fn])
            r_, w_ = scan_access(stmts, universe)
            reads |= r_
            writes |= w_
            for st in stmts:
                stack.extend(callees(st, funcs))
        # R2b：本 job 自己写的变量不算"跨任务读"（g_alarm_edges++ 不是依赖别人）
        per_job[job["name"]] = dict(reads=sorted(reads - writes),
                                    writes=sorted(writes))

    # R5：唯一写者
    writers = {}
    for name, io in per_job.items():
        for v in io["writes"]:
            writers.setdefault(v, []).append(name)

    edges = []
    for var in sorted(writers):
        prods = writers[var]
        if len(prods) > 1:
            raise ParseError("变量 %s 有多个写者 %s —— 当前模型不支持多写者仲裁"
                             % (var, prods))
        prod = prods[0]
        pj = next(j for j in jobs if j["name"] == prod)
        for name, io in per_job.items():
            if name == prod or var not in io["reads"]:
                continue
            cj = next(j for j in jobs if j["name"] == name)
            age = nominal_age_us(pj, cj)
            edges.append(dict(
                var=var, prod=prod, cons=name, max_age_ns=int(round(age * 1000)),
                mode="prev_period" if age >= cj["period_us"] else "same_period",
            ))
    edges.sort(key=lambda e: (e["var"], e["prod"], e["cons"]))
    return dict(jobs=jobs, io=per_job, edges=edges,
                universe=sorted(universe), accounting=sorted(ACCOUNTING))


# --------------------------------------------------------------------------
# 与手写表比对 / 生成 C 头
# --------------------------------------------------------------------------
def parse_hand_io(text):
    text = strip_comments(text)
    m = re.search(r"mt_job_io\[[^\]]*\]\s*=\s*\{", text)
    if not m:
        return {}
    bpos = text.index("{", m.end() - 1)
    body = text[bpos + 1:match_brace(text, bpos)]
    out = {}
    for mm in re.finditer(r"\.name\s*=\s*\"([^\"]+)\".*?"
                          r"\.reads\s*=\s*\{([^}]*)\}.*?"
                          r"\.writes\s*=\s*\{([^}]*)\}", body, re.S):
        name = mm.group(1)
        def lst(s):
            return sorted(x for x in re.findall(r"\"([^\"]+)\"", s))
        out[name] = dict(reads=lst(mm.group(2)), writes=lst(mm.group(3)))
    return out


def parse_hand_edges(text):
    text = strip_comments(text)
    out = []
    for mm in re.finditer(r"\.var\s*=\s*\"([^\"]+)\".*?\.prod\s*=\s*\"([^\"]+)\".*?"
                          r"\.cons\s*=\s*\"([^\"]+)\".*?\.max_age_ns\s*=\s*([0-9ULL]+)", text, re.S):
        out.append(dict(var=mm.group(1), prod=mm.group(2), cons=mm.group(3),
                        max_age_ns=int(re.sub(r"[^0-9]", "", mm.group(4)))))
    return out


def check_against_hand(contract, table_text, label="手写表"):
    """把抽取结果与一份既有表（生成头或 M1a 手写表）逐项比对。"""
    hand_io = parse_hand_io(table_text)
    hand_edges = parse_hand_edges(table_text)
    problems = []

    for name, io in contract["io"].items():
        h = hand_io.get(name)
        if h is None:
            problems.append("io: 手写表缺 job %s" % name)
            continue
        if io["reads"] != h["reads"]:
            problems.append("io: %s.reads 抽取=%s 手写=%s" % (name, io["reads"], h["reads"]))
        if io["writes"] != h["writes"]:
            problems.append("io: %s.writes 抽取=%s 手写=%s" % (name, io["writes"], h["writes"]))
    for name in hand_io:
        if name not in contract["io"]:
            problems.append("io: 手写表多出 job %s" % name)

    g = {(e["var"], e["prod"], e["cons"]): e for e in contract["edges"]}
    h = {(e["var"], e["prod"], e["cons"]): e for e in hand_edges}
    for k in sorted(set(g) | set(h)):
        if k not in h:
            problems.append("edge: 抽取多出 %s" % (k,))
        elif k not in g:
            problems.append("edge: 手写多出 %s" % (k,))
        elif g[k]["max_age_ns"] != h[k]["max_age_ns"]:
            problems.append("edge: %s age 抽取=%d 手写=%d"
                            % (k, g[k]["max_age_ns"], h[k]["max_age_ns"]))
    return problems


def emit_header(contract, sched_src, tasks_src, main_src, path):
    blob = Path(sched_src).read_bytes() + Path(tasks_src).read_bytes()
    if main_src:
        blob += Path(main_src).read_bytes()
    digest = hashlib.sha256(blob).hexdigest()[:16]
    lines = [
        "/* 自动生成，请勿手改。",
        " * 生成器：kfusion/ir/mt_contract__任务契约抽取.py --emit-header",
        " * 输入：调度器.c + 任务集.c + 主程序.c（supervisor 的执行体在主程序里）",
        " * 输入内容 sha256[:16] = %s" % digest,
        " *",
        " * 规则：只统计任务集里**非 static** 的跨文件全局；锁与运行时计数",
        " * （%s）不计；同一变量多写者直接报错。" % ", ".join(contract["accounting"]),
        " * 改任务函数体或时序参数后重新生成，否则 mt_dep_check_config() 会拒启动。",
        " */",
        "#ifndef MT_CONTRACT_GENERATED_H",
        "#define MT_CONTRACT_GENERATED_H",
        "",
        "static const struct mt_job_io mt_job_io[MT_LET_JOB_COUNT] = {",
    ]
    for i, job in enumerate(contract["jobs"]):
        io = contract["io"][job["name"]]

        def arr(key):
            xs = io[key]
            return "{ " + ", ".join('"%s"' % x for x in xs) + (", " if xs else "") + "NULL }"
        lines.append('\t[%d] = { .name = "%s", .reads = %s, .writes = %s },'
                     % (i, job["name"], arr("reads"), arr("writes")))
    lines += ["};", "",
              "static const struct mt_dep_edge mt_dep_edges[] = {"]
    for e in contract["edges"]:
        lines.append('\t{ .var = "%s", .prod = "%s", .cons = "%s", .max_age_ns = %dULL },'
                     % (e["var"], e["prod"], e["cons"], e["max_age_ns"]))
    if not contract["edges"]:
        lines.append("\t/* 无跨任务数据边 */")
    lines += [
        "};",
        "",
        "#define MT_DEP_EDGE_COUNT (sizeof(mt_dep_edges) / sizeof(mt_dep_edges[0]))",
        "",
        "#endif /* MT_CONTRACT_GENERATED_H */",
        "",
    ]
    Path(path).write_text("\n".join(lines), encoding="utf-8")


DEFAULT_HDR = EX / "mt_contract_generated__任务契约自动生成.h"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--sched", default=str(DEFAULT_SCHED))
    ap.add_argument("--tasks", default=str(DEFAULT_TASKS))
    ap.add_argument("--main", default=str(DEFAULT_MAIN))
    ap.add_argument("--check", action="store_true",
                    help="与已入库的生成头比对（代码改了没重新生成 → 退出码 1）")
    ap.add_argument("--hdr", default=str(DEFAULT_HDR), help="生成头路径（--check 的比对对象）")
    ap.add_argument("--emit-header")
    ap.add_argument("--json")
    args = ap.parse_args()

    sched_text = Path(args.sched).read_text(encoding="utf-8")
    tasks_text = Path(args.tasks).read_text(encoding="utf-8")
    main_text = Path(args.main).read_text(encoding="utf-8")

    try:
        c = build_contract(sched_text, tasks_text, main_text)
    except ParseError as e:
        print("❌ 抽取失败：%s" % e, file=sys.stderr)
        return 2

    print("跨任务变量域（非 static，排除记账）：%s" % ", ".join(c["universe"]))
    print("排除的记账变量：%s" % ", ".join(c["accounting"]))
    print()
    print("%-14s %-42s %s" % ("job", "reads", "writes"))
    for job in c["jobs"]:
        io = c["io"][job["name"]]
        print("%-14s %-42s %s" % (job["name"],
                                  ",".join(io["reads"]) or "-",
                                  ",".join(io["writes"]) or "-"))
    print()
    print("数据边（唯一写者 → 每个读者，age 为名义最坏值）：")
    for e in c["edges"]:
        print("  %-14s %-14s → %-14s age=%8.0f µs  %s"
              % (e["var"], e["prod"], e["cons"], e["max_age_ns"] / 1000.0, e["mode"]))
    if not c["edges"]:
        print("  （无）")

    rc = 0
    if args.check:
        target = args.hdr if Path(args.hdr).exists() else args.sched
        table_text = Path(target).read_text(encoding="utf-8")
        problems = check_against_hand(c, table_text)
        print()
        print("比对对象：%s" % Path(target).name)
        if problems:
            print("❌ 与已入库的表不一致 %d 处：" % len(problems))
            for p in problems:
                print("   - %s" % p)
            rc = 1
        else:
            print("✅ 与已入库的表逐项一致（%d 个 job、%d 条边）"
                  % (len(c["io"]), len(c["edges"])))

    if args.emit_header:
        emit_header(c, args.sched, args.tasks, args.main, args.emit_header)
        print("\n→ 已生成 %s" % args.emit_header)
    if args.json:
        Path(args.json).write_text(json.dumps(c, ensure_ascii=False, indent=2),
                                   encoding="utf-8")
        print("→ 已写 %s" % args.json)
    return rc


if __name__ == "__main__":
    sys.exit(main())
