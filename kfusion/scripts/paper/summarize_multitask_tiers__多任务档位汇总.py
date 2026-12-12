#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""summarize_multitask_tiers__多任务档位汇总.py — 5 档同核干扰下的三臂汇总

输入：run_paper_multitask__论文多任务.sh 产出（MEASURE_KINDS=tier_<label>）
    <STAMP>_<arm>_tier_<label>_r<N>.trace
    # seq job release_ns dispatch_ns finish_ns

只统计 job 0（supervisor，1 ms 主周期）：它是唯一每拍都跑、且决定控制回路时序的 job。
    late = dispatch − release    唤醒路径（定时器到期 → 线程真正跑到）
    exec = finish − dispatch     job 体 + 同拍排队

输出：
    表 1  每臂 × 每档的 late 分位（跨轮中位）与 exec p50
    表 2  相对同臂 tier_none 的倍数（回答"哪一档开始变坏"）
    表 3  fused / userspace 的比值随档位的变化（回答"内核化的收益边界在哪"）

统计纪律（与 §5.9–§5.12 一致）：
    · 跨轮只报中位数与极差，不报均值；
    · max 与 p99.9 是两种风险，分开列，不合成"代表值"；
    · 档间比较只做同臂内相对倍数，不跨臂比绝对值。

用法：
    python3 summarize_multitask_tiers__多任务档位汇总.py \
        --dir results/paper/multitask -o results/paper/multitask/tiers_summary.md \
        [--fig results/paper/multitask/figs_mt/fig4_tier_gradient.png]
