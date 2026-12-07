#!/usr/bin/env python3
"""四组负载梯度汇总：把每档每臂的逐轮指标拉平成 CSV + 中位表。

数据来源（两个臂的产物结构不一样，必须分开读）：
  A（用户态）    $tier/A/summary.json          → per_rep[].read.p50_ns …
  B/C/D（内核）  $tier/$arm/figs/table_$arm.json → [{rep, n, read:{p50_ns}, write:{…}, skip}]

口径：跨轮报**中位与极差**，不报均值（均值被个别异常拍拉偏，见项目方法论）。

档位目录由 --prefix 决定（默认 load_，模式对照用 mode_）。后缀是数字时按数值排序、
表头写 "N%"，否则按字符串排序、表头写原名（bandwidth / saturate）。

--baseline-dir 指向另一批产物的**某一个档目录**（通常是主矩阵的 load_0），用它作为
"相对空载劣化倍数"的分母。模式对照自身没有 0% 档，必须显式给基准，否则会拿第一个
模式档当基准，倍数全变 1.0×，看起来像"没劣化"。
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


def tier_key(name: str):
    """数字后缀按数值排（load_0 < load_25 < load_100），否则按字符串排。"""
    try:
        return (0, int(name), "")
    except ValueError:
        return (1, 0, name)


def tier_label(name: str) -> str:
    try:
        return f"{int(name)}%"
    except ValueError:
        pass
    # 形如 02_l1_32k 的前缀序号只用于排序，不进表头
    head, _, rest = name.partition("_")
    if rest and head.isdigit():
        return rest
    return name


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", required=True, help="产物根目录（内含 <prefix>* 档目录）")
    ap.add_argument("--prefix", default="load_", help="档位目录前缀：load_ / mode_")
    ap.add_argument(
        "--baseline-dir",
        default="",
        help="空载基准档目录（如主矩阵的 .../load_0）；缺省用本批首档",
    )
    args = ap.parse_args()
    root = Path(args.root)
    prefix = args.prefix

    def tier_name(d: Path) -> str:
        return d.name[len(prefix):]

    tiers = sorted(
        (d for d in root.iterdir() if d.is_dir() and d.name.startswith(prefix)),
        key=lambda d: tier_key(tier_name(d)),
    )
    if not tiers:
        print(f"没有 {prefix}* 目录：{root}")
        return 1

    rows: list[dict] = []
    for tier in tiers:
        name = tier_name(tier)
        for arm in ARMS:
            for r in read_arm(tier, arm):
                rec = {"tier": name, "arm": arm, "rep": r["rep"], "n": r["n"], "skip": r["skip"]}
                try:
                    rec["load_pct"] = int(name)
                except ValueError:
                    rec["load_pct"] = ""
                for op in ("read", "write"):
                    for m in METRICS:
                        v = (r[op] or {}).get(m)
                        rec[f"{op}_{m}"] = (v / 1000.0) if isinstance(v, (int, float)) else None
                rows.append(rec)

    if not rows:
        print("没有可用样本")
        return 1

    fields = ["tier", "load_pct", "arm", "rep", "n", "skip"] + [
        f"{op}_{m}" for op in ("read", "write") for m in METRICS
    ]
    tag = prefix.strip("_")
    csv_path = root / f"four_arms_{tag}.csv"
    with csv_path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)
    print(f"wrote {csv_path}  rows={len(rows)}")

    names = [tier_name(t) for t in tiers]

    # 中位表：arm × 档
    def cell(name: str, arm: str, op: str, m: str) -> str:
        vals = [
            r[f"{op}_{m}"]
            for r in rows
            if r["tier"] == name and r["arm"] == arm and r[f"{op}_{m}"] is not None
        ]
        if not vals:
            return "—"
        if len(vals) == 1:
            return f"{vals[0]:.2f}"
        return f"{st.median(vals):.2f} ({min(vals):.1f}–{max(vals):.1f})"

    # 档位说明：模式档优先用 load_config.txt 里的 desc，梯度档写死一句
    descs = {}
    for t in tiers:
        d = ""
        p = t / "load_config.txt"
        if p.is_file():
            for ln in p.read_text(encoding="utf-8").splitlines():
                if ln.startswith("desc="):
                    d = ln[5:].strip()
                    break
        descs[tier_name(t)] = d
    if prefix.startswith("mode"):
        tier_desc = "；".join(
            (f"`{n}` {descs.get(n)}" if descs.get(n) else f"`{n}`") for n in names
        )
        sense = "负载**类型**对照（bandwidth = DRAM/L3 带宽；saturate = 测量核同核满载）"
    else:
        tier_desc = ", ".join(tier_label(n) for n in names)
        sense = "stress-ng 每 worker 占用，压非隔离核"

    lines = [
        "# 四组 × 负载档位",
        "",
        f"- 产物：`{root}`",
        f"- 档位：{tier_desc}",
        f"- 语义：{sense}",
        "- 表内为跨轮**中位数**，括号是极差；单位 µs；不报均值",
        "",
    ]
    for op in ("read", "write"):
        for m, label in (("p50_ns", "p50"), ("p99_ns", "p99"), ("max_ns", "max")):
            lines += [
                f"## {op} {label}（µs）",
                "",
                "| 臂 | " + " | ".join(tier_label(n) for n in names) + " |",
                "|---|" + "---|" * len(names),
            ]
            for arm in ARMS:
                lines.append(
                    f"| {arm} | " + " | ".join(cell(n, arm, op, m) for n in names) + " |"
                )
            lines.append("")

    # 劣化倍数：优先用 --baseline-dir 指定的跨批次空载档，否则退回本批首档
    base_vals: dict[str, object] = {}
    base_note = ""
    if args.baseline_dir:
        bdir = Path(args.baseline_dir)
        if bdir.is_dir():
            brows = []
            for arm in ARMS:
                for r in read_arm(bdir, arm):
                    rec = {"arm": arm}
                    for op in ("read", "write"):
                        for m in METRICS:
                            v = (r[op] or {}).get(m)
                            rec[f"{op}_{m}"] = (
                                (v / 1000.0) if isinstance(v, (int, float)) else None
                            )
                    brows.append(rec)
            base_vals = {
                arm: med([r["read_p50_ns"] for r in brows if r["arm"] == arm])
                for arm in ARMS
            }
            base_note = f"`{bdir}`"
        else:
            print(f"⚠️ baseline-dir 不存在：{bdir}")
    if not any(v for v in base_vals.values()):
        base_name = names[0]
        base_vals = {
            arm: med(
                [r["read_p50_ns"] for r in rows if r["tier"] == base_name and r["arm"] == arm]
            )
            for arm in ARMS
        }
        base_note = f"本批 `{base_name}`"

    lines += [
        f"## read p50 相对空载（{base_note}）的倍数",
        "",
        "| 臂 | " + " | ".join(tier_label(n) for n in names) + " |",
        "|---|" + "---|" * len(names),
    ]
    for arm in ARMS:
        b = base_vals.get(arm)
        cells = []
        for n in names:
            vals = [
                r["read_p50_ns"]
                for r in rows
                if r["tier"] == n and r["arm"] == arm and r["read_p50_ns"]
            ]
            cells.append(f"{st.median(vals) / b:.2f}×" if (b and vals) else "—")
        lines.append(f"| {arm} | " + " | ".join(cells) + " |")
    lines.append("")

    md = root / f"four_arms_{tag}.md"
    md.write_text("\n".join(lines), encoding="utf-8")
    print(f"wrote {md}")
    print("\n".join(lines[:20]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
