#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""plot_multitask_trace__多任务逐拍出图.py — 从逐拍轨迹环出三张图

输入：run_paper_multitask__论文多任务.sh 产出的 *.trace（两臂同一份环、同一套列）
    # seq job release_ns dispatch_ns finish_ns
    0 0 123456789 123456790 123456800
    ...
  job 0 = supervisor（1 ms 主周期）；其余 5 个是 5/10/20/100/500 ms 控制 job。

由三个时间戳定义两类量（不额外取时钟，见 plc_let__LET.h 注释）：
    late = dispatch − release    唤醒路径：定时器到期 → 线程真正跑到
    exec = finish − dispatch     job 体 + 同拍前面 job 的排队

三张图：
  fig1_late_series   四格（基线 × 负载）× 每轮一条线：主周期 late 随时间的演变
                     （1 s 桶取桶内 p99 与 max，画 max 用细线、p99 用粗线）
  fig2_tail_bars     四格的 p50/p90/p99/p99.9/max（log y），两基线并排
  fig3_run_spread    逐轮 p50 与 p99.9 散点 + 跨轮中位与极差（跨轮波动 vs 格子间差异）

统计纪律（与 §5.9–§5.11 一致）：
  · 跨轮只报中位数与极差，不报均值；
  · max 与 p99.9 是两种不同风险，不合并成"代表值"，也不跨臂做单一倍数结论；
  · 图内文字用英文（板上 matplotlib 无中文字体），解释写文档。

用法：
  python3 plot_multitask_trace__多任务逐拍出图.py \
      --dir results/paper/multitask -o results/paper/multitask/figs_mt
