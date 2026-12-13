# 批次产物的 `.ko` 指纹进 CSV（§5.21 / M5）

> **结论：`run_paper_multitask` 现在每行都带该格被测 `.ko` 的 `ko_sha256` / `ko_size`。**
> 板上烟测核对：CSV 里的值与 `sha256sum test/plc_multitask_mod.ko` 逐字相同
> （`53aced4d…7b74`，106552 B）。审计从"四条证据反推"退化成"一次比对"。
> 板上全量自测 **185 / 0**。

日期 2026-12-13 21:02–21:10，平台 Pi4B Rev1.5 / Debian 13 / 5.15.49-rt47 PREEMPT_RT，
governor `performance` @1.8 GHz，CPU3 隔离，FIFO99，`chunk_us=0`。
本轮是**通路烟测**（`MT_SKIP_ENV=1`、10 s 窗口），时延数字不作任何结论。

---

## 1. 要解决的问题

§5.15 审计 12-08 / 12-12 两批多任务数据时，要回答"这堆数字是哪份源码构建的 `.ko` 跑出来
的"。当时历史 `.ko` 没留存，只能靠四条互相独立的证据：两批之间无 `.c` 变更、每批单一
`run_id`、`.ko` 含三个 fail-loud 特征、用当时源码复建得**同样的字节数**。

这套推理救下了那两批，但有两个结构性弱点：

1. **每批都要重做一遍。** 下一个批次开始时，"上一批怎么证明的"没有任何留痕。
2. **字节数相同不能排除同长版本。** `.ko` 大小对代码改动极不敏感——§5.19 改一个常量
   只差 8 B（102880 → 102888）。"字节数一致"是弱证据，只是当时没别的可用。

## 2. 改了什么

CSV 表头末尾加两列，`paper_append_csv` 新增第 11 参（该臂被测产物路径）：

```
... raw_log,notes,ko_sha256,ko_size
```

审计判据变成一句：**同批次内 fused 各行的 `ko_sha256` 必须唯一，且等于该提交源码构建出的
sha。** 只要有一个格子不同，就是中途重建过，整批不能当一次实验。

四个约束，每个都对着一个会静默失效的坑：

| 约束 | 为什么 | 不这么做会怎样 |
|---|---|---|
| 每格现算，不缓存 | 中途重建会在**同一批次**里留下两个 sha | 缓存成批次常量 ⇒ 恰好把要抓的信号抹平 |
| 空 = **不适用**，不是未知 | userspace 臂没有 `.ko` | 把空当 0 / 当"缺数据"，汇总就说谎 |
| 旧表头**不补列**，且要喊出来 | 按位置读的脚本会整体错位 | 静默丢指纹 ⇒ 以为记了，其实没记 |
| sha 只认 64 位小写十六进制 | GNU coreutils 在文件名含反斜杠时给**整行**加前缀 `\` | 63 位 + 前导 `\` 的"sha"看着像真的 |

汇总侧的反向判据（三者互斥，不许含糊）：

| 观测 | 汇总输出 | 含义 |
|---|---|---|
| 整批全空 | 「未记录（迁移前旧批次）」 | 旧数据，仍只能用 §5.15 那套推理 |
| 批内有值、某 fused 行空 | 「⚠️ 该格漏记指纹」 | 真问题：本批该记却没记 |
| 同批 fused 两个 sha | 「⚠️ 不止一个 `.ko`，这批不能当一次实验用」 | 中途重建 |
| 同批 fused 单一 sha | 「整批跑的是同一份 `.ko`」 | 可出具结论 |

### 2.1 一个把门禁关掉的写法（真实踩到）

表头判定最初写成：

```sh
if head -n 1 "$csv" | grep -q 'ko_sha256'; then ... fi
```

在 `set -o pipefail`（批次脚本的头一行）下，`grep -q` 命中即退，`head` 可能吃 SIGPIPE，
**整条管道返回非 0**，于是 `if` 判成"没有这两列"——指纹一列不写，脚本一切正常、不报错。
自测第 38 节在 `set -euo pipefail` 下跑，直接暴露了它。

改用 bash 内置读：

```sh
if [ -s "$csv" ]; then IFS= read -r hdr <"$csv" || true; fi
case "$hdr" in *ko_sha256*) ... ;; esac
```

无子进程可失败。这与 `FORCE_REBUILD_KERNEL_O=0`（§5.14）同类：**门禁自己失效，比没有门禁更危险。**

### 2.2 历史数据：只允许一种原地变更

`paper_multitask_merged.csv` 已有 60 行数据、表头是旧口径。两条路都不可接受：
往旧表头补列（按位置读的脚本错位）、或者丢指纹（功能一上线就死）。

所以写了 `csv_fp_migrate__补指纹列.py`：**表头补两列 + 每行补两个空字段**，别的一概不动。
它做三件事保护历史：① 有任何一行的字段数 ≠ 表头就拒绝；② 写回前逐行比对"前 15 列拼接后
完全相同"，不同就整批放弃；③ 幂等（表头已有这两列就跳过）。

第一次跑就踩到 Windows 的文本模式：`path.write_text()` 默认把 `\n` 翻成 `\r\n`，
"只加两个字段"变成 **61 行全改**（`git diff` 61/61）。改成 `open(..., newline="")` 后
diff 只剩每行末尾的 `,,`。

迁移结果（脚本自证 + 独立复核）：

```
$ python3 csv_fp_migrate__补指纹列.py --apply results/paper/multitask/paper_multitask_merged.csv
  ...paper_multitask_merged.csv: 已补两列（60 行），备份 .paper_multitask_merged.csv.prefp.bak
