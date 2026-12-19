#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""fusion_codegen__生成融合代码.py — 把融合方案变成可编译的周期体驱动

它生成一个 C 文件，用**同一次释放**把同一组的阶段连着跑完，从而做到
"方案里有几组，每周期就释放几次"。两种模式共用同一份代码：

    plan  按方案分组：每组一次释放（G 次/周期）
    flat  不融合的对照：每个阶段一次释放（N 次/周期）

两者的**工作量完全相同**（同样的阶段、同样的顺序、同样的数据），
唯一的自变量是"每周期释放几次"。这样测出来的差异只能归于释放本身，
不会掺进代码差异——与项目其他实验的纪律一致。

测量沿用统一契约（`plc_probe__统一测量探针.h`）：
  - `start_lat`：**每次释放**一个样本（plan 模式 G 个/周期，flat 模式 N 个/周期）
  - `exec`：**每周期**一个样本 = 各阶段执行时间之**和**（真实工作量）
  - `span`：每周期一个样本 = 最后一个完成 − 第一次开始（含阶段之间的空等）
  - `response`：每周期一个样本 = 最后一个完成 − 第一次标称释放（端到端 R）
  - `exec_<stage>`：单阶段执行时间

  为什么要单独拆出 `span`：在"每阶段一次释放"的对照里，各阶段之间存在真实的空等，
  若把 `f_last − s_first` 当 exec，会把 600 µs 的睡眠算成"执行时间"——
  那是夹具造成的假象，不是工作量。

用法：
    python fusion_codegen__生成融合代码.py plan.json -o driver.c \\
        --stage-source "../../examples/ecos/four_stage_chain__四阶段示例.c" \\
        --call "stage_pid=stage_pid(1000)" --period-us 1000 --step-us 200 \\
        --cycles 60000