"""
from __future__ import annotations

import argparse
import glob
import math
import os
import re
import statistics as st

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt

BASE_STYLE = {
    "userspace": ("userspace (SCHED_FIFO)", "#4C72B0"),
    "fused": ("fused .ko (SCHED_FIFO)", "#C44E52"),
    "fused_cfs": ("fused .ko (SCHED_OTHER)", "#8C8C8C"),
}
BASES = ["userspace", "fused", "fused_cfs"]
KINDS = ["soak", "stress"]
KIND_LABEL = {"soak": "soak (quiet L2)", "stress": "stress (hackbench + L1)"}
PAT = re.compile(r"_(userspace|fused_cfs|fused)_(soak|stress)_r(\d+)\.trace$")


# ---------------------------------------------------------------- 读入
def read_trace(path: str, job: int) -> list[tuple[float, float, float]]:
    """返回 [(t_s, late_us, exec_us)]，只保留指定 job（默认 supervisor）。"""
    rows: list[tuple[int, int, int]] = []
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            if not line or line[0] == "#":
                continue
            p = line.split()
            if len(p) != 5:
                continue
            try:
                j = int(p[1])
                rel, disp, fin = int(p[2]), int(p[3]), int(p[4])
            except ValueError:
                continue
            if j != job:
                continue
            rows.append((rel, disp, fin))
    if not rows:
        return []
    t0 = rows[0][0]
    return [((rel - t0) / 1e9, (disp - rel) / 1e3, (fin - disp) / 1e3)
            for rel, disp, fin in rows]


def pct(vals: list[float], q: float) -> float:
    """nearest-rank 分位（与板上汇总脚本同口径，不做插值）。"""
    if not vals:
        return float("nan")
    s = sorted(vals)
    k = max(0, min(len(s) - 1, math.ceil(q / 100.0 * len(s)) - 1))
    return s[k]


def bucket(series, sec: float = 1.0):
    """按秒分桶，返回 (桶中心时刻数组, p99 数组, max 数组)。"""
    buckets: dict[int, list[float]] = {}
    for t, late, _ in series:
        buckets.setdefault(int(t // sec), []).append(late)
    xs = [(k + 0.5) * sec for k in sorted(buckets)]
    p99 = [pct(buckets[k], 99) for k in sorted(buckets)]
    mx = [max(buckets[k]) for k in sorted(buckets)]
    return xs, p99, mx


# ---------------------------------------------------------------- 图 1
def fig_series(data, out: str):
    fig, axes = plt.subplots(len(KINDS), len(BASES), figsize=(15.6, 7.0),
                             sharey=True, squeeze=False)
    for r, kind in enumerate(KINDS):
        for c, base in enumerate(BASES):
            ax = axes[r][c]
            label, color = BASE_STYLE[base]
            runs = data.get((base, kind), [])
            for i, series in enumerate(runs):
                if not series:
                    continue
                xs, p99, mx = bucket(series)
                ax.plot(xs, mx, lw=0.7, alpha=0.45, color=color)
                ax.plot(xs, p99, lw=1.6, alpha=0.95, color=color,
                        label=f"run{i} p99" if i == 0 else None)
            ax.set_title(f"{label} · {KIND_LABEL[kind]}", fontsize=9)
            ax.grid(alpha=0.3, ls=":")
            ax.set_yscale("log")
            if r == len(KINDS) - 1:
                ax.set_xlabel("time since start (s)")
            if c == 0:
                ax.set_ylabel("supervisor release_late (µs, log)")
    fig.suptitle("Per-cycle wake-up latency over time (thin = per-second max, bold = per-second p99)",
                 fontsize=11)
    fig.tight_layout(rect=(0, 0, 1, 0.95))
    fig.savefig(out, dpi=140)
    plt.close(fig)


# ---------------------------------------------------------------- 图 2
def fig_tail(data, out: str):
    qs = [("p50", 50), ("p90", 90), ("p99", 99), ("p99.9", 99.9), ("max", 100)]
    fig, axes = plt.subplots(len(KINDS), len(BASES), figsize=(15.6, 6.4),
                             sharey=True, squeeze=False)
    for i, kind in enumerate(KINDS):
        for j, base in enumerate(BASES):
            ax = axes[i][j]
            label, color = BASE_STYLE[base]
            runs = data.get((base, kind), [])
            vals = []
            for _, q in qs:
                per_run = [pct([late for _, late, _ in s], q) for s in runs if s]
                vals.append(st.median(per_run) if per_run else float("nan"))
            xs = range(len(qs))
            ax.bar(list(xs), vals, color=color, alpha=0.85, width=0.62)
            for k, v in zip(xs, vals):
                if not math.isnan(v):
                    ax.annotate(f"{v:.1f}" if v < 100 else f"{v:.0f}",
                                (k, v), textcoords="offset points", xytext=(0, 3),
                                ha="center", fontsize=7.5)
            ax.set_xticks(list(xs))
            ax.set_xticklabels([n for n, _ in qs], fontsize=8)
            ax.set_yscale("log")
            ax.grid(alpha=0.3, axis="y", ls=":")
            ax.set_title(f"{label} · {kind}", fontsize=9)
            if j == 0:
                ax.set_ylabel("release_late (µs, log)")
    fig.suptitle("Tail of per-cycle wake-up latency (median over runs)", fontsize=11)
    fig.tight_layout(rect=(0, 0, 1, 0.94))
    fig.savefig(out, dpi=140)
    plt.close(fig)


# ---------------------------------------------------------------- 图 3
def fig_spread(data, out: str):
    fig, axes = plt.subplots(1, 2, figsize=(12.6, 4.2))
    cells = [(b, k) for k in KINDS for b in BASES]
    for ax, (name, q) in zip(axes, (("p50", 50), ("p99.9", 99.9))):
        for i, (base, kind) in enumerate(cells):
            label, color = BASE_STYLE[base]
            runs = data.get((base, kind), [])
            ys = [pct([late for _, late, _ in s], q) for s in runs if s]
            if not ys:
                continue
            x = i
            ax.scatter([x] * len(ys), ys, s=34, color=color, alpha=0.9,
                       edgecolor="none", zorder=3)
            med = st.median(ys)
            ax.plot([x - 0.07, x + 0.07], [med, med], color=color, lw=2.2, zorder=4)
            ax.annotate(f"{med:.2f}", (x, med), textcoords="offset points",
                        xytext=(12, 0), fontsize=7.5, color=color)
            if len(ys) > 1:
                ax.annotate(f"{min(ys):.1f}–{max(ys):.1f}", (x, max(ys)),
                            textcoords="offset points", xytext=(12, 4),
                            fontsize=7, color=color, alpha=0.8)
        ax.set_xticks(range(len(cells)))
        ax.set_xticklabels([f"{k}\n{b}" for b, k in cells], fontsize=7.5)
        ax.set_yscale("log")
        ax.grid(alpha=0.3, axis="y", ls=":")
        ax.set_title(f"supervisor {name} per run", fontsize=10)
        ax.set_ylabel("release_late (µs, log)")
    fig.suptitle("Run-to-run spread (dots = runs, bar = median, label = range)", fontsize=11)
    fig.tight_layout(rect=(0, 0, 1, 0.93))
    fig.savefig(out, dpi=140)
    plt.close(fig)


# ---------------------------------------------------------------- 汇总表
def write_csv(data, path: str):
    with open(path, "w", encoding="utf-8") as f:
        f.write("baseline,kind,run,n,p50_us,p90_us,p99_us,p999_us,max_us,"
                "exec_p50_us,exec_p99_us\n")
        for (base, kind), runs in sorted(data.items()):
            for i, series in enumerate(runs, 1):
                if not series:
                    continue
                late = [v for _, v, _ in series]
                ex = [e for _, _, e in series]
                f.write(f"{base},{kind},{i},{len(late)},"
                        f"{pct(late,50):.3f},{pct(late,90):.3f},{pct(late,99):.3f},"
                        f"{pct(late,99.9):.3f},{max(late):.3f},"
                        f"{pct(ex,50):.3f},{pct(ex,99):.3f}\n")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", default="results/paper/multitask")
    ap.add_argument("-o", "--out", default=None)
    ap.add_argument("--job", type=int, default=0, help="job 下标（0=supervisor）")
    a = ap.parse_args()

    out = a.out or os.path.join(a.dir, "figs_mt")
    os.makedirs(out, exist_ok=True)

    data: dict[tuple[str, str], list] = {}
    for path in sorted(glob.glob(os.path.join(a.dir, "*.trace"))):
        m = PAT.search(os.path.basename(path))
        if not m:
            continue
        base, kind, _run = m.group(1), m.group(2), m.group(3)
        series = read_trace(path, a.job)
        if not series:
            print(f"⚠️ 空轨迹，跳过: {path}")
            continue
        data.setdefault((base, kind), []).append(series)
        print(f"  {os.path.basename(path):55s} {len(series):7d} 拍 "
              f"late p50={pct([v for _, v, _ in series],50):.2f}µs "
              f"p99.9={pct([v for _, v, _ in series],99.9):.2f}µs")

    if not data:
        print("❌ 没找到 *.trace；先跑 run_paper_multitask__论文多任务.sh")
        return 1

    csv_path = os.path.join(out, "multitask_trace_summary.csv")
    write_csv(data, csv_path)
    fig_series(data, os.path.join(out, "fig1_late_series.png"))
    fig_tail(data, os.path.join(out, "fig2_tail_bars.png"))
    fig_spread(data, os.path.join(out, "fig3_run_spread.png"))
    print(f"\n→ {csv_path}\n→ {out}/fig1_late_series.png\n"
          f"→ {out}/fig2_tail_bars.png\n→ {out}/fig3_run_spread.png")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
