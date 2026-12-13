#!/usr/bin/env python3
"""Summarize paper multitask (W5) CSV → markdown table."""
from __future__ import annotations

import argparse
import csv
import statistics
from collections import defaultdict
from pathlib import Path


def load_rows(path: Path) -> list[dict]:
    with path.open(newline="") as f:
        return list(csv.DictReader(f))


def num(v: str) -> float | None:
    v = (v or "").strip()
    if not v:
        return None
    try:
        return float(v)
    except ValueError:
        return None


def us(ns: float) -> str:
    return f"{ns / 1000.0:.1f}"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--csv", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument(
        "--keep-smoke",
        action="store_true",
        help="保留 duration_min=0 的烟测行（默认排除：那不是正式口径）",
    )
    ap.add_argument(
        "--stamp",
        default="",
        help="只汇总某一批次（CSV 的 run_id / STAMP）；缺省取 CSV 里最新的一批",
    )
    args = ap.parse_args()

    rows_all = load_rows(Path(args.csv))
    stamps: list[str] = []
    for r in rows_all:
        s = r.get("run_id", "")
        if s and s not in stamps:
            stamps.append(s)
    stamp = args.stamp or (stamps[-1] if stamps else "")
    rows = [r for r in rows_all if r.get("run_id", "") == stamp]
    if not stamp:
        rows = rows_all
    groups: dict[tuple[str, str], list[float]] = defaultdict(list)
    cyc: dict[tuple[str, str], list[float]] = defaultdict(list)
    ok = 0
    smoke = 0
    for r in rows:
        dur = num(r.get("duration_min", ""))
        if not args.keep_smoke and dur == 0:
            smoke += 1
            continue
        v = num(r.get("abs_max_ns", ""))
        if r.get("exit_code", "1") == "0" and v is not None:
            ok += 1
        if v is None:
            continue
        key = (r.get("baseline", "?"), r.get("measure_kind", "?"))
        groups[key].append(v)
        c = num(r.get("cycles", ""))
        if c is not None:
            cyc[key].append(c)

    order = {"fused": 0, "userspace": 1}
    keys = sorted(groups.keys(), key=lambda k: (k[1], order.get(k[0], 9), k[0]))

    # ---- 构建身份：同一批次里 fused 各格必须是同一个 .ko 指纹 ----
    # 这不是统计量，是判据的前提：批次内两个 sha = 中途重建过，整批不能当一次实验。
    has_fp_col = "ko_sha256" in (rows[0].keys() if rows else [])
    fp: dict[str, dict[tuple[str, str], int]] = defaultdict(lambda: defaultdict(int))
    for r in rows:
        if not args.keep_smoke and num(r.get("duration_min", "")) == 0:
            continue
        b = r.get("baseline", "?")
        sha = (r.get("ko_sha256") or "").strip()
        size = (r.get("ko_size") or "").strip()
        fp[b][(sha, size)] += 1

    lines = [
        "# W5 plc_multitask 测量汇总",
        "",
        f"- 批次(STAMP): {stamp or '（无）'}",
        f"- CSV 总行数: {len(rows_all)}（本批 {len(rows)}，其它批次已排除）",
        f"- 计入统计: {ok}",
        f"- 排除烟测(duration_min=0): {smoke}",
        "- 统计量：报**中位数与极差**，不报均值——均值会被个别异常拍拉偏",
        "",
        "## 主循环 1 ms 周期偏差 abs_max（µs）",
        "",
        "| Baseline | Measure | n | 中位 | 极差(min–max) | cycles(中位) |",
        "|----------|---------|---|------|----------------|--------------|",
    ]
    for k in keys:
        vals = sorted(groups[k])
        med = statistics.median(vals)
        cmed = f"{statistics.median(cyc[k]):.0f}" if cyc.get(k) else "—"
        lines.append(
            f"| {k[0]} | {k[1]} | {len(vals)} | {us(med)} | "
            f"{us(vals[0])}–{us(vals[-1])} | {cmed} |"
        )

    lines += [
        "",
        "## 构建身份（`ko_sha256` / `ko_size`）",
        "",
    ]
    if not has_fp_col:
        lines += [
            "> ⚠️ 该 CSV **没有** `ko_sha256` / `ko_size` 列（2026-12-13 之前的旧表头）。",
            "> 这批数据要审计「跑的是哪份 `.ko`」，只能回到 §5.15 那套特征反推。",
        ]
    elif not fp:
        lines += ["（本批没有可计入的格子）"]
    else:
        lines += [
            "| Baseline | .ko sha256 | .ko 字节 | 行数 | 结论 |",
            "|----------|-----------|----------|------|------|",
        ]
        # 整批有没有指纹，决定"空"该怎么读：
        #   整批全空 → 迁移前的旧数据，空 = 未记录
        #   批内有值而某行空 → 那一行漏记了（真问题，不是历史）
        batch_has_fp = any(s for b in fp for (s, _) in fp[b])
        for b in sorted(fp, key=lambda x: (order.get(x, 9), x)):
            for (sha, size), n in sorted(fp[b].items(), key=lambda kv: -kv[1]):
                if not sha:
                    if b == "userspace":
                        verdict = "不适用（该臂不产 `.ko`）"
                    elif batch_has_fp:
                        verdict = "⚠️ 该格漏记指纹"
                    else:
                        verdict = "未记录（迁移前旧批次）"
                    cells = ("（空）", "（空）")
                else:
                    verdict = "✅" if len(fp[b]) == 1 else "⚠️ 批次内出现多个 sha"
                    cells = (f"`{sha[:16]}…`", size or "?")
                lines.append(f"| {b} | {cells[0]} | {cells[1]} | {n} | {verdict} |")
        dup = [b for b in fp if len({s for (s, _) in fp[b] if s}) > 1]
        if dup:
            lines += [
                "",
                f"> ⚠️ **{', '.join(dup)} 在同一批次里用了不止一个 `.ko`** —— "
                "中途重建过，这批不能当一次实验用。",
            ]
        elif batch_has_fp:
            lines += [
                "",
                "> 批内每个 fused 臂只有一个 sha ⇒ 整批跑的是同一份 `.ko`。"
                "审计只需比对：本表的 sha 是否等于该提交源码构建出的 sha。",
            ]
        else:
            lines += [
                "",
                "> 本批**一格都没记指纹**（2026-12-13 迁移前的旧数据）。空 ≠ 不适用："
                "userspace 臂的空是「不产 `.ko`」，fused 臂的空是「当时没记」。"
                "这批仍只能回到 §5.15 那套特征反推。",
            ]

    lines += [
        "",
        "## 逐轮明细（abs_max，µs，按 run_idx 排序）",
        "",
        "| Baseline | Measure | r1 | r2 | r3 |",
        "|----------|---------|----|----|----|",
    ]
    per_run: dict[tuple[str, str], list[tuple[int, float]]] = defaultdict(list)
    for r in rows:
        if not args.keep_smoke and num(r.get("duration_min", "")) == 0:
            continue
        v = num(r.get("abs_max_ns", ""))
        if v is None:
            continue
        key = (r.get("baseline", "?"), r.get("measure_kind", "?"))
        idx = int(num(r.get("run_idx", "0")) or 0)
        per_run[key].append((idx, v))
    for k in keys:
        cells = [us(v) for _, v in sorted(per_run[k])]
        while len(cells) < 3:
            cells.append("—")
        lines.append(f"| {k[0]} | {k[1]} | " + " | ".join(cells[:3]) + " |")

    lines += [
        "",
        "## 说明",
        "",
        "- **userspace**: gcc 原生二进制，同 CPU/优先级隔离（taskset + chrt FIFO99）",
        "- **fused**: PLCFusion `.ko`，`MT_RUN_LOOPS=0` 由 duration 结束",
        "- **soak/stress**: soak 走 L2（含断网），stress 走 L1 + hackbench(CPU0-2) 背景加压",
        "- **ko_sha256 / ko_size**: 该格被测 `.ko` 的指纹，每格现算。fused 臂有值；"
        "userspace 臂留空表示**不适用**（没有 `.ko`），不是未知、更不能当 0",
        "- 构造效度：多 TU 控制负载，非 cyclictest micro-benchmark",
        "",
    ]

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(lines), encoding="utf-8")
    print(f"Wrote {out}")


if __name__ == "__main__":
    main()