"""
import argparse
import io
import json
import os
import sys


def load_json(p):
    with io.open(p, encoding="utf-8") as f:
        return json.load(f)


def c_ident(name):
    """阶段名 → 合法 C 标识符（函数名里可能有 . 或 -）。"""
    out = []
    for ch in name:
        out.append(ch if (ch.isalnum() or ch == "_") else "_")
    s = "".join(out)
    return s if not s[:1].isdigit() else "s_" + s


# 读写窗的宿主词表。为什么只有两个、且必须一一对应到编译期可见的宏：
# 窗口是**相对 release 的端到端偏移**，里面含着宿主的派发/唤醒延迟，所以
# "一个数"只对取过数的那个宿主成立。M4 的 100 µs 只在用户态臂取过数，
# 套到融合臂上 read_late=32511/36404（89%）、实测最长 3381 µs —— 而汇总行
# 照样打「违约 0」，因为判据本身被套错了宿主。这一类错误不能靠"下次记得"，
# 只能在生成期拒绝。
#
#   userspace     → 编译期无 __KERNEL__（普通进程，plc_let_init 在用户态跑）
#   linux_kernel  → 编译期有 __KERNEL__（.ko 里的 hrtimer + 工作线程）
WINDOW_HOSTS = ("userspace", "linux_kernel")
_KERNEL_MACRO = {"userspace": None, "linux_kernel": "__KERNEL__"}


def _host_values(g, key, job, hosts):
    """取一个窗口字段的按宿主值。

    两种写法：
      标量          `"let_write_us": 200`        —— 只允许单宿主（或未声明宿主）
      {宿主: 值}    `"let_write_us": {"userspace": 200, "linux_kernel": 3450}`

    多宿主时**标量直接拒**：那正是"把用户态的数用到内核臂上"的语法形态。
    """
    raw = g.get(key)
    if raw is None:
        return None
    if isinstance(raw, dict):
        extra = set(raw) - set(hosts)
        miss = set(hosts) - set(raw)
        if extra:
            raise SystemExit("job %s: %s 里有未声明的宿主 %s（可选 %s）"
                             % (job, key, sorted(extra), list(hosts)))
        if miss:
            # 部分声明比不声明更危险：缺的那个宿主会静默落到别人的数上，
            # 而"缺"在 JSON 里看不出来（不是 0，是没有）。
            raise SystemExit("job %s: %s 缺宿主 %s 的值 —— 多宿主必须逐个声明，"
                             "部分声明等于让缺的那个宿主借用别人的实测"
                             % (job, key, sorted(miss)))
        return {h: float(raw[h]) for h in hosts}
    if len(hosts) > 1:
        raise SystemExit(
            "job %s: %s=%r 是单值，但 plan.meta.hosts 声明了 %d 个宿主"
            "（%s）。窗口是端到端偏移，含宿主派发延迟 —— 单值只能对一个宿主成立，"
            "套到另一个宿主上就是假契约（M4 的 read_late 89%% 就是这么来的）。"
            "请改成 {%s}" % (job, key, raw, len(hosts), ", ".join(hosts),
                              ", ".join('"%s": <µs>' % h for h in hosts)))
    return {hosts[0]: float(raw)}


def _check_windows(job, host, let_ns, read_ns, write_ns, min_ns):
    """一个宿主上的窗口合法性。四条拒绝，逐宿主各判一遍。

    逐宿主判不是形式主义：read<=write 在用户态成立、在融合臂可能不成立
    （读被派发延迟推到写窗之后），那种配置在单值时代根本表达不出来。
    """
    tag = "" if host is None else "（宿主 %s）" % host
    if read_ns or write_ns:
        if let_ns == 0:
            raise SystemExit(
                "job %s%s: 声明了读写窗但 let_us=0 —— 没有 let 预算就没有"
                "「窗口」可言（窗口是 let 内的划分）" % (job, tag))
        if read_ns < 0 or write_ns < 0:
            raise SystemExit("job %s%s: 读写窗不能为负" % (job, tag))
        if write_ns and read_ns > write_ns:
            raise SystemExit(
                "job %s%s: let_read_us=%.3f > let_write_us=%.3f —— 读窗晚于写窗，"
                "「同一拍先读后写」的契约不成立（读会看到本拍刚写的值）"
                % (job, tag, read_ns / 1000.0, write_ns / 1000.0))
        if write_ns > let_ns:
            raise SystemExit(
                "job %s%s: let_write_us=%.3f 超出 let_us=%.3f —— 写发生在 let 之外，"
                "提交时刻就落到下一拍了，数据年龄语义随之改变"
                % (job, tag, write_ns / 1000.0, let_ns / 1000.0))
        # 读完成期限同样不能落在 let 之外：窗口是 let 内的划分，而且运行时的
        # mt_dep_check_config 会以「窗口超出 let」拒启 —— 生成期先拒，别把
        # 一次必然失败的启动留到板上（这条是 M4b 在板上被拦出来才补的：
        # watchdog 的 let=2000，却按实测**最长**读偏移声明了 3400）。
        if read_ns > let_ns:
            raise SystemExit(
                "job %s%s: let_read_us=%.3f 超出 let_us=%.3f —— 读完成期限落在 let "
                "之外：要么窗口写错了（拿实测尾部当典型），要么这个 job 的 let "
                "预算本身不够" % (job, tag, read_ns / 1000.0, let_ns / 1000.0))
    if min_ns is not None:
        if not write_ns:
            raise SystemExit(
                "job %s%s: 声明了 let_write_min_us 却没声明 let_write_us —— "
                "那是「发布区间没有上界」或者「这个 job 根本不写」，两种都"
                "不成立（不写的 job 不该有发布区间）" % (job, tag))
        if min_ns < 0:
            raise SystemExit("job %s%s: let_write_min_us 不能为负" % (job, tag))
        if min_ns > write_ns:
            raise SystemExit(
                "job %s%s: let_write_min_us=%.3f > let_write_us=%.3f —— 发布区间"
                "下端晚于上端，区间为空" % (job, tag, min_ns / 1000.0, write_ns / 1000.0))
        if min_ns > let_ns:
            raise SystemExit(
                "job %s%s: let_write_min_us=%.3f 超出 let_us=%.3f —— 下界已经在 let "
                "之外，那个「发布区间」不可能落在本拍内"
                % (job, tag, min_ns / 1000.0, let_ns / 1000.0))


def _host_tag(host, show):
    """错误信息里的宿主标注：单宿主模式下不标（历史文案不变，自测按文案断言）。"""
    return "" if not show else "（宿主 %s）" % host


def _host_branch(host):
    """宿主 → C 预处理条件（None = 无条件，即单宿主/未声明宿主的旧表）。"""
    mac = _KERNEL_MACRO.get(host)
    return None if mac is None else mac


def mt_jobs_emit(plan, args):
    """plan.groups 的时序字段 → struct plc_let_job[] 头文件。

    为什么单独一个出口，而不是复用 driver 生成器
    --------------------------------------------
    driver 生成器的产物是「一个进程里按 release 表跑阶段」，它的 job 概念是
    "组"；多任务部署要的是 OS 级 job 表（周期/相位/let/prio/任务体），由
    plc_let_run() 按逻辑 release 派发。两者共用 plan，但产物形态不同。

    纪律
    ----
    · 数组顺序严格等于 plan 里 groups 的顺序 —— 逐拍 trace 的 job 列是下标，
      重排会让旧 trace 被静默错标（与 M1a 对 scheduler.c 的要求一致）；
    · prio 走 plan 给的宏名，让 -DMT_LEGACY_PRIO 对照臂仍能改优先级；
    · 生成期就判 RM 与 let<=period，不把非法配置留给运行时 fail-closed
      （运行时的 mt_dep_check_config 仍在，但它检查的是"跑起来之后"）。
    """
    groups = plan.get("groups") or []
    meta = plan.get("meta") or {}
    default_period_us = meta.get("period_us")
    flags_map = {"strict": "0", "skip_missed": "PLC_LET_SKIP_MISSED"}

    # 宿主口径（M4 的缺口）：meta.hosts 不写 = 旧表，窗口是单值、只对一个宿主
    # 成立，生成器不追问（历史兼容）；写了就必须覆盖窗口涉及的每个宿主。
    hosts = meta.get("hosts")
    if hosts:
        if not isinstance(hosts, list) or not hosts:
            raise SystemExit("plan.meta.hosts 必须是非空数组")
        unknown = [h for h in hosts if h not in WINDOW_HOSTS]
        if unknown:
            raise SystemExit("plan.meta.hosts 里有未知宿主 %s（可选 %s）"
                             % (unknown, list(WINDOW_HOSTS)))
        if len(set(hosts)) != len(hosts):
            raise SystemExit("plan.meta.hosts 有重复：%s" % hosts)
    else:
        hosts = None
    multi_host = bool(hosts) and len(hosts) > 1

    rows = []
    seen = set()
    for i, g in enumerate(groups):
        job = (g.get("job") or g.get("id") or "").strip()
        task = (g.get("task") or "").strip()
        if not job:
            raise SystemExit("group[%d] 缺 job 名" % i)
        if job in seen:
            raise SystemExit("job 名重复：%s（逐拍 trace 靠名字区分生产者/消费者）" % job)
        seen.add(job)
        if not task:
            raise SystemExit("job %s 缺 task（任务体 C 函数名）" % job)
        if not (task.replace("_", "").isalnum() and not task[:1].isdigit()):
            raise SystemExit("job %s 的 task=%r 不是合法 C 标识符" % (job, task))

        period_us = g.get("period_us", default_period_us)
        if period_us is None:
            raise SystemExit("job %s 没给 period_us，plan.meta.period_us 也没有" % job)
        phase_us = g.get("release_phase_us", 0.0)
        let_us = g.get("let_us")
        if let_us is None:
            raise SystemExit("job %s 缺 let_us（STRICT LET 不做缺省推断，"
                             "猜出来的提交时刻会静默改数据年龄）" % job)
        prio = g.get("prio")
        prio_macro = g.get("prio_macro")
        flags = g.get("flags", "strict")

        period_ns = int(round(float(period_us) * 1000.0))
        phase_ns = int(round(float(phase_us) * 1000.0))
        let_ns = int(round(float(let_us) * 1000.0))
        if period_ns <= 0:
            raise SystemExit("job %s 的 period_us=%r 不是正数" % (job, period_us))
        if let_ns < 0 or let_ns > period_ns:
            raise SystemExit("job %s: let_us=%r 必须在 [0, period_us=%r] 内"
                             "（LET 窗口超过一拍时 commit 落到下一拍，"
                             "数据年龄语义就变了）" % (job, let_us, period_us))
        # let=0 在 plc_let_stat_exec 里表示「不判超期」，不是「let 为零」。
        # 这个语义太容易被静默撞上：M2 之前 supervisor 的 let 写成
        # MT_MS_TO_NS(MT_LOOP_MS * 8 / 10)，MT_LOOP_MS=1 → 整数除法得 0，
        # 于是那个 job 一直没被算过 let_overrun，而 dmesg 一切正常。
        # 所以 0 必须显式声明，不能由表达式意外算出来。
        if let_ns == 0 and not g.get("let_check_off"):
            raise SystemExit(
                "job %s: let_us=0 会被运行时解释为「不判 let 超期」，"
                "要这么配必须显式写 let_check_off=true（拒绝静默失去判据）"
                % job)
        if phase_ns < 0 or phase_ns >= period_ns:
            raise SystemExit("job %s: release_phase_us=%r 必须在 [0, period_us=%r) 内"
                             % (job, phase_us, period_us))

        # ---- 读/写窗（M4）--------------------------------------------------
        # 声明式契约：本拍所有读在 let_read_ns 前完成，所有写在 let_write_ns
        # 前发出（两项都是上界，早完成合法），且读窗不晚于写窗（read <= write）。
        # 不加这两项时运行期只做顺序检查（计数器），"同拍先读后写"就仍然只是
        # 任务体的语句顺序。
        hv = hosts or ["userspace"]     # 单宿主模式用占位名，只为统一数据结构
        read_us_map = _host_values(g, "let_read_us", job, hv)
        write_us_map = _host_values(g, "let_write_us", job, hv)
        if (read_us_map is None) != (write_us_map is None):
            raise SystemExit(
                "job %s: let_read_us 与 let_write_us 必须成对声明（只给一半时"
                "另一半是「未声明」还是「零」说不清，读窗写窗的先后就没法判）"
                % job)
        read_ns = {h: 0 if read_us_map is None else int(round(read_us_map[h] * 1000.0))
                   for h in hv}
        write_ns = {h: 0 if write_us_map is None else int(round(write_us_map[h] * 1000.0))
                    for h in hv}

        # ---- 发布区间下界（M6）---------------------------------------------
        # 写发出偏移 w 的区间是 [let_write_min_ns, let_write_ns]。上界这一侧
        # M4 已经在判（write_late），下界这一侧是 M6 新加的：
        #   年龄上界 = 名义 age + (let − w) + 抖动 ⇒ 只能用 w 的**下界**收紧；
        #   把上界代进去是把上界放松 (let − let_write)，方向正好错。
        # 所以 w 的下界必须显式声明，否则上界里那个减项只能取运行时实测值
        # （M5b 的做法：要跑起来才有、随观测时长漂、审计必须带 trace）。
        min_us_map = _host_values(g, "let_write_min_us", job, hv)
        min_ns = {h: None for h in hv} if min_us_map is None else \
                 {h: int(round(min_us_map[h] * 1000.0)) for h in hv}
        if min_us_map is None:
            # 与 M3 的 let_us=0 同一条纪律：会改变判据的缺省值必须显式表态。
            # "没写"和"写 0"在 C 结构里是同一个值，但含义差得远 ——
            # 前者是"忘了"，后者是"我承诺的下界只有 release 本身（trivial）"。
            # 允许后者（写 0.0），但必须由人写出来。
            for h in hv:
                if write_ns[h]:
                    raise SystemExit(
                        "job %s%s 声明了 let_write_us=%.3f 但没有 let_write_min_us —— "
                        "发布区间的下界必须显式给出（只承诺 w ≥ 0 也要写 0.0）："
                        "年龄上界靠它收紧，缺省值会让「忘了填」和「故意填 0」看起来一样"
                        % (job, _host_tag(h, multi_host), write_ns[h] / 1000.0))
        for h in hv:
            _check_windows(job, h if multi_host else None, let_ns,
                           read_ns[h], write_ns[h], min_ns[h])

        if prio is None:
            raise SystemExit("job %s 缺 prio（RM 自检需要数值，不能只给宏名）" % job)
        if not prio_macro:
            raise SystemExit("job %s 缺 prio_macro（legacy 对照臂靠宏名改优先级）" % job)
        if flags not in flags_map:
            raise SystemExit("job %s: flags=%r 未知（可选 %s）"
                             % (job, flags, ", ".join(sorted(flags_map))))

        rows.append({
            "job": job, "task": task, "period_ns": period_ns,
            "phase_ns": phase_ns, "let_ns": let_ns, "prio": int(prio),
            "prio_macro": prio_macro, "flag": flags_map[flags],
            "read_ns": read_ns, "write_ns": write_ns, "write_min_ns": min_ns,
            "hosts": list(hv),
        })

    # RM 自检：周期短的 prio 必须严格更大。相等也不放过 —— 同拍就绪时
    # plc_let_pick_ready 取最大者，相等则按数组顺序，等于把调度顺序
    # 偷偷绑回数组顺序（而数组顺序是为 trace 兼容而冻结的）。
    rm = sorted(rows, key=lambda r: r["period_ns"])
    for a, b in zip(rm, rm[1:]):
        if a["period_ns"] < b["period_ns"] and a["prio"] <= b["prio"]:
            raise SystemExit(
                "RM 违反：%s(P=%d µs,prio=%d) 周期更短，prio 应严格高于 "
                "%s(P=%d µs,prio=%d)"
                % (a["job"], a["period_ns"] // 1000, a["prio"],
                   b["job"], b["period_ns"] // 1000, b["prio"]))

    import hashlib
    with open(args.plan, "rb") as f:
        sha = hashlib.sha256(f.read()).hexdigest()[:16]

    n = len(rows)
    count_macro = args.mt_jobs_count_macro
    L = []
    A = L.append
    A("/* 自动生成，请勿手改。")
    A(" * 生成器：kfusion/scripts/fusion_codegen__生成融合代码.py --mt-jobs-out")
    A(" * 输入：%s" % os.path.basename(args.plan))
    A(" * 输入内容 sha256[:16] = %s" % sha)
    A(" *")
    A(" * 这里只写文件名不写路径：同一份 plan 从不同 cwd（比如自测里用")
    A(" * scripts/test/../../examples/... 调）生成时必须逐字节相同，否则")
    A(" * --mt-jobs-check 会把「调用方式不同」误判成「表漂移」。")
    A(" *")
    A(" * 这是 %d 个 LET job 的时序契约（周期/相位/let/读写窗/发布区间/优先级/任务体）。" % n)
    A(" * 读写窗是相对 release 的上界：所有读要在 let_read_ns 前完成、所有写要在")
    A(" * let_write_ns 前发出，且读窗不晚于写窗。0 表示该侧没有读（或没有写）。")
    A(" * 两项都 0 = 未声明窗口，运行期只判「同拍是否先读后写」这一条顺序。")
    A(" *")
    A(" * 发布区间 [let_write_min_ns, let_write_ns] 是写发出偏移 w 的声明范围（M6）。")
    A(" * 上端由 write_late 判，下端由 write_early 判。上端只证明「不算晚」，下端才是")
    A(" * 年龄上界的依据：age = 名义 age + (let − w) + 抖动，w 越小 age 越大，所以")
    A(" * 收紧只能用**下端**。把上端代进去是把上界放松 (let − let_write)，方向相反。")
    A(" * 下界写 0 = 只承诺 w ≥ release 时刻本身（trivial 可证），此时上界退回实测路径。")
    A(" * 数组顺序 = plan 里 groups 的顺序：逐拍 trace 的 job 列就是该下标，")
    A(" * 重排会让旧 trace 被静默错标；调度只看 prio，不看顺序。")
    A(" *")
    A(" * 漂移即失败：")
    A(" *   python3 scripts/fusion_codegen__生成融合代码.py \\")
    A(" *       <plan.json> \\")
    A(" *       --mt-jobs-check <本文件>")
    A(" */")
    A("#ifndef MT_JOBS_GENERATED_H")
    A("#define MT_JOBS_GENERATED_H")
    A("")
    A('#include "plc_let__LET.h"')
    A("")
    A('#define MT_JOBS_SOURCE_SHA "%s"' % sha)
    A("")
    A("#if !defined(%s)" % count_macro)
    A("#define %s %d" % (count_macro, n))
    A("#endif")
    A("#if %s != %d" % (count_macro, n))
    A('#error "job 表与 %s 不一致：生成器产 %d 个，头文件声明别的值"' % (count_macro, n))
    A("#endif")
    A("")

    def _emit_table(host, arr_name, host_label):
        def val(r, key):
            got = r[key][host]
            return 0 if got is None else got
        if host_label:
            A("/* 表：%s —— 窗口三项按该宿主声明；其余字段两表逐字相同 */" % host_label)
        A("static const struct plc_let_job %s[%s] = {" % (arr_name, count_macro))
        for r in rows:
            A("\t{")
            A('\t\t.name = "%s",' % r["job"])
            A("\t\t.fn = %s," % r["task"])
            A("\t\t.ctx = NULL,")
            A("\t\t.period_ns = %dULL," % r["period_ns"])
            A("\t\t.phase_ns = %dULL," % r["phase_ns"])
            A("\t\t.let_ns = %dULL," % r["let_ns"])
            A("\t\t.let_read_ns = %dULL," % val(r, "read_ns"))
            A("\t\t.let_write_ns = %dULL," % val(r, "write_ns"))
            A("\t\t.let_write_min_ns = %dULL," % val(r, "write_min_ns"))
            A("\t\t.prio = %s," % r["prio_macro"])
            A("\t\t.flags = %s," % r["flag"])
            A("\t},")
        A("};")

    if multi_host:
        A("/* 宿主口径（M4b）")
        A(" * ----------------")
        A(" * 读/写窗是**相对 release 的端到端偏移**：里面含着该宿主的派发/唤醒")
        A(" * 延迟，所以同一个数不可能对两个宿主同时成立。M4 只声明了用户态臂的")
        A(" * 实测值（读 100 µs），套到融合臂上 read_late=32511/36404（89%）、")
        A(" * 实测最长 3381 µs —— 而汇总行照样打「违约 0」，因为判据套错了宿主。")
        A(" *")
        A(" * **不要用 __KERNEL__ 选表**（这是实测踩到的）：融合路径里应用侧的 TU")
        A(" * 由流水线用宿主编译器产出 `*_kernel.o_shipped`，kbuild 的 -D__KERNEL__")
        A(" * 到不了那里。用 __KERNEL__ 判的结果是 .ko 里只编进了 userspace 一份表")
        A(" * （`strings` 命中不到 \"linux_kernel\"），两臂都打 active=userspace，")
        A(" * 而没有任何报错 —— 又是一次静默选错。")
        A(" *")
        A(" * 所以改成**运行期选表**，身份由各宿主自己定义：")
        A(" *   内核   src/plc_hrtimer_core__定时核心.c   const int mt_jobs_host_is_kernel = 1;")
        A(" *   用户态 examples/.../plc_multitask_uspace_stubs__用户态桩.c  = 0;")
        A(" * 少定义一个就**链接失败**（未定义符号点名 mt_jobs_host_is_kernel），")
        A(" * 不会静默落到另一个宿主的表上。")
        A(" *")
        A(" * 声明覆盖的宿主：%s" % ", ".join(hosts))
        A(" * 两张表除窗口三项外逐字相同 —— 这正是「宿主相关的只有窗口」的可 diff 形式。")
        A(" */")
        A('#define MT_JOBS_HOSTS_DECLARED "%s"' % ", ".join(hosts))
        A("extern const int mt_jobs_host_is_kernel;")
        A("")
        _emit_table("linux_kernel", "mt_let_jobs__kernel", "linux_kernel")
        A("")
        _emit_table("userspace", "mt_let_jobs__userspace", "userspace")
        A("")
        A("#define mt_let_jobs \\")
        A("    (mt_jobs_host_is_kernel ? mt_let_jobs__kernel : mt_let_jobs__userspace)")
        A("#define MT_JOBS_ACTIVE_HOST \\")
        A('    (mt_jobs_host_is_kernel ? "linux_kernel" : "userspace")')
    else:
        A('#define MT_JOBS_HOSTS_DECLARED "%s"' % (hosts[0] if hosts else "single"))
        A('#define MT_JOBS_ACTIVE_HOST "%s"' % (hosts[0] if hosts else "single"))
        _emit_table(hv[0], args.mt_jobs_array, None)
    A("")
    A("/* 生成物身份：insmod 后 dmesg 打印、strings 可查。")
    A(" * FORCE_REBUILD_KERNEL_O 静默复用过陈旧 .o 时，这里不会出现新 sha ——")
    A(" * 这是「新表到底进没进 .ko」的唯一 fail-loud 证据。 */")
    A('static const char mt_jobs_source_id[] __attribute__((used)) =')
    A('    "mt-jobs:" MT_JOBS_SOURCE_SHA;')
    A("")
    A("#endif /* MT_JOBS_GENERATED_H */")
    text = "\n".join(L) + "\n"

    if args.mt_jobs_check:
        with io.open(args.mt_jobs_check, encoding="utf-8") as f:
            old = f.read()
        if old == text:
            print("mt-jobs: %s 与 plan 一致（%d job，sha %s）"
                  % (args.mt_jobs_check, n, sha))
            return 0
        # 逐行给出第一处差异，避免"只有一行不同"时让人逐字比
        old_l, new_l = old.splitlines(), text.splitlines()
        for i in range(max(len(old_l), len(new_l))):
            a = old_l[i] if i < len(old_l) else "<EOF>"
            b = new_l[i] if i < len(new_l) else "<EOF>"
            if a != b:
                sys.stderr.write("mt-jobs 漂移 @%d：\n  已入库: %s\n  现生成: %s\n"
                                 % (i + 1, a, b))
                break
        sys.stderr.write("mt-jobs: %s 与 plan 不一致 —— 改了时序/任务体后必须重新生成\n"
                         % args.mt_jobs_check)
        return 1

    with io.open(args.mt_jobs_out, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    print("写出 %s（%d job，sha %s）" % (args.mt_jobs_out, n, sha))
    return 0


def main():
    ap = argparse.ArgumentParser(description="融合方案 → C 驱动")
    ap.add_argument("plan")
    ap.add_argument("-o", "--out",
                    help="驱动 .c 输出路径（--mt-jobs-out/--mt-jobs-check 时不需要）")
    ap.add_argument("--stage-source",
                    help="含阶段实现的 .c（会 #include 进来）；--mt-jobs-* 时不需要")
    # ---- 多任务时序表出口（M2）------------------------------------------
    # 与上面的「驱动」出口互斥：同一份 plan，这里只读 groups 的时序字段，
    # 生成 struct plc_let_job[] 的头文件。这样「编译器 → 内核多任务」是
    # plan → 生成头 → ignite → .ko 一条链，而不是靠手抄表。
    ap.add_argument("--mt-irq-out", metavar="DIR",
                    help="生成 W5 硬中断读写模块和同槽线程对照（独立 Kbuild 目录）")
    ap.add_argument("--mt-commit-us", type=int, default=50,
                    help="W5 输出相对释放点的提交偏移，默认 50 us")
    ap.add_argument("--mt-jobs-out", default=None,
                    help="从 plan 生成 struct plc_let_job[] 头文件到此路径后退出")
    ap.add_argument("--mt-jobs-check", default=None,
                    help="生成到内存并与已入库的头文件比对；不一致退出码 1")
    ap.add_argument("--mt-jobs-array", default="mt_let_jobs",
                    help="生成的 job 数组名（默认 mt_let_jobs）")
    ap.add_argument("--mt-jobs-count-macro", default="MT_LET_JOB_COUNT",
                    help="job 数量宏名（默认 MT_LET_JOB_COUNT）")
    ap.add_argument("--call", action="append", default=[],
                    help="阶段名=调用表达式，如 stage_pid=stage_pid(1000)")
    ap.add_argument("--probe-header", default="plc_probe__统一测量探针.h")
    ap.add_argument("--period-us", type=float, default=1000.0)
    ap.add_argument("--deadline-us", type=float, default=None)
    ap.add_argument("--step-us", type=float, default=200.0,
                    help="flat 模式里相邻阶段的相位间隔（plan 模式同样用它给各组错相）")
    ap.add_argument("--cycles", type=int, default=60000)
    ap.add_argument("--buckets", type=int, default=1024,
                    help="直方图桶数（µs）。实验的 response 可能远超 200，"
                         "默认给大一点，避免全部溢出到桶顶")
    ap.add_argument("--digest-var", action="append", default=[],
                    help="要纳入摘要的全局变量名（可重复）。每周期结束累加一次 "
                         "FNV-1a，打印 '# digest:'。两个模式的摘要必须相同——"
                         "这是「融合没有改变采样序列」的判据")
    ap.add_argument("--expect-order", default=None,
                    help="逗号分隔的阶段执行顺序（应为相位序）。plan 模式展平后"
                         "必须与之一致，否则延迟语义不成立")
    ap.add_argument("--entry", default="main",
                    help="入口函数名（默认 main；编成 NuttX builtin 时给 "
                         "fiveloop_main 这类名字，NSH 以该名调用）")
    ap.add_argument("--threads", action="store_true",
                    help="额外生成 multi 模式：每阶段一个真线程（pthread），"
                         "按各自相位释放。用于检验「融合省下的唤醒税」在真多任务"
                         "部署下是被抵掉还是保持")
    # ---- 验证闸门（PR9-A / P0-1）------------------------------------------
    # 上面这一组参数在 6362e6a「并入 Pi 上的 Gate 4/5/6」时随 Pi 版整块被删，
    # 后果是 ecos_build.sh（ECoS 严格入口）与自测第 22/23 节一起红：生产链路
    # 调的是 --require-verified --dag --platforms --contract ...，argparse 直接
    # 报 unrecognized arguments。判据没变，实现要接回来。
    ap.add_argument("--dag", default=None,
                    help="原始 DAG。给了就在生成**之前**用独立验证器复检整份方案；"
                         "不合法直接拒绝生成（PR9-A：不能只信求解器的自述）")
    ap.add_argument("--platforms", default=None, help="平台能力 JSON（配 --dag）")
    ap.add_argument("--platform", default=None, help="平台名（缺省取 plan.meta.platform）")
    ap.add_argument("--release-cost-us", type=float, default=None,
                    help="验证时用的释放代价（缺省取 plan.meta.release_cost_us）")
    ap.add_argument("--contract", default=None,
                    help="时间/控制语义契约（验证绝对周期窗口用）")
    ap.add_argument("--exec-us", default=None,
                    help="阶段执行时间（JSON 或文件）。给了就与 plan.cost_model 核对摘要；"
                         "不给则用方案里的 cost_model——**绝不用 0 代替**")
    ap.add_argument("--require-verified", action="store_true",
                    help="严格模式：方案没有验证凭据就拒绝生成（ECoS 严格入口默认开）")
    args = ap.parse_args()

    plan = load_json(args.plan)
    groups = plan.get("groups") or []
    if not groups:
        raise SystemExit("plan 里没有 groups")

    if args.mt_irq_out:
        if args.mt_jobs_out or args.mt_jobs_check or args.out or args.require_verified:
            ap.error("--mt-irq-out 是独立输出模式")
        from pathlib import Path
        from tempfile import TemporaryDirectory
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from backend.synthesis.mt_irq import emit
        with TemporaryDirectory() as tmp:
            args.mt_jobs_out = str(Path(tmp) / "jobs.h")
            if mt_jobs_emit(plan, args):
                return 1
            if "rosace" in plan:
                from backend.synthesis.rosace_irq import emit_rosace
                emit_rosace(plan, Path(args.plan).resolve().parent,
                            Path(args.mt_jobs_out), Path(args.mt_irq_out))
                return 0
            if "block" in plan:
                from backend.synthesis.block_irq import emit_block
                emit_block(plan, Path(args.plan).resolve().parent,
                           Path(args.mt_jobs_out), Path(args.mt_irq_out))
                return 0
            emit(plan, Path(args.plan).resolve().parent, Path(args.mt_jobs_out),
                 Path(args.mt_irq_out), args.mt_commit_us)
        return 0
    if args.mt_jobs_out or args.mt_jobs_check:
        return mt_jobs_emit(plan, args)
    if not args.out or not args.stage_source:
        ap.error("生成驱动需要 -o/--out 与 --stage-source"
                 "（只想要 job 表就用 --mt-jobs-out/--mt-jobs-check）")

    # ---- 验证闸门（PR9-A / P0-1）----
    # 规划器自述"合法"不算证据：本脚本过去直接吃 plan.json，倒序方案也能
    # 一路生成出可运行的驱动。现在要么现场复检，要么必须带验证凭据。
    verified = False
    if args.dag:
        script_dir = os.path.dirname(os.path.abspath(__file__))
        if script_dir not in sys.path:
            sys.path.insert(0, script_dir)
        ecos_dir = os.path.join(script_dir, "ecos")
        if ecos_dir not in sys.path:
            sys.path.insert(0, ecos_dir)
        import plan_verify

        _dag = load_json(args.dag)
        _plats = (load_json(args.platforms).get("platforms") or []) if args.platforms else []
        _name = args.platform or (plan.get("meta") or {}).get("platform")
        _plat = None
        for p in _plats:
            if _name and p.get("name") == _name:
                _plat = p
                break
        if _plat is None and len(_plats) == 1:
            _plat = _plats[0]
        if _plat is None:
            raise SystemExit("--dag 需要 --platforms 与可匹配的 --platform："
                             "没有平台能力就无法判定域合法性与时间语义")
        _c = args.release_cost_us
        if _c is None:
            _c = float((plan.get("meta") or {}).get("release_cost_us") or 20.0)
        # 成本模型必须从方案里取：以前这里传 None，等于"执行时间=0"，
        # 于是一个真正超期的方案能在生成前复检里被判通过（P0-1）。
        _cm = plan.get("cost_model") or {}
        _exec = _cm.get("exec_us")
        if _exec is not None:
            _exec = {k: float(v) for k, v in _exec.items()}
            if _cm.get("release_cost_us") is not None:
                _c = float(_cm["release_cost_us"])
        if args.exec_us:
            _cli = (json.loads(args.exec_us)
                    if args.exec_us.lstrip().startswith("{")
                    else json.load(io.open(args.exec_us, encoding="utf-8")))
            if _exec is not None:
                _same = (sorted((k, round(float(v), 6)) for k, v in _cli.items())
                         == sorted((k, round(float(v), 6)) for k, v in _exec.items()))
                if not _same:
                    raise SystemExit("--exec-us 与 plan.cost_model 不一致：\n"
                                     "  方案 %s\n  命令行 %s\n"
                                     "  规划/复检/生成必须用同一份成本"
                                     % (_exec, _cli))
            _exec = {k: float(v) for k, v in _cli.items()}
        _contract = load_json(args.contract) if args.contract else None
        _rep = plan_verify.verify_plan(_dag, plan, _plat, _c, _exec, None, _contract)
        if not _rep["ok"]:
            for e in _rep["errors"]:
                print("❌ [%s] %s" % (e["code"], e["msg"]), file=sys.stderr)
            raise SystemExit("方案未通过独立验证器，拒绝生成代码（PR9-A）")
        verified = True
    elif (plan.get("verification") or {}).get("ok") is True:
        verified = "declared"
    elif args.require_verified:
        raise SystemExit("严格模式：方案没有验证凭据。请补 --dag（现场复检），"
                         "或先用 fusion_plan 规划出带 verification 的方案")

    stage_names = [m for g in groups for m in g["members"]]

    # 顺序守卫：融合后的执行顺序必须还是相位序。若规划器或手工方案把它改了，
    # 环闭合边的间隔就不再 ≥ 一拍，采样序列会**静默地**变。
    if args.expect_order:
        want = [x.strip() for x in args.expect_order.split(",") if x.strip()]
        if want != stage_names:
            raise SystemExit(
                "执行顺序与相位序不一致：\n  期望 %s\n  实际 %s"
                % (" -> ".join(want), " -> ".join(stage_names)))
    calls = {}
    for spec in args.call:
        if "=" not in spec:
            raise SystemExit("--call 格式应为 名字=表达式：%r" % spec)
        k, v = spec.split("=", 1)
        calls[k.strip()] = v.strip()
    for s in stage_names:
        calls.setdefault(s, "%s()" % s)

    per = int(round(args.period_us * 1000))
    step = int(round(args.step_us * 1000))
    dl = int(round((args.deadline_us or args.period_us) * 1000))
    n_stage = len(stage_names)
    n_rel = len(groups)

    # flat 模式把 N 个阶段铺在一个周期里：相位跨了周期，越界的释放会与下一拍的
    # 第一次释放撞车（drift），测出来的 start_lat 就不是释放代价了。
    if (n_stage - 1) * step > per:
        raise SystemExit(
            "相位铺不下：(N-1)×step = %.0f µs > period %.0f µs。\n"
            "  请调小 --step-us 或加大 --period-us；否则 flat 模式的释放会跨到下一拍。"
            % ((n_stage - 1) * args.step_us, args.period_us))

    # 两种模式的"释放 → 阶段列表"表。plan 用组上的 release_phase_us，
    # 不得用组序号×step（两段合法方案会把 s3 错放到 200µs 而不是 400µs）。
    def _phase_ns(g, fallback_i):
        v = g.get("release_phase_us")
        if v is None:
            v = fallback_i * args.step_us
        return int(round(float(v) * 1000.0))

    plan_rel = [(g["id"], list(g["members"]), _phase_ns(g, i))
                for i, g in enumerate(groups)]
    flat_rel = [(s, [s], int(round(i * args.step_us * 1000.0)))
                for i, s in enumerate(stage_names)]

    L = []
    A = L.append
    A("/* 由 fusion_codegen__生成融合代码.py 生成，不要手改。")
    A(" *")
    A(" * 方案：%d 组 / %d 阶段  平台 %s"
      % (n_rel, n_stage, (plan.get("meta") or {}).get("platform", "?")))
    for g in groups:
        A(" *   %-4s %s" % (g["id"], " + ".join(g["members"])))
    A(" *")
    A(" * plan 模式：%d 次释放/周期；flat 模式：%d 次释放/周期。"
      % (n_rel, n_stage))
    A(" * 两者工作量相同，唯一自变量是释放次数。")
    A(" */")
    A("#include <stdio.h>")
    A("#include <stdlib.h>")
    A("#include <string.h>")
    A("#include <stdint.h>")
    A("#include <time.h>")
    A("#include <errno.h>")
    A("")
    A("/* 先定桶数再包含探针头：桶太少会让所有样本挤进桶顶，p50 变成假值 */")
    A("#define PLC_PROBE_BUCKETS %d" % args.buckets)
    A('#include "%s"' % args.probe_header)
    A('#include "%s"' % args.stage_source)
    A("")
    A("#define PERIOD_NS  %dLL" % per)
    A("#define DEADLINE_NS %dLL" % dl)
    A("#define STEP_NS    %dLL" % step)
    A("#define MAX_STAGES %d" % max(1, n_stage))
    A("")
    A("static struct plc_probe_series g_start, g_work, g_span, g_resp;")
    A("static struct plc_probe_series g_exec_stage[MAX_STAGES];")
    A("static struct plc_probe_series g_instant[MAX_STAGES];")
    A("static long long g_last_misses;")
    A("")
    A("/* ---- 长跑取证（trace 模式）------------------------------------------")
    A(" * 为什么不是逐拍 fprintf：8h@1kHz 是 2880 万行，既爆盘又扰动被测路径")
    A(" *（printf 本身要进内核、可能拿锁）。所以拆成两件：")
    A(" *   分布 —— 全样本细直方图，100 ns 桶，覆盖 ±51.2 µs，N 等于真实拍数；")
    A(" *   时间线 —— 抽稀序列，先在内存里攒，跑完一次性输出。")
    A(" * 细直方图不能省：探针那套是 1 µs 桶，RT 核上 p50≈12 µs 时 1 µs 分辨率")
    A(" * 会把「12.3 还是 12.8」糊掉，画不出抖动。")
    A(" */")
    A("#define KF_FINE_BIN_NS 100")
    A("#define KF_FINE_LO_NS  (-51200)")
    A("#define KF_FINE_BINS   4096")
    A("#define KF_TRACE_CAP   (1u << 20)")
    A("static unsigned int g_fine[KF_FINE_BINS];")
    A("static unsigned long long g_fine_n, g_fine_under, g_fine_over;")
    A("static int32_t g_tr[KF_TRACE_CAP];")
    A("static unsigned long g_tr_n;")
    A("static unsigned long g_tr_stride = 1;")
    A("")
    A("static void kf_fine_add(long long v)")
    A("{")
    A("\tlong long i = (v - (long long)KF_FINE_LO_NS) / KF_FINE_BIN_NS;")
    A("\tg_fine_n++;")
    A("\tif (i < 0) { g_fine_under++; return; }")
    A("\tif (i >= KF_FINE_BINS) { g_fine_over++; return; }")
    A("\tg_fine[i]++;")
    A("}")
    A("")
    A("static void kf_trace_dump(long loops, long long misses)")
    A("{")
    A("\tunsigned long i;")
    A("\tprintf(\"rtlat START interval=%ldus loops=%ld stride=%lu\\n\",")
    A("\t       (long)(PERIOD_NS / 1000), loops, g_tr_stride);")
    A("\tprintf(\"rtlat HIST bin_ns=%d lo_ns=%d nbins=%d\\n\",")
    A("\t       KF_FINE_BIN_NS, (int)KF_FINE_LO_NS, KF_FINE_BINS);")
    A("\tprintf(\"rtlat HISTDATA\");")
    A("\tfor (i = 0; i < KF_FINE_BINS; i++)")
    A("\t\tif (g_fine[i])")
    A("\t\t\tprintf(\" %lu:%u\", i, g_fine[i]);")
    A("\tprintf(\"\\n\");")
    A("\tprintf(\"rtlat STATS n=%llu under=%llu over=%llu miss=%lld\\n\",")
    A("\t       g_fine_n, g_fine_under, g_fine_over, misses);")
    A("\tfor (i = 0; i < g_tr_n; i++)")
    A("\t\tprintf(\"rtlat SAMPLE %lu %ld\\n\", i * g_tr_stride,")
    A("\t\t       (long)g_tr[i]);")
    A("}")
    A("")
    if args.digest_var:
        A("/* 采样序列摘要：每周期结束时把指定全局量揉进 FNV-1a。")
        A(" * plan / flat 两个模式的摘要必须逐位相同——两模式的阶段顺序、"
          "初始值完全相同，")
        A(" * 唯一差别是释放次数；摘要不同就说明融合改变了数据流，"
          "而不是只改变了唤醒路径。 */")
        A("static uint32_t g_digest = 2166136261u;")
        A("#define DIGEST_MIX(x) do { g_digest ^= (uint32_t)(x); "
          "g_digest *= 16777619u; } while (0)")
        A("")
    A("static long long now_ns(void)")
    A("{")
    A("\tstruct timespec t;")
    A("\tclock_gettime(CLOCK_MONOTONIC, &t);")
    A("\treturn (long long)t.tv_sec * 1000000000LL + t.tv_nsec;")
    A("}")
    A("")
    A("static void bump_ns(struct timespec *t, long long ns)")
    A("{")
    A("\tt->tv_nsec += (long)(ns % 1000000000LL);")
    A("\tt->tv_sec += (time_t)(ns / 1000000000LL);")
    A("\twhile (t->tv_nsec >= 1000000000L) {")
    A("\t\tt->tv_nsec -= 1000000000L;")
    A("\t\tt->tv_sec += 1;")
    A("\t}")
    A("}")
    A("")

    # 每阶段的包装函数（调用表达式可能带参数，不能直接用函数指针）
    A("/* 阶段包装：调用表达式可以带实参 */")
    for s in stage_names:
        A("static void call_%s(void) { %s; }" % (c_ident(s), calls[s]))
    A("")
    A("struct stage_ent { const char *name; const char *series; void (*fn)(void); };")
    A("static const struct stage_ent kStages[MAX_STAGES] = {")
    for s in stage_names:
        A('\t{ "%s", "exec_%s", call_%s },'
          % (s, c_ident(s), c_ident(s)))
    A("};")
    A("")
    A("struct release_ent { int n; long long phase_ns; int idx[MAX_STAGES]; };")
    A("")

    def emit_release_table(cname, rels):
        A("static const struct release_ent %s[] = {" % cname)
        for name, members, phase_ns in rels:
            idxs = ", ".join(str(stage_names.index(m)) for m in members)
            A("\t{ %d, %dLL, { %s } },   /* %s @ %d µs */"
              % (len(members), phase_ns, idxs, name, int(phase_ns / 1000)))
        A("};")
        A("")

    emit_release_table("kPlan", plan_rel)
    emit_release_table("kFlat", flat_rel)

    if args.threads:
        A("#include <pthread.h>")
        A("#ifdef __linux__")
        A("#include <sched.h>")
        A("#endif")
        A("")
        A("/* ---------- multi：真多任务部署（--threads 才生成） ----------")
        A(" * 每个阶段一个线程，按各自相位 clock_nanosleep(ABSTIME) 释放。")
        A(" * 与 plan/flat 的可比性靠三条纪律：")
        A(" *   1) 工作量同源：同样的阶段函数、同样的调用表达式；")
        A(" *   2) 同核：进程用 taskset -c 3 启动，线程继承亲和性 ——")
        A(" *      所以隔离的是「线程化 + 调度器参与」，不是核数；")
        A(" *   3) 摘要同点：末相线程在自己的阶段跑完后做 DIGEST_MIX，")
        A(" *      与 plan/flat 的「每周期结束」是同一逻辑位置，值序一致。")
        A(" * 优先级按相位递减（早相 = 高优先），控制任务最常见的配置。 */")
        A("static long g_mcycles;")
        A("static long long g_mmiss;")
        A("static struct timespec g_mt0;")
        A("static struct plc_probe_series g_thr_start[MAX_STAGES];")
        A("static struct plc_probe_series g_thr_exec[MAX_STAGES];")
        A("static struct plc_probe_series g_thr_resp;")
        A("static const char *kThrStart[MAX_STAGES] = {")
        for s in stage_names:
            A('\t"start_%s",' % c_ident(s))
        A("};")
        A("")
        A("static void *thr_body(void *arg)")
        A("{")
        A("\tint idx = (int)(intptr_t)arg;")
        A("\tlong k;")
        A("#ifdef __linux__")
        A("\tstruct sched_param sp;")
        A("\tmemset(&sp, 0, sizeof(sp));")
        A("\tsp.sched_priority = 90 - idx;\t/* 早相高优先 */")
        A("\tsched_setscheduler(0, SCHED_FIFO, &sp);")
        A("#endif")
        A("\tfor (k = 0; k < g_mcycles; k++) {")
        A("\t\tstruct timespec due = g_mt0;")
        A("\t\tlong long r, s, prev, f, r_first;")
        A("\t\tbump_ns(&due, (long long)(k + 1) * PERIOD_NS"
          " + (long long)idx * STEP_NS);")
        A("\t\tr = (long long)due.tv_sec * 1000000000LL + due.tv_nsec;")
        A("\t\tif (clock_nanosleep(CLOCK_MONOTONIC, TIMER_ABSTIME, &due, NULL) != 0)")
        A("\t\t\treturn (void *)1;")
        A("\t\ts = now_ns();")
        A("\t\tplc_probe_add(&g_thr_start[idx], s - r);")
        A("\t\tprev = s;")
        A("\t\tkStages[idx].fn();")
        A("\t\tf = now_ns();")
        A("\t\tplc_probe_add(&g_thr_exec[idx], f - prev);")
        A("\t\tif (idx == MAX_STAGES - 1) {")
        A("\t\t\tr_first = r - (long long)idx * STEP_NS;")
        A("\t\t\tplc_probe_add(&g_thr_resp, f - r_first);")
        A("\t\t\tif (f - r_first > DEADLINE_NS)")
        A("\t\t\t\tg_mmiss++;")
        if args.digest_var:
            for v in args.digest_var:
                A("\t\t\tDIGEST_MIX(%s);" % v)
        A("\t\t}")
        A("\t}")
        A("\treturn NULL;")
        A("}")
        A("")
        A("static int run_multi(long cycles)")
        A("{")
        A("\tpthread_t tid[MAX_STAGES];")
        A("\tint i;")
        A("\tg_mcycles = cycles;")
        A("\tfor (i = 0; i < MAX_STAGES; i++) {")
        A("\t\tplc_probe_reset(&g_thr_start[i], kThrStart[i]);")
        A("\t\tplc_probe_reset(&g_thr_exec[i], kStages[i].series);")
        A("\t}")
        A("\tplc_probe_reset(&g_thr_resp, \"response\");")
        A("\tif (clock_gettime(CLOCK_MONOTONIC, &g_mt0) != 0)")
        A("\t\treturn 1;")
        A("\tbump_ns(&g_mt0, PERIOD_NS);")
        A("\tfor (i = 0; i < MAX_STAGES; i++)")
        A("\t\tif (pthread_create(&tid[i], NULL, thr_body,"
          " (void *)(intptr_t)i) != 0)")
        A("\t\t\treturn 1;")
        A("\tfor (i = 0; i < MAX_STAGES; i++) {")
        A("\t\tvoid *ret;")
        A("\t\tpthread_join(tid[i], &ret);")
        A("\t\tif (ret != NULL)")
        A("\t\t\treturn 1;")
        A("\t}")
        A("\tprintf(\"\\n# mode: multi  threads=%d  cycles=%ld\\n\","
          " MAX_STAGES, cycles);")
        A("\tplc_probe_head(PERIOD_NS, DEADLINE_NS, (unsigned long long)cycles);")
        A("\tfor (i = 0; i < MAX_STAGES; i++) {")
        A("\t\tplc_probe_line(&g_thr_start[i]);")
        A("\t\tplc_probe_line(&g_thr_exec[i]);")
        A("\t}")
        A("\tplc_probe_line(&g_thr_resp);")
        A("\tprintf(\"# deadline_miss: %lld/%ld (multi, 末相口径)\\n\","
          " g_mmiss, cycles);")
        if args.digest_var:
            A("\tprintf(\"# digest: %08x\\n\", g_digest);")
        A("\treturn 0;")
        A("}")
        A("")

    A("static int run_once(const char *mode, long cycles, int trace)")
    A("{")
    A("\tconst struct release_ent *rel;")
    A("\tint nrel, i, k, j;")
    A("\tstruct timespec next;")
    A("\tlong long misses = 0, overruns = 0;")
    A("\tlong long tr_seen = 0;")
    A("")
    A("\t/* 同一进程连跑 plan/flat 时必须回到编译期初值，否则 digest 不可比 */")
    A("\tloop_reset();")
    if args.digest_var:
        A("\tg_digest = 2166136261u;")
    A("")
    A('\tif (strcmp(mode, "flat") == 0) {')
    A("\t\trel = kFlat;")
    A("\t\tnrel = (int)(sizeof(kFlat) / sizeof(kFlat[0]));")
    A("\t} else {")
    A("\t\trel = kPlan;")
    A("\t\tnrel = (int)(sizeof(kPlan) / sizeof(kPlan[0]));")
    A("\t}")
    A("")
    A("\tplc_probe_reset(&g_start, \"start_lat\");")
    A("\tplc_probe_reset(&g_work, \"exec\");")
    A("\tplc_probe_reset(&g_span, \"span\");")
    A("\tplc_probe_reset(&g_resp, \"response\");")
    A("\tfor (i = 0; i < MAX_STAGES; i++) {")
    A("\t\tif (i < %d) {" % n_stage)
    A("\t\t\tplc_probe_reset(&g_exec_stage[i], kStages[i].series);")
    A("\t\t\tplc_probe_reset(&g_instant[i], kStages[i].name);")
    A("\t\t} else {")
    A("\t\t\tplc_probe_reset(&g_exec_stage[i], \"unused\");")
    A("\t\t\tplc_probe_reset(&g_instant[i], \"unused\");")
    A("\t\t}")
    A("\t}")
    A("")
    A("\tif (clock_gettime(CLOCK_MONOTONIC, &next) != 0)")
    A("\t\treturn 1;")
    A("")
    A("\tif (trace) {")
    A("\t\tlong long rel_total = (long long)cycles * nrel;")
    A("\t\tg_tr_stride = rel_total > (long long)KF_TRACE_CAP")
    A("\t\t\t? (unsigned long)((rel_total + KF_TRACE_CAP - 1) / KF_TRACE_CAP)")
    A("\t\t\t: 1;")
    A("\t}")
    A("")
    A("\tfor (k = 0; k < cycles; k++) {")
    A("\t\tlong long r_first = 0, s_first = 0, f_last = 0, work = 0;")
    A("")
    A("\t\tbump_ns(&next, PERIOD_NS);")
    A("\t\tfor (j = 0; j < nrel; j++) {")
    A("\t\t\tstruct timespec due = next;")
    A("\t\t\tlong long r, s, prev;")
    A("\t\t\tint q;")
    A("")
    A("\t\t\t/* 第 j 次释放：用方案里的绝对相位，不是组序号×step */")
    A("\t\t\tbump_ns(&due, rel[j].phase_ns);")
    A("\t\t\tr = (long long)due.tv_sec * 1000000000LL + due.tv_nsec;")
    A("\t\t\tif (clock_nanosleep(CLOCK_MONOTONIC, TIMER_ABSTIME, &due, NULL) != 0)")
    A("\t\t\t\treturn 1;")
    A("\t\t\ts = now_ns();")
    A("\t\t\tplc_probe_add(&g_start, s - r);")
    A("\t\t\tif (trace) {")
    A("\t\t\t\tkf_fine_add(s - r);")
    A("\t\t\t\tif ((unsigned long)(tr_seen % (long long)g_tr_stride) == 0")
    A("\t\t\t\t    && g_tr_n < KF_TRACE_CAP)")
    A("\t\t\t\t\tg_tr[g_tr_n++] = (int32_t)(s - r);")
    A("\t\t\t\ttr_seen++;")
    A("\t\t\t}")
    A("\t\t\tif (j == 0) { r_first = r; s_first = s; }")
    A("")
    A("\t\t\tprev = s;")
    A("\t\t\tfor (q = 0; q < rel[j].n; q++) {")
    A("\t\t\t\tint idx = rel[j].idx[q];")
    A("\t\t\t\tlong long f;")
    A("\t\t\t\tkStages[idx].fn();")
    A("\t\t\t\tf = now_ns();")
    A("\t\t\t\tplc_probe_add(&g_exec_stage[idx], f - prev);")
    A("\t\t\t\tplc_probe_add(&g_instant[idx], f - r_first);")
    A("\t\t\t\twork += f - prev;")
    A("\t\t\t\tprev = f;")
    A("\t\t\t}")
    A("\t\t\tf_last = prev;")
    A("\t\t}")
    A("")
    A("\t\tplc_probe_add(&g_work, work);\t\t/* 真实工作量 */")
    A("\t\tplc_probe_add(&g_span, f_last - s_first);\t/* 含空等 */")
    A("\t\tplc_probe_add(&g_resp, f_last - r_first);")
    if args.digest_var:
        for v in args.digest_var:
            A("\t\tDIGEST_MIX(%s);" % v)
    A("\t\tif (f_last - r_first > DEADLINE_NS)")
    A("\t\t\tmisses++;")
    A("\t\tif (work > PERIOD_NS)")
    A("\t\t\toverruns++;")
    A("\t}")
    A("")
    A("\tprintf(\"\\n# mode: %s  releases_per_period=%d  cycles=%ld\\n\",")
    A("\t       mode, nrel, cycles);")
    A("\tplc_probe_head(PERIOD_NS, DEADLINE_NS, (unsigned long long)cycles);")
    A("\tplc_probe_line(&g_start);")
    A("\tplc_probe_line(&g_work);")
    A("\tplc_probe_line(&g_span);")
    A("\tplc_probe_line(&g_resp);")
    A("\tprintf(\"# deadline_miss: %lld/%ld (%s)\\n\", misses, cycles,")
    A("\t       misses ? \"FAIL\" : \"none\");")
    A("\tprintf(\"# exec_overrun: %lld/%ld\\n\", overruns, cycles);")
    A("\tif (trace)")
    A("\t\tkf_trace_dump(cycles, misses);")
    if args.digest_var:
        A("\tprintf(\"# digest: %08x\\n\", g_digest);")
    A("\tfor (i = 0; i < %d; i++) {" % n_stage)
    A("\t\tplc_probe_line(&g_exec_stage[i]);")
    A('\t\tprintf("# instant_%s_us: min=%.3f avg=%.3f p50=%lu max=%.3f\\n",')
    A("\t\t       kStages[i].name,")
    A("\t\t       g_instant[i].min_ns / 1000.0,")
    A("\t\t       (g_instant[i].n ? (g_instant[i].sum_ns / 1000.0) / g_instant[i].n : 0),")
    A("\t\t       plc_probe_pctl(&g_instant[i], 500000),")
    A("\t\t       g_instant[i].max_ns / 1000.0);")
    A("\t}")
    A("\tplc_probe_hist(&g_start);")
    A("\tplc_probe_hist(&g_resp);")
    A("\tg_last_misses = misses;")
    A("\treturn 0;")
    A("}")
    A("")

    A("#ifdef __NuttX__")
    A('#include "ecos_shm_cmd.h"')
    A("#include <unistd.h>")
    A("extern void up_invalidate_dcache(uintptr_t start, uintptr_t end);")
    A("extern void up_clean_dcache(uintptr_t start, uintptr_t end);")
    A("")
    A("static int shmwait(void)")
    A("{")
    A("\tvolatile uint32_t *shm = (volatile uint32_t *)(ECOS_SHM_BASE + ECOS_SHM_OFF);")
    A("\tuintptr_t base = (uintptr_t)shm;")
    A("\tuintptr_t end = base + ECOS_SHM_WORDS * 4;")
    A("\tprintf(\"# shmwait: polling IVSHMEM @ 0x%08x\\n\",")
    A("\t       (unsigned)(ECOS_SHM_BASE + ECOS_SHM_OFF));")
    A("\tfor (;;) {")
    A("\t\tuint32_t mode_id, cycles;")
    A("\t\tconst char *mode;")
    A("\t\tint rc;")
    A("")
    A("\t\tup_invalidate_dcache(base, end);")
    A("\t\tif (shm[ECOS_W_MAGIC] != ECOS_SHM_MAGIC ||")
    A("\t\t    shm[ECOS_W_CMD] != ECOS_CMD_RUN) {")
    A("\t\t\tusleep(1000);")
    A("\t\t\tcontinue;")
    A("\t\t}")
    A("\t\tmode_id = shm[ECOS_W_MODE];")
    A("\t\tcycles = shm[ECOS_W_CYCLES];")
    A("\t\tshm[ECOS_W_CMD] = ECOS_CMD_IDLE;")
    A("\t\tshm[ECOS_W_STATUS] = ECOS_ST_RUNNING;")
    A("\t\tup_clean_dcache(base, end);")
    A("\t\tmode = (mode_id == ECOS_MODE_FLAT) ? \"flat\" : \"plan\";")
    A("\t\tif (cycles == 0 || cycles > 3600000u)")
    A("\t\t\tcycles = 1000;")
    A("\t\trc = run_once(mode, (long)cycles, 0);")
    A("\t\tshm[ECOS_W_DIGEST] = 0;")
    if args.digest_var:
        A("\t\tshm[ECOS_W_DIGEST] = g_digest;")
    A("\t\tshm[ECOS_W_RESP_P50] = (uint32_t)plc_probe_pctl(&g_resp, 500000);")
    A("\t\tshm[ECOS_W_RESP_MAX] = (uint32_t)(g_resp.max_ns / 1000ull);")
    A("\t\tshm[ECOS_W_START_P50] = (uint32_t)plc_probe_pctl(&g_start, 500000);")
    A("\t\tshm[ECOS_W_MISS] = (uint32_t)g_last_misses;")
    A("\t\tshm[ECOS_W_EXEC_P50] = (uint32_t)plc_probe_pctl(&g_work, 500000);")
    A("\t\tshm[ECOS_W_NREL] = (mode_id == ECOS_MODE_FLAT) ? MAX_STAGES : (int)(sizeof(kPlan)/sizeof(kPlan[0]));")
    A("\t\tshm[ECOS_W_STATUS] = rc ? ECOS_ST_ERROR : ECOS_ST_DONE;")
    A("\t\tup_clean_dcache(base, end);")
    A("\t}")
    A("\treturn 0;")
    A("}")
    A("#endif")
    A("")
    A("int %s(int argc, char **argv)" % args.entry)
    A("{")
    A('\tconst char *mode = argc > 1 ? argv[1] : "plan";')
    A("\tlong cycles = argc > 2 ? atol(argv[2]) : %dL;" % args.cycles)
    A("\tint trace = (argc > 3 && strcmp(argv[3], \"trace\") == 0);")
    A('\tif (strcmp(mode, "shmwait") == 0) {')
    A("#ifdef __NuttX__")
    A("\t\treturn shmwait();")
    A("#else")
    A("\t\tfprintf(stderr, \"shmwait 只在 NuttX inmate 上有意义\\n\");")
    A("\t\treturn 2;")
    A("#endif")
    A("\t}")
    if args.threads:
        A('\tif (strcmp(mode, "multi") == 0)')
        A("\t\treturn run_multi(cycles);")
    A("\treturn run_once(mode, cycles, trace);")
    A("}")

    with io.open(args.out, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(L) + "\n")
    print("写出 %s（plan %d 次释放/周期，flat %d 次/周期，%d 阶段）"
          % (args.out, n_rel, n_stage, n_stage))
    return 0


if __name__ == "__main__":
    sys.exit(main())
