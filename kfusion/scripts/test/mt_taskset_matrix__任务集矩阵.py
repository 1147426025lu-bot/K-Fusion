#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""mt_taskset_matrix__任务集矩阵.py — 任务数量可变性的编译期回归（T1）

为什么要有这个脚本
------------------
"多任务"一直只有一个 6 job 的示例。于是"编译器能处理 3/5/8/10 个任务"这句
话说出来没有任何证据：能跑的是那一份手写 plan，不是"任意任务集"。

T1 要证的是**时序表生成这条路与任务数无关**：
  · 数量从 plan 的 groups 来，不是从某个宏或某个数组长度来；
  · 顺序严格等于 plan 顺序（逐拍 trace 的 job 列是下标，重排会让旧 trace
    被静默错标）；
  · RM（周期越短 prio 越高）在每个 N 上都成立，且违反时在生成期就死；
  · 增任务 / 删中间任务只改 plan，生成物跟着变，不需要改生成器。

不证什么（必须写在前面，否则这张表会被读成"支持 10 个真实任务"）
--------------------------------------------------------------
  · 合成任务只到 plan 层：任务体（C 函数）仍是共用的 let_wrap_stats，
    所以它证明的是**表的生成**与**判据**，不是"10 个真实 PLC 任务能跑"。
    真实 N 要在板上跑，且任务体要真写（plan 表达不了 PLC 逻辑，见 M2 边界）。
  · 依赖边（谁读谁写）来自源码侧 `ir/mt_contract__任务契约抽取.py`，与本脚本
    无关；"依赖不存在 / 孤立任务"属那一边的判据，这里不重复造一份。
  · 入口函数是否存在属源码侧；plan 只声明函数名，生成期只能查标识符合法性。

用法
----
    python3 scripts/test/mt_taskset_matrix__任务集矩阵.py \
        --plan examples/plc_multitask__多任务示例/mt_jobs.plan.json

