#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""外部计时对齐：把逻辑分析仪测到的 GPIO 边沿与内核样本里的 ktime_get 时刻配对。

为什么要做这件事
----------------
`t_after_ns - nominal_ns` 这个"偏差"完全由本机时钟自证：计时点、名义时刻、采样
时间戳都来自同一个 arch_timer。若 ktime_get() 本身有系统性偏差或读取抖动，这条
链路是查不出来的。逻辑分析仪用的是另一套晶振和采样时钟，它记录的边沿时刻与软件
时间戳的关系只能是

    T_LA = a · t_SW + b

- a 偏离 1 的幅度 = 两颗晶振的频差（ppm），说明"两台仪器的时间尺度不同"；
- b = 固定时移（触发起点 + 打点开销），本身不影响结论；
- 拟合残差 = 单次对齐的不确定度，也就是"软件时间戳到底忠实到什么程度"。

判据不是比某一个点，而是看残差是否落在采样量化噪声的量级里。采样率 fs 的量化
噪声标准差约为 (1/fs)/sqrt(12)；50 MHz 对应 ~5.8 ns。若实测残差 RMS 与这个下限
同量级，就说明软件时间戳没有可检测的额外抖动。

配对方法
--------
模块 init 时会先打一个 100 µs 宽的同步脉冲，之后立刻启动定时器，因此同步脉冲
之后第一个窄脉冲就是日志里的第 1 条样本。这样不依赖两边时钟先同步——这正是
"两独立时钟"能互证的前提。

用法
----
    python analyze_gpio_mark__外部计时对齐.py --vcd capture.vcd --samples s.csv
    python analyze_gpio_mark__外部计时对齐.py --csv capture.csv --samples s.csv
    # 可选：--fs 50e6 指定采样率（CSV 无时间列时必须给）