"""
from __future__ import annotations

import argparse
import glob
import math
import os
import re
import statistics as st

TIERS = ["none", "reg", "l1_32k", "l2_512k", "dram_8m"]
ARMS = ["userspace", "fused", "fused_cfs"]
ARM_LABEL = {
    "userspace": "userspace (FIFO)",
    "fused": "fused .ko (FIFO)",
    "fused_cfs": "fused .ko (OTHER)",
}
PAT = re.compile(
    r"_(userspace|fused_cfs|fused)_tier_(none|reg|l1_32k|l2_512k|dram_8m)_r(\d+)\.trace$"
)


def pct(vals: list[float], q: float) -> float:
    """最近秩分位（与出图脚本、论文口径一致）。"""
    if not vals:
        return float("nan")
    s = sorted(vals)
    k = max(0, min(len(s) - 1, math.ceil(q / 100.0 * len(s)) - 1))
    return s[k]


def read_late(path: str, job: int = 0) -> tuple[list[float], list[float]]:
    late: list[float] = []
    ex: list[float] = []
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            if not line or line[0] == "#":
                continue
            p = line.split()
            if len(p) != 5:
                continue
            try:
                j = int(p[1])
                rel, dp, fn = int(p[2]), int(p[3]), int(p[4])
            except ValueError:
                continue
            if j != job:
                continue
            late.append((dp - rel) / 1e3)
            ex.append((fn - dp) / 1e3)
    return late, ex


def collect(directory: str):
    """{(arm, tier): [ (late[], exec[]) per run ]}"""
    data: dict[tuple[str, str], list[tuple[list[float], list[float]]]] = {}
    files = sorted(glob.glob(os.path.join(directory, "*.trace")))
    for path in files:
        m = PAT.search(os.path.basename(path))
        if not m:
            continue
        arm, tier = m.group(1), m.group(2)
        late, ex = read_late(path)
        if late:
            data.setdefault((arm, tier), []).append((late, ex))
    return data, files


def cell_stats(runs) -> dict[str, float]:
    """跨轮：每轮先算分位，再取中位/极差（不比原始样本池）。"""
    out: dict[str, float] = {}
    for name, q in (("p50", 50.0), ("p99", 99.0), ("p999", 99.9), ("max", 100.0)):
        per = [pct(late, q) for late, _ in runs]
        out[name] = st.median(per)
        out[name + "_min"] = min(per)
        out[name + "_max"] = max(per)
    out["exec_p50"] = st.median([pct(ex, 50.0) for _, ex in runs]) if runs else float("nan")
    out["n"] = st.median([len(late) for late, _ in runs])
    out["runs"] = len(runs)
    return out


def fmt(v: float) -> str:
    if v != v:  # nan
        return "—"
    return f"{v:.2f}" if v < 100 else f"{v:.0f}"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", required=True, help="含 *.trace 的目录")
    ap.add_argument("-o", "--out", required=True, help="Markdown 输出路径")
    ap.add_argument("--fig", default="", help="可选：阶梯图 PNG 路径")
    args = ap.parse_args()

    data, files = collect(args.dir)
    if not data:
        print(f"❌ {args.dir} 下没有 *tier_*.trace", flush=True)
        return 1

    arms = [a for a in ARMS if any(k[0] == a for k in data)]
    tiers = [t for t in TIERS if any(k[1] == t for k in data)]
    stats = {(a, t): cell_stats(data[(a, t)]) for a in arms for t in tiers if (a, t) in data}

    lines: list[str] = []
    lines.append("# 多任务 × 同核干扰 5 档（tier）汇总\n")
    lines.append(f"- 目录：`{args.dir}`")
    lines.append(f"- 轨迹文件：{len(files)} 个，命中 {sum(len(v) for v in data.values())} 份样本")
    lines.append(f"- 统计对象：job 0（supervisor，1 ms 主周期）")
    lines.append("- late = dispatch − release；exec = finish − dispatch（单位 µs）")
    lines.append("- 跨轮口径：每轮先算分位 → 取中位；括号内为跨轮极差\n")

    lines.append("## 表 1  各档绝对值（µs，跨轮中位）\n")
    hdr = "| 臂 | 档 | 轮数 | n/轮 | late p50 | p99 | p99.9 | abs_max | exec p50 |"
    lines.append(hdr)
    lines.append("|---|---|---|---|---|---|---|---|---|")
    for a in arms:
        for t in tiers:
            s = stats.get((a, t))
            if not s:
                continue
            lines.append(
                f"| {ARM_LABEL[a]} | {t} | {s['runs']} | {s['n']:.0f} | "
                f"{fmt(s['p50'])} ({fmt(s['p50_min'])}–{fmt(s['p50_max'])}) | "
                f"{fmt(s['p99'])} | {fmt(s['p999'])} | {fmt(s['max'])} | {fmt(s['exec_p50'])} |"
            )

    lines.append("\n## 表 2  相对同臂 tier_none 的倍数（late）\n")
    lines.append("| 臂 | 档 | p50 × | p99.9 × | abs_max × |")
    lines.append("|---|---|---|---|---|")
    for a in arms:
        base = stats.get((a, "none"))
        if not base:
            continue
        for t in tiers:
            s = stats.get((a, t))
            if not s or t == "none":
                continue
            r = lambda x, y: (s[x] / y) if y and y == y and y > 0 else float("nan")
            lines.append(
                f"| {ARM_LABEL[a]} | {t} | {fmt(r('p50', base['p50']))} | "
                f"{fmt(r('p999', base['p999']))} | {fmt(r('max', base['max']))} |"
            )

    lines.append("\n## 表 3  fused / userspace 随档位的变化（内核化收益边界）\n")
    lines.append("| 档 | p50 比 | p99.9 比 | abs_max 比 | 说明 |")
    lines.append("|---|---|---|---|---|")
    for t in tiers:
        u, f = stats.get(("userspace", t)), stats.get(("fused", t))
        if not u or not f:
            continue
        ratio = lambda k: (f[k] / u[k]) if u[k] > 0 else float("nan")
        note = "内核臂更好" if ratio("p50") < 1 else "用户态更好"
        lines.append(
            f"| {t} | {fmt(ratio('p50'))} | {fmt(ratio('p999'))} | "
            f"{fmt(ratio('max'))} | {note} |"
        )

    # 判读提示：只写"看什么"，不写结论（结论由数据决定）
    lines.append("\n## 判读提示\n")
    lines.append("- 表 2 的台阶出现在哪一档，说明该档开始伤到该臂的关键路径（L1→L2 是容量台阶）。")
    lines.append("- 表 3 若随档位单调向 1 靠拢，说明内核化的收益随同核缓存压力收窄；")
    lines.append("  若某档出现翻转（>1），要在文档里明确写出条件，不能只报空载的倍数。")
    lines.append("- tier_none 与 soak 不是同一批数据：前者前后仍会跑 sat_probe 的编译与 pkill，")
    lines.append("  只能与本批其它档比，不能直接与 §5.12 的 soak 绝对值拼接。")

    os.makedirs(os.path.dirname(os.path.abspath(args.out)) or ".", exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    print("\n".join(lines))
    print(f"\n→ 已写 {args.out}", flush=True)

    if args.fig:
        try:
            import matplotlib

            matplotlib.use("Agg")
            import matplotlib.pyplot as plt
        except Exception as exc:  # noqa: BLE001
            print(f"⚠️ 无 matplotlib，跳过出图：{exc}", flush=True)
            return 0

        color = {"userspace": "#4C72B0", "fused": "#C44E52", "fused_cfs": "#8C8C8C"}
        fig, axes = plt.subplots(1, 3, figsize=(13.2, 4.0))
        xs = list(range(len(tiers)))
        for ax, (name, q) in zip(axes, (("p50", "p50"), ("p999", "p99.9"), ("max", "abs_max"))):
            for a in arms:
                ys = [stats[(a, t)][name] if (a, t) in stats else float("nan") for t in tiers]
                if all(y != y for y in ys):
                    continue
                ax.plot(xs, ys, marker="o", lw=1.8, color=color.get(a, "#333"),
                        label=ARM_LABEL[a])
                lo = [stats[(a, t)][name + "_min"] for t in tiers if (a, t) in stats]
                hi = [stats[(a, t)][name + "_max"] for t in tiers if (a, t) in stats]
                if len(lo) == len(tiers):
                    ax.fill_between(xs, lo, hi, color=color.get(a, "#333"), alpha=0.12)
            ax.set_xticks(xs)
            ax.set_xticklabels(tiers, fontsize=8, rotation=18)
            ax.set_yscale("log")
            ax.grid(alpha=0.3, ls=":")
            ax.set_title(f"supervisor {q} (µs, log)", fontsize=10)
            ax.set_ylabel("late (µs, log)")
        axes[0].legend(fontsize=8, frameon=False)
        fig.suptitle("Same-core working-set gradient (median over runs, band = min–max)",
                     fontsize=11)
        fig.tight_layout(rect=(0, 0, 1, 0.94))
        os.makedirs(os.path.dirname(os.path.abspath(args.fig)) or ".", exist_ok=True)
        fig.savefig(args.fig, dpi=140)
        plt.close(fig)
        print(f"→ 已出图 {args.fig}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