退出码：全部 PASS = 0，任一 BAD = 1。输出逐行 `tag|verdict|note`。
"""

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_CODEGEN = HERE.parent / "fusion_codegen__生成融合代码.py"
DEFAULT_PLAN = (HERE.parent.parent / "examples" / "plc_multitask__多任务示例"
                / "mt_jobs.plan.json")

# 合成任务用的任务体：必须是一个**已存在**的函数名，否则生成的是非法表。
# 用 stats 那个是因为它没有依赖边、没有窗口，加进来不改变任何边的语义。
SYNTH_TASK = "let_wrap_stats"


def load(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def synth_group(name, period_us, phase_us, let_us, prio):
    """造一个只到 plan 层的任务（窗口全 0 = 不声明，不引入新的契约面）。"""
    return {
        "id": "g_" + name,
        "job": name,
        "members": [name],
        "task": SYNTH_TASK,
        "period_us": period_us,
        "release_phase_us": phase_us,
        "let_us": let_us,
        "prio": prio,
        "prio_macro": "MT_PRIO_" + name.upper(),
        "flags": "strict",
    }


def renumber_rm(groups):
    """按周期重排 prio 数值，让 RM 自检在任意 N 上都成立。

    只动**数值**不动宏名：宏名是 legacy 对照臂改优先级用的锚点，动了就不是
    单变量了；而且 C 侧的宏值由头文件给，这里只影响生成期自检。
    """
    order = sorted(range(len(groups)), key=lambda i: groups[i]["period_us"])
    n = len(groups)
    for rank, i in enumerate(order):
        groups[i]["prio"] = n - rank


def variants(base):
    """(tag, plan, expect_rc, want_msg) —— 正例 expect_rc=0。"""
    def fresh():
        return json.loads(json.dumps(base))

    def with_groups(pick):
        d = fresh()
        d["groups"] = [g for g in d["groups"] if g["job"] in pick]
        return d

    out = []

    # ---- 正例：数量可变 ------------------------------------------------
    base_jobs = [g["job"] for g in base["groups"]]
    out.append(("n6_base", fresh(), 0, None))
    out.append(("n3", with_groups({"supervisor", "sensor_fusion", "pid_control"}), 0, None))
    out.append(("n5", with_groups(set(base_jobs) - {"stats_heap"}), 0, None))

    for n_extra, tag in ((2, "n8"), (4, "n10")):
        d = fresh()
        # 周期选在现有网格里没有的档，避免与已有 prio 撞（撞了 RM 检查会拒）
        extra = [("mon_a", 2500, 0, 1200), ("mon_b", 4000, 500, 1500),
                 ("mon_c", 7000, 0, 2000), ("mon_d", 15000, 1000, 3000)]
        for name, p, ph, let in extra[:n_extra]:
            d["groups"].append(synth_group(name, p, ph, let, 1))
        renumber_rm(d["groups"])
        out.append((tag, d, 0, None))

    # ---- 正例：增 / 删 -------------------------------------------------
    d = fresh()
    d["groups"].append(synth_group("mon_new", 2500, 0, 1200, 1))
    renumber_rm(d["groups"])
    out.append(("add_task", d, 0, None))

    # 删中间任务：剩下的顺序必须原样（trace 的 job 列还指着旧下标）
    out.append(("del_middle", with_groups(set(base_jobs) - {"pid_control"}), 0, None))

    # 改依赖形态：plan 不表达依赖，改依赖只能改任务体；这里只验"改完还能生成"。
    # 真正的依赖重算在源码侧（mt_contract --check 会拒漂移），见脚本头注释。
    out.append(("mod_dep_plan_only", with_groups(set(base_jobs) - {"watchdog"}), 0, None))

    # ---- 负例：必须拒 ---------------------------------------------------
    d = fresh()
    d["groups"][1]["job"] = d["groups"][0]["job"]
    out.append(("dup_id", d, 1, "重复"))

    d = fresh()
    d["groups"][1]["period_us"] = 0
    out.append(("period0", d, 1, "不是正数"))

    d = fresh()
    d["groups"][1]["let_us"] = d["groups"][1]["period_us"] + 1
    out.append(("let_gt_period", d, 1, "必须在"))

    # 读窗落在 let 之外：M4b 在板上被运行时的 mt_dep_check_config 拦出来才补的
    # 生成期拒绝（watchdog 的 let=2000，却按实测最长读偏移声明了 3400）
    d = fresh()
    for g in d["groups"]:
        if g["job"] == "watchdog":
            g["let_read_us"] = {"userspace": 100, "linux_kernel": 3000}
    out.append(("read_gt_let", d, 1, "超出 let"))

    d = fresh()
    d["groups"][1]["release_phase_us"] = d["groups"][1]["period_us"]
    out.append(("phase_ge_period", d, 1, "release_phase_us"))

    d = fresh()
    d["groups"][1].pop("task", None)
    out.append(("no_task", d, 1, "缺 task"))

    d = fresh()
    d["groups"][1].pop("prio", None)
    out.append(("no_prio", d, 1, "缺 prio"))

    # RM 违反：把最短周期的 prio 压到最低（生成期自检，不是运行时）
    d = fresh()
    d["groups"][0]["prio"] = 0        # supervisor 是 1 ms，prio 必须最高
    out.append(("rm_violation", d, 1, "RM 违反"))

    return out


def header_jobs(path, n):
    """表里的 job 名序列（取前 n 个）。

    宿主分治后头文件里有**两张表**（kernel / userspace），除窗口三项外逐字
    相同，所以名字会出现 2n 次；只取前 n 个就是活跃分支的顺序。
    """
    txt = Path(path).read_text(encoding="utf-8")
    names = re.findall(r'\.name = "([^"]+)",', txt)
    return names[:n]


def header_count(path):
    txt = Path(path).read_text(encoding="utf-8")
    m = re.search(r"#define MT_LET_JOB_COUNT (\d+)", txt)
    return int(m.group(1)) if m else -1


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--plan", default=str(DEFAULT_PLAN))
    ap.add_argument("--codegen", default=str(DEFAULT_CODEGEN))
    ap.add_argument("--outdir", default=None)
    args = ap.parse_args()

    base = load(args.plan)
    tmp = args.outdir or tempfile.mkdtemp(prefix="mt_taskset_")
    os.makedirs(tmp, exist_ok=True)
    bad = 0

    for tag, plan, want_rc, want_msg in variants(base):
        pj = os.path.join(tmp, "plan_%s.json" % tag)
        hd = os.path.join(tmp, "jobs_%s.h" % tag)
        with open(pj, "w", encoding="utf-8") as f:
            json.dump(plan, f, ensure_ascii=False, indent=2)
        r = subprocess.run([sys.executable, args.codegen, pj, "--mt-jobs-out", hd],
                           capture_output=True, text=True)
        msg = (r.stderr or r.stdout).strip()
        note = ""
        okc = r.returncode == want_rc
        if okc and want_rc == 0:
            n = len(plan["groups"])
            got_n = header_count(hd)
            got_jobs = header_jobs(hd, n)
            want_jobs = [g["job"] for g in plan["groups"]]
            if got_n != n:
                okc, note = False, "MT_LET_JOB_COUNT=%d，应为 %d" % (got_n, n)
            elif got_jobs != want_jobs:
                okc, note = False, "数组顺序与 plan 不一致：%s" % got_jobs[:6]
            else:
                note = "%d job，顺序=plan 顺序" % n
        elif okc:
            if want_msg and want_msg not in msg:
                okc, note = False, "拒了但没说到「%s」：%s" % (
                    want_msg, msg.splitlines()[-1][:90] if msg else "")
            else:
                note = "rc=1 且说到「%s」" % want_msg
        else:
            note = "rc=%d（期望 %d）%s" % (r.returncode, want_rc,
                                          msg.splitlines()[-1][:90] if msg else "")

        print("%s|%s|%s" % (tag, "OK" if okc else "BAD", note))
        if not okc:
            bad += 1

    print("SUMMARY|%s|%d 个用例，%d 个不符" % ("OK" if not bad else "BAD",
                                             len(variants(base)), bad))
    return 0 if not bad else 1


if __name__ == "__main__":
    sys.exit(main())