$ python3 csv_fp_migrate__补指纹列.py results/paper/multitask/paper_multitask_merged.csv
  ...paper_multitask_merged.csv: 表头已有 ko_sha256，跳过（幂等）
```

独立复核（不依赖脚本自己的断言）：61 行 → 61 行、每行以旧行内容为前缀、全部以 `,,` 结尾、
CRLF=0（`git diff --numstat` 61/61 即"每行末尾多了两个逗号"）。

## 3. 证据

### 3.1 端到端：CSV 里的 sha 就是真 `.ko` 的 sha

```bash
# 板上（MT_SKIP_ENV=1 MT_REUSE_BUILD=1 PAPER_RUNS=1 DURATION_SEC=10 BASELINES=fused）
$ sudo env MT_CSV=/tmp/fp_smoke.csv ... bash scripts/paper/run_paper_multitask__论文多任务.sh
    → /home/pi/K-Fusion/kfusion/test/plc_multitask_mod.ko (106552 B, sha256=53aced4d89920075…)
  产物指纹:    ko_size=106552 ko_sha256=53aced4d8992007504a5b3fbd908450e8195caee3ffbe04aa5c25ad2a01b7b74

$ cat /tmp/fp_smoke.csv
run_id,timestamp,baseline,...,raw_log,notes,ko_sha256,ko_size
mt_20261213_210254,...,fused,...,.../mt_20261213_210254_fused_soak_r1.log,window=20s ...,
  53aced4d8992007504a5b3fbd908450e8195caee3ffbe04aa5c25ad2a01b7b74,106552

$ sha256sum test/plc_multitask_mod.ko
53aced4d8992007504a5b3fbd908450e8195caee3ffbe04aa5c25ad2a01b7b74  test/plc_multitask_mod.ko
$ stat -c %s test/plc_multitask_mod.ko
106552
    NF=17（15 + 2）
