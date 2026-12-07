#!/usr/bin/env python3
"""四组负载梯度汇总：把每档每臂的逐轮指标拉平成 CSV + 中位表。

数据来源（两个臂的产物结构不一样，必须分开读）：
  A（用户态）    $tier/A/summary.json          → per_rep[].read.p50_ns …
  B/C/D（内核）  $tier/$arm/figs/table_$arm.json → [{rep, n, read:{p50_ns}, write:{…}, skip}]

口径：跨轮报**中位与极差**，不报均值（均值被个别异常拍拉偏，见项目方法论）。
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import statistics as st
from pathlib import Path

METRICS = ("p50_ns", "p99_ns", "max_ns")
ARMS = ("A", "B", "C", "D")


def read_arm(tier: Path, arm: str) -> list[dict]:
    rows: list[dict] = []
    if arm == "A":
        p = tier / "A" / "summary.json"
        if not p.is_file():
            return rows
        doc = json.loads(p.read_text(encoding="utf-8"))
        for r in doc.get("per_rep", []):
            rows.append(
                {
                    "arm": "A",
                    "rep": r.get("rep"),
                    "n": r.get("read", {}).get("n") or r.get("n"),
                    "read": r.get("read") or {},
                    "write": r.get("write") or {},
                    "skip": r.get("n_skip"),
                }
            )
        return rows

    p = tier / arm / "figs" / f"table_{arm}.json"
    if not p.is_file():
        return rows
    for r in json.loads(p.read_text(encoding="utf-8")):
        rows.append(
            {
                "arm": arm,
                "rep": r.get("rep"),
                "n": r.get("n"),
                "read": r.get("read") or {},
                "write": r.get("write") or {},
                "skip": r.get("skip"),
            }
        )
    return rows


def med(vals):
    vals = [v for v in vals if v is not None]
    if not vals:
        return None
    return st.median(vals)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", required=True, help="梯度产物根目录（含 load_*/）")
    args = ap.parse_args()
    root = Path(args.root)

    tiers = sorted(
        (d for d in root.iterdir() if d.is_dir() and d.name.startswith("load_")),
        key=lambda d: int(d.name.split("_", 1)[1]),
    )
    if not tiers:
        print(f"没有 load_* 目录：{root}")
        return 1

    rows: list[dict] = []
    for tier in tiers:
        pct = int(tier.name.split("_", 1)[1])
        for arm in ARMS:
            for r in read_arm(tier, arm):
                rec = {"load_pct": pct, "arm": arm, "rep": r["rep"], "n": r["n"], "skip": r["skip"]}
                for op in ("read", "write"):
                    for m in METRICS:
                        v = (r[op] or {}).get(m)
                        rec[f"{op}_{m}"] = (v / 1000.0) if isinstance(v, (int, float)) else None
                rows.append(rec)

    if not rows:
        print("没有可用样本")
        return 1

    fields = ["load_pct", "arm", "rep", "n", "skip"] + [
        f"{op}_{m}" for op in ("read", "write") for m in METRICS
    ]
    csv_path = root / "four_arms_load.csv"
    with csv_path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)
    print(f"wrote {csv_path}  rows={len(rows)}")

    # 中位表：arm × 负载档
    def cell(pct: int, arm: str, op: str, m: str) -> str:
        vals = [
            r[f"{op}_{m}"]
            for r in rows
            if r["load_pct"] == pct and r["arm"] == arm and r[f"{op}_{m}"] is not None
        ]
        if not vals:
            return "—"
        if len(vals) == 1:
            return f"{vals[0]:.2f}"
        return f"{st.median(vals):.2f} ({min(vals):.1f}–{max(vals):.1f})"

    pcts = sorted({r["load_pct"] for r in rows})
    lines = [
        "# 四组 × 负载梯度",
        "",
        f"- 产物：`{root}`",
        f"- 档位：{', '.join(f'{p}%' for p in pcts)}（stress-ng 每 worker 占用，压非隔离核）",
        "- 表内为跨轮**中位数**，括号是极差；单位 µs；不报均值",
        "",
    ]
    for op in ("read", "write"):
        for m, label in (("p50_ns", "p50"), ("p99_ns", "p99"), ("max_ns", "max")):
            lines += [
                f"## {op} {label}（µs）",
                "",
                "| 臂 | " + " | ".join(f"{p}%" for p in pcts) + " |",
                "|---|" + "---|" * len(pcts),
            ]
            for arm in ARMS:
                lines.append(
                    f"| {arm} | " + " | ".join(cell(p, arm, op, m) for p in pcts) + " |"
                )
            lines.append("")

    # 劣化倍数：相对本臂空载档
    base = pcts[0] if 0 in pcts else pcts[0]
    lines += [f"## read p50 相对 {base}% 的倍数", "", "| 臂 | " + " | ".join(f"{p}%" for p in pcts) + " |", "|---|" + "---|" * len(pcts)]
    for arm in ARMS:
        bvals = [r["read_p50_ns"] for r in rows if r["load_pct"] == base and r["arm"] == arm and r["read_p50_ns"]]
        b = st.median(bvals) if bvals else None
        cells = []
        for p in pcts:
            vals = [r["read_p50_ns"] for r in rows if r["load_pct"] == p and r["arm"] == arm and r["read_p50_ns"]]
            cells.append(f"{st.median(vals) / b:.2f}×" if (b and vals) else "—")
        lines.append(f"| {arm} | " + " | ".join(cells) + " |")
    lines.append("")

    md = root / "four_arms_load.md"
    md.write_text("\n".join(lines), encoding="utf-8")
    print(f"wrote {md}")
    print("\n".join(lines[:20]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