"""
from __future__ import print_function

import argparse
import csv
import json
import os
import re
import sys


# ---------------------------------------------------------------- VCD 解析
def _parse_timescale(tok_num, tok_unit):
    unit = {"s": 1e9, "ms": 1e6, "us": 1e3, "ns": 1.0, "ps": 1e-3, "fs": 1e-6}
    return float(tok_num) * unit.get(tok_unit.lower(), 1.0)


def read_vcd(path):
    """返回 (跳变列表[(t_ns, level)], 通道名列表, timescale_ns)。流式，适合大文件。"""
    events = []
    names = {}
    scale = 1.0
    cur = 0.0
    with open(path, "r", errors="replace") as f:
        # $timescale 可能跨行，先按行拼接关键段
        pending = ""
        for line in f:
            s = line.strip()
            if not s:
                continue
            if s.startswith("$timescale") or pending:
                pending += " " + s
                m = re.search(r"\$timescale\s+(\d+)\s*([a-zA-Z]+)\s*\$end", pending)
                if m:
                    scale = _parse_timescale(m.group(1), m.group(2))
                    pending = ""
                elif len(pending) > 200:
                    pending = ""
                continue
            if s.startswith("$var"):
                p = s.split()
                # $var wire 1 ! CH0 $end
                if len(p) >= 5:
                    names[p[3]] = p[4]
                continue
            if s.startswith("$"):
                continue
            if s.startswith("#"):
                try:
                    cur = float(s[1:]) * scale
                except ValueError:
                    pass
                continue
            # 标量值变化：0! / 1! （可能一行多个）
            for ch, lv in re.findall(r"([01])(\S+)", s):
                events.append((cur, int(ch), names.get(lv, lv)))
    return events, scale


def edges_from_events(events, channel=None):
    """把跳变序列转成 (rise/fell) 边沿列表；channel 为 None 时取第一个通道。"""
    if channel is not None:
        events = [e for e in events if e[2] == channel]
    if not events:
        return []
    out = []
    prev = None
    for t, lv, _nm in events:
        if prev is None:
            prev = lv
            continue
        if lv != prev:
            out.append((t, "rise" if lv == 1 else "fall"))
            prev = lv
    return out


# ---------------------------------------------------------------- CSV 解析
def read_csv_levels(path, fs):
    """读 DSView 导出的逐采样 CSV，返回边沿列表。只保留跳变，不存全量。

    兼容两种表头：带 Time/时间列（单位 s），或不带（用 fs 推算）。
    """
    edges = []
    prev = None
    with open(path, "r", errors="replace", newline="") as f:
        rd = csv.reader(f)
        header = next(rd, None)
        if header is None:
            return []
        has_time = bool(header) and re.search(r"time|时间", header[0], re.I)
        ch_col = 1 if len(header) > 1 else 0
        for i, row in enumerate(rd):
            if not row or len(row) <= ch_col:
                continue
            try:
                lv = int(float(row[ch_col]))
            except ValueError:
                continue
            t_ns = float(row[0]) * 1e9 if has_time else i * (1e9 / fs)
            if prev is None:
                prev = lv
                continue
            if lv != prev:
                edges.append((t_ns, "rise" if lv == 1 else "fall"))
                prev = lv
    return edges


# ---------------------------------------------------------------- 配对
def split_pulses(edges):
    """把边沿配成脉冲：[(t_rise, t_fall, width_ns)]。"""
    pulses = []
    rise = None
    for t, kind in edges:
        if kind == "rise":
            rise = t
        elif rise is not None:
            pulses.append((rise, t, t - rise))
            rise = None
    return pulses


def find_sync(pulses, min_width_ns=50000.0):
    """同步脉冲 = 最宽的那个高电平（100 µs），返回其索引。"""
    if not pulses:
        return -1
    idx = max(range(len(pulses)), key=lambda i: pulses[i][2])
    return idx if pulses[idx][2] >= min_width_ns else -1


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--vcd")
    ap.add_argument("--csv")
    ap.add_argument("--samples", required=True, help="let_log_dump 导出的 samples.csv")
    ap.add_argument("--channel", default=None, help="VCD 通道名，如 CH0")
    ap.add_argument("--fs", type=float, default=50e6, help="采样率（CSV 无时间列时用）")
    ap.add_argument("--out", default=None)
    ap.add_argument("--sync-min-us", type=float, default=50.0)
    args = ap.parse_args()

    if not args.vcd and not args.csv:
        sys.exit("必须给 --vcd 或 --csv")

    # 1) 波形 → 边沿
    if args.vcd:
        ev, scale = read_vcd(args.vcd)
        edges = edges_from_events(ev, args.channel)
    else:
        edges = read_csv_levels(args.csv, args.fs)
    if not edges:
        sys.exit("波形里没有边沿：检查通道选择或触发设置")

    pulses = split_pulses(edges)
    si = find_sync(pulses, args.sync_min_us * 1000.0)
    if si < 0:
        sys.exit("没找到同步脉冲（应为一个 ~100 µs 宽的高电平）；"
                 "确认抓到了 insmod 那一刻，或放宽 --sync-min-us")

    data_pulses = pulses[si + 1:]

    # 2) 样本 → 只有 ok 且按时间排序
    rows = []
    with open(args.samples, "r", errors="replace", newline="") as f:
        for r in csv.DictReader(f):
            if r.get("status_name") not in (None, "ok"):
                continue
            rows.append(r)
    if not rows:
        sys.exit("样本为空")
    rows.sort(key=lambda r: int(r["t_before_ns"]))

    n = min(len(rows), len(data_pulses))
    if n < 10:
        sys.exit("可配对的点太少（%d）：波形窗口太短？" % n)

    # 3) 线性拟合 T_LA = a·t_SW + b（都以首点为原点，避免大数相减丢精度）
    t_sw0 = int(rows[0]["t_before_ns"])
    la0 = data_pulses[0][0]
    xs = [(int(rows[k]["t_before_ns"]) - t_sw0) for k in range(n)]
    ys = [(data_pulses[k][0] - la0) for k in range(n)]
    mx = sum(xs) / n
    my = sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    a = sxy / sxx if sxx else 1.0
    b = my - a * mx
    resid = [y - (a * x + b) for x, y in zip(xs, ys)]
    rms = (sum(r * r for r in resid) / n) ** 0.5
    rmax = max(abs(r) for r in resid)

    # 4) 脉宽互证：LA 脉宽 vs 软件 body
    w_la = [data_pulses[k][2] for k in range(n)]
    w_sw = [(int(rows[k]["t_after_ns"]) - int(rows[k]["t_before_ns"])) for k in range(n)]
    d = sorted(l - s for l, s in zip(w_la, w_sw))
    overhead = d[len(d) // 2]

    # 5) 周期栅格：LA 侧相邻脉冲间隔（应严格等于 1 个相位差）
    gaps = sorted(data_pulses[k + 1][0] - data_pulses[k][0] for k in range(min(n, len(data_pulses)) - 1))

    quant = (1e9 / args.fs) / (12 ** 0.5)
    rep = {
        "n_pairs": n,
        "fit": {
            "slope": a,
            "ppm": (a - 1.0) * 1e6,
            "offset_ns": b,
            "resid_rms_ns": rms,
            "resid_max_ns": rmax,
            "quant_floor_ns": quant,
            "resid_over_floor": (rms / quant) if quant else None,
        },
        "pulse_width": {
            "la_median_ns": w_la[len(w_la) // 2],
            "sw_median_ns": w_sw[len(w_sw) // 2],
            "median_diff_ns": overhead,
            "diff_spread_ns": d[-1] - d[0] if d else None,
        },
        "interval": {
            "median_ns": gaps[len(gaps) // 2] if gaps else None,
            "min_ns": gaps[0] if gaps else None,
            "max_ns": gaps[-1] if gaps else None,
        },
        "samples_used": rows[0].get("cycle_id"),
        "first_op": rows[0].get("op_name"),
    }

    print("== 外部计时对齐（%d 对）==" % n)
    print("  斜率 a = %.9f  → 两时钟频差 %+.2f ppm" % (a, (a - 1.0) * 1e6))
    print("  固定时移 b = %.1f ns（含触发偏移与打点开销，不影响结论）" % b)
    print("  残差 RMS = %.2f ns / max = %.2f ns（采样量化下限 %.2f ns，比值 %.2f）"
          % (rms, rmax, quant, (rms / quant) if quant else 0))
    print("  脉宽：LA 中位 %.0f ns，软件 body 中位 %.0f ns，固定差 %.0f ns（极差 %.0f）"
          % (rep["pulse_width"]["la_median_ns"], rep["pulse_width"]["sw_median_ns"],
             overhead, rep["pulse_width"]["diff_spread_ns"] or 0))
    if gaps:
        print("  脉冲间隔：中位 %.0f ns，range [%.0f, %.0f]"
              % (rep["interval"]["median_ns"], gaps[0], gaps[-1]))

    out = args.out or os.path.join(os.path.dirname(os.path.abspath(args.samples)),
                                   "gpio_align.json")
    with open(out, "w", encoding="utf-8") as f:
        json.dump(rep, f, ensure_ascii=False, indent=2)
    print("  → %s" % out)


if __name__ == "__main__":
    main()
