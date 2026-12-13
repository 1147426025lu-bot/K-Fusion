#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""mt_jobs_equiv__时序表等价性.py — 生成表 vs 手写表 的机械比对

用途
----
M2 把 scheduler.c 里手写的 mt_let_jobs[] 换成编译器从 plan 生成的表。
"换表不改行为"不能靠肉眼：这里把两份 C 初始化器都解析成字段字典，逐项比。

判据（全部必须相等）
--------------------
  name / fn / ctx / period_ns / phase_ns / let_ns / prio / flags
以及**数组顺序**（逐拍 trace 的 job 列是下标）。

用法
----
    python3 scripts/test/mt_jobs_equiv__时序表等价性.py \
        --old 'git show <ref>:kfusion/examples/plc_multitask__多任务示例/plc_multitask_scheduler__调度器.c' \
        --new examples/plc_multitask__多任务示例/mt_jobs_generated__任务时序表.h

--old 也可以直接给一个 .c/.h 路径。退出码 0 = 全等。

受控差异
--------
M3 修正 supervisor 的 let（手写表的整数除法把它算成了 0），这时"全等"
不再成立，但差异集必须是**已知且穷尽**的：

    --expect-diff 'supervisor.let_ns=0->800000'

给了 --expect-diff 时，实际差异集与它完全相等才 rc=0；多一处、少一处都失败。
这样"只改了 let，别的一个字没动"是可以自动重跑的，不用靠读 diff。
"""
import argparse
import io
import re
import subprocess
import sys

# 手写表里出现的两个宏；求值时 MT_LOOP_MS 必须给定值（见 plc_multitask__多任务.h）。
MACRO_ENV = {"MT_LOOP_MS": 1}


def sh(cmd):
    return subprocess.check_output(cmd, shell=True, text=True, encoding="utf-8")


def read_source(spec):
    if spec.startswith("git show "):
        return sh(spec)
    with io.open(spec, encoding="utf-8") as f:
        return f.read()


def eval_ns(expr):
    """把 .period_ns/.phase_ns/.let_ns 的右值求成整数 ns。"""
    expr = expr.strip().rstrip(",")
    m = re.fullmatch(r"MT_MS_TO_NS\((.*)\)", expr)
    if m:
        inner = m.group(1)
        for k, v in MACRO_ENV.items():
            inner = re.sub(r"\b%s\b" % k, str(v), inner)
        # 只允许整数四则，避免把任意代码喂给 eval
        if not re.fullmatch(r"[0-9+\-*/() \t]+", inner):
            raise ValueError("MT_MS_TO_NS 里有无法求值的符号：%r" % inner)
        return int(eval(inner, {"__builtins__": {}})) * 1000000
    if re.fullmatch(r"[0-9]+ULL", expr):
        return int(expr[:-3])
    if re.fullmatch(r"[0-9]+", expr):
        return int(expr)
    raise ValueError("无法求值的 ns 表达式：%r" % expr)


def parse_jobs(text, array_name):
    """从 C 源码里抽出 struct plc_let_job 数组的每个初始化器。"""
    m = re.search(r"struct plc_let_job\s+%s\s*\[[^\]]*\]\s*=\s*\{" % re.escape(array_name),
                  text)
    if not m:
        raise SystemExit("找不到 %s[] 的定义" % array_name)
    i = m.end()
    depth = 1
    while i < len(text) and depth:
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                break
        i += 1
    body = text[m.end():i]

    jobs = []
    depth = 0
    start = None
    for j, ch in enumerate(body):
        if ch == "{":
            depth += 1
            if depth == 1:
                start = j + 1
        elif ch == "}":
            depth -= 1
            if depth == 0 and start is not None:
                jobs.append(parse_one(body[start:j]))
                start = None
    return jobs


def parse_one(block):
    def field(name):
        mm = re.search(r"\.%s\s*=\s*([^,\n]+)," % name, block)
        return mm.group(1).strip() if mm else None

    name = field("name")
    if name is None:
        raise SystemExit("初始化器缺 .name：%r" % block[:80])
    name = name.strip('"')
    prio = field("prio")
    flags = field("flags")
    ctx = field("ctx")
    return {
        "name": name,
        "fn": field("fn"),
        "ctx": ctx,
        "period_ns": eval_ns(field("period_ns")),
        "phase_ns": eval_ns(field("phase_ns")),
        "let_ns": eval_ns(field("let_ns")),
        "prio": prio,
        "flags": "0" if flags in ("0", "0u") else flags,
    }


def main():
    ap = argparse.ArgumentParser(description="生成表 vs 手写表的字段级等价性")
    ap.add_argument("--old", required=True, help="旧表来源（路径或 'git show ref:path'）")
    ap.add_argument("--new", required=True, help="生成头文件路径")
    ap.add_argument("--array", default="mt_let_jobs")
    ap.add_argument("--expect-diff", action="append", default=[],
                    metavar="JOB.FIELD=OLD->NEW",
                    help="允许的差异，可重复；实际差异集必须与它完全相等")
    args = ap.parse_args()

    old = parse_jobs(read_source(args.old), args.array)
    new = parse_jobs(read_source(args.new), args.array)

    if len(old) != len(new):
        print("❌ job 数不同：旧 %d，新 %d" % (len(old), len(new)))
        return 1

    diffs = []
    order_bad = 0
    for k, (a, b) in enumerate(zip(old, new)):
        if a["name"] != b["name"]:
            print("❌ [%d] 顺序不同：旧 %s，新 %s（trace 的 job 列会错标）"
                  % (k, a["name"], b["name"]))
            order_bad = 1
            continue
        jbad = 0
        for f in ("fn", "ctx", "period_ns", "phase_ns", "let_ns", "prio", "flags"):
            if a[f] != b[f]:
                diffs.append((a["name"], f, str(a[f]), str(b[f])))
                jbad = 1
        if not jbad:
            print("  ✓ %-14s P=%-7d ph=%-7d let=%-8d prio=%-20s flags=%s"
                  % (a["name"], a["period_ns"], a["phase_ns"], a["let_ns"],
                     a["prio"], a["flags"]))
    if order_bad:
        print("❌ 数组顺序变了")
        return 1

    if not diffs:
        if args.expect_diff:
            print("❌ 声明了预期差异 %s，但实际全等" % args.expect_diff)
            return 1
        print("✓ %d 个 job 逐字段全等（含数组顺序）" % len(old))
        return 0

    for job, f, a, b in diffs:
        print("  ≠ %s.%s：旧 %s，新 %s" % (job, f, a, b))

    if not args.expect_diff:
        print("❌ 不等价（%d 处差异）" % len(diffs))
        return 1

    want = set()
    for spec in args.expect_diff:
        m = re.fullmatch(r"(\w+)\.(\w+)=(.+)->(.+)", spec.strip())
        if not m:
            raise SystemExit("--expect-diff 格式应为 JOB.FIELD=OLD->NEW：%r" % spec)
        want.add((m.group(1), m.group(2), m.group(3), m.group(4)))
    got = set(tuple(d) for d in diffs)
    if got != want:
        if got - want:
            print("❌ 出现了未预期的差异：%s" % sorted(got - want))
        if want - got:
            print("❌ 预期的差异没出现：%s" % sorted(want - got))
        return 1
    print("✓ %d 处差异，与 --expect-diff 完全一致（差异集受控）" % len(diffs))
    return 0


if __name__ == "__main__":
    sys.exit(main())