```

同格日志：`MtSummary: abs_max_ns=38623 cycles=20010 jobs=6 let=strict exit=0`、
`MtWinTotal: declared=4/6 order_violation=0 read_late=0 write_late=0`
（M4 的判据仍在正常出数，指纹没碰运行时）。

### 3.2 userspace 臂：两列留空

```bash
$ sudo env MT_CSV=/tmp/fp_smoke2.csv ... BASELINES=userspace ...
$ cut -d, -f1,3,16,17 /tmp/fp_smoke2.csv
run_id,baseline,ko_sha256,ko_size
mt_20261213_210335,userspace,,
```

**注意**：这一格的 `plc_multitask_uspace` 是 02:35 的旧构建（M3 期），所以它的
`LetSummary` 没有 `win_*` 三个字段。烟测只验 CSV 通路，不比对两臂时延；
正式批次会 `MT_REUSE_BUILD=0` 重建。

### 3.3 判据带电：批内两个 sha

把烟测行复制一份、sha 改成 64 个 `a` 再汇总：

```
> ⚠️ **fused 在同一批次里用了不止一个 `.ko`** —— 中途重建过，这批不能当一次实验用。
```

### 3.4 旧表头：喊出来且不补列

```
⚠️ fp_legacy.csv 是旧表头（无 ko_sha256/ko_size 列）；本批指纹不会写入。
   要留指纹：先跑 csv_fp_migrate__补指纹列.py --apply "fp_legacy.csv"，或换文件（MT_CSV=<新路径>）。
（该行仍是 15 列）
```

### 3.5 回归

板上全量自测 **185 / 0**（第 38 节新增 22 项：真 sha 比对、64 位、userspace 留空、
旧表头不补列、迁移前缀不变、幂等、多 sha 报警、汇总读列、静态接线）。
上一轮 M4 版为 163 / 0。

## 4. 口径三条（别混）

1. **userspace 臂的空是"不适用"**（没有 `.ko`），fused 臂的空是"未记录/漏记"。
   同一个 `,,` 在两种 baseline 下含义不同——读表时必须先看 `baseline` 列。
2. **指纹只证明"跑的是这个 `.ko`"**，不证明"这个 `.ko` 是从某提交构建的"。后者要构建侧把
   提交号写进产物（§6 第 6 项），或在批次里额外记源码树状态。
3. **批内一个 sha 是出具结论的前提，不是结论本身。** 指纹齐了不等于数据可用，
   抖动/超期那套判据照旧。

## 5. 未做

- **userspace 臂的二进制没有指纹**：它的身份目前只能由提交号确定，"两臂同源"仍靠 commit 判断。
- **迁移前 60 行永久空白**：那批数据只能用 §5.15 的推理，不能再声称"整批同一份 `.ko`"。
- 同一批里若真的中途重建，现在能**发现**但不会自动中止——发现问题后是否继续跑由人决定
  （自动化中止会掩盖"第几个格开始变"的信息，那正是定位问题要的）。

## 6. 复现

```bash
# 迁移（干跑 → 写）
python3 kfusion/scripts/paper/csv_fp_migrate__补指纹列.py kfusion/results/paper/multitask/paper_multitask_merged.csv
python3 kfusion/scripts/paper/csv_fp_migrate__补指纹列.py --apply kfusion/results/paper/multitask/paper_multitask_merged.csv

# 通路烟测（不污染正式表）
sudo env MT_CSV=/tmp/fp_smoke.csv MT_SKIP_ENV=1 MT_REUSE_BUILD=1 PAPER_RUNS=1 \
     DURATION_SEC=10 BASELINES=fused MEASURE_KINDS=soak \
     bash kfusion/scripts/paper/run_paper_multitask__论文多任务.sh
sha256sum kfusion/test/plc_multitask_mod.ko        # 与 CSV 的 ko_sha256 对照

# 汇总（现读列，不再反推）
python3 kfusion/scripts/paper/paper_summarize_multitask__多任务汇总.py \
    --csv /tmp/fp_smoke.csv --out /tmp/fp_smoke.md

# 回归
bash kfusion/scripts/test/fusion_selftest__自测.sh
```

证据目录：`results/paper/multitask/smoke_fp/`（两份烟测 CSV + 两臂 log/trace）。
