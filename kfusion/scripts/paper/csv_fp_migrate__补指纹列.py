#!/usr/bin/env python3
"""给旧版论文 CSV 补上 `ko_sha256` / `ko_size` 两列（值留空）。

背景：`paper_common__论文公共.sh` 2026-12-13 起在表头末尾加了两列，用来记该格被测
`.ko` 的指纹（见 RESULT__批次ko指纹入CSV_20261213.md）。旧 CSV 表头没有这两列，而
`paper_append_csv` **拒绝**往旧表头里补列（按位置读的脚本会整体错位）。于是旧文件既
不能追加新行、也不能留指纹。

本脚本做唯一允许的原地变更：**表头补两列 + 每一行补两个空字段**。它不碰前 15 列的任何
字节，并在写回前逐行比对，比对不上就整批放弃——历史测量文件的数字一个都不能动。

用法：
    python3 csv_fp_migrate__补指纹列.py <csv> [<csv> ...]           # 干跑，只报告
    python3 csv_fp_migrate__补指纹列.py --apply <csv> [...]        # 真写

判定：
    · 表头已有 ko_sha256 → 跳过（幂等）
    · 有任何数据行的字段数 ≠ 表头字段数 → 拒绝（文件本来就有毛病，别在这里修）
    · 写回前逐行校验 "前 15 列拼接后完全相同"，不同 → 拒绝且不写
"""
from __future__ import annotations

import argparse
import csv
import shutil
import sys
from pathlib import Path

BASE_COLS = 15  # run_id … notes（2026-12-06 口径）
NEW_COLS = ["ko_sha256", "ko_size"]


def split_row(line: str, delim: str = ",") -> list[str]:
    """按 CSV 规则切一行（notes 里目前没有引号/逗号，但别假设它永远没有）。"""
    return next(csv.reader([line], delimiter=delim))


def migrate(path: Path, apply: bool) -> int:
    raw = path.read_text(encoding="utf-8")
    newline = "\r\n" if "\r\n" in raw else "\n"
    lines = raw.split(newline)
    # 末尾空行保留原样
    tail_empty = 0
    while lines and lines[-1] == "":
        lines.pop()
        tail_empty += 1
    if not lines:
        print(f"  {path}: 空文件，跳过")
        return 0

    header = split_row(lines[0])
    if "ko_sha256" in header:
        print(f"  {path}: 表头已有 ko_sha256，跳过（幂等）")
        return 0
    if len(header) != BASE_COLS:
        print(f"❌ {path}: 表头 {len(header)} 列，期望 {BASE_COLS} 列；拒绝（先弄清这份文件的列口径）")
        return 1

    rows = lines[1:]
    for i, ln in enumerate(rows, start=2):
        got = len(split_row(ln))
        if got != BASE_COLS:
            print(f"❌ {path}: 第 {i} 行 {got} 列 ≠ 表头 {BASE_COLS} 列；拒绝（文件本来就不一致）")
            return 1

    if not apply:
        print(f"  {path}: 待补 —— 表头 {BASE_COLS}→{BASE_COLS + len(NEW_COLS)} 列，数据 {len(rows)} 行各补 2 个空字段")
        return 0

    new_lines = [",".join(header + NEW_COLS)]
    for ln in rows:
        new_lines.append(ln + ",,")
    new_text = newline.join(new_lines) + newline * tail_empty

    # 写回前逐行核对前 15 列：数字一个都不能动
    check = new_text.split(newline)
    check = [c for c in check if c != ""]
    if len(check) != len(lines):
        print(f"❌ {path}: 行数变了（{len(lines)} → {len(check)}）；放弃写回")
        return 1
    for i, (old, new) in enumerate(zip(lines, check), start=1):
        o = split_row(old)
        n = split_row(new)
        if n[:BASE_COLS] != o:
            print(f"❌ {path}: 第 {i} 行前 {BASE_COLS} 列写回后不一致；放弃写回")
            return 1
        if len(n) != BASE_COLS + len(NEW_COLS):
            print(f"❌ {path}: 第 {i} 行补列后 {len(n)} 列；放弃写回")
            return 1

    # 备份与目标同目录、点前缀（不污染结果目录列表；已在 .gitignore 里）。
    # 该文件本身通常已入库，git 才是真正的退路；备份只为"写坏了立刻能取回"。
    bak = path.with_name(f".{path.name}.prefp.bak")
    shutil.copy2(path, bak)
    # newline="" 是关键：默认的文本写会按平台把 "\n" 翻成 "\r\n"（Windows），
    # 结果就是"只加了两个字段"却整文件行尾变了，git diff 变成 61 行全改。
    with path.open("w", encoding="utf-8", newline="") as f:
        f.write(new_text)
    print(f"  {path}: 已补两列（{len(rows)} 行），备份 {bak.name}")
    return 0


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="真写（缺省只干跑报告）")
    ap.add_argument("csv", nargs="+")
    args = ap.parse_args()

    rc = 0
    for p in args.csv:
        path = Path(p)
        if not path.is_file():
            print(f"❌ {path}: 不存在")
            rc = 1
            continue
        rc = max(rc, migrate(path, args.apply))
    if not args.apply:
        print("\n（干跑。加 --apply 才写。）")
    sys.exit(rc)


if __name__ == "__main__":
    main()
