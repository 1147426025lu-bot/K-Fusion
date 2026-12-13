# M3：supervisor 的 let 从 0 修成 800 µs，并让「判据消失」不再静默

> 平台：Pi4B Rev1.5 / Debian 13 / 5.15.49-rt47 PREEMPT_RT / `isolcpus=...3`
> 频率与调度：`scaling_governor=performance`，实测 1 800 000 kHz（批前落盘）
> 采集：2026-12-13 20:16，CPU3，`fused_prio=99`、`fused_sleep_chunk_us=0`
> 代码：`461147e`（值 + 生成期门禁 + 运行期汇报）、`fb63f60`（生成头不再嵌路径）、
> `43241e4`（顺带恢复 codegen 验证闸门）、`0fac193`（打印精度与断言）
> 原始汇总：`results/paper/multitask/m3_let_ab/summary.txt`

## 1. 这个 bug 是什么

M2 做「手写表 → 生成表」的等价替换时，照抄了手写表里的这一行：

```c
.let_ns = MT_MS_TO_NS(MT_LOOP_MS * 8 / 10),   /* MT_LOOP_MS = 1 */
```

`MT_MS_TO_NS(1 * 8 / 10)` 是**整数除法**，`1*8/10 = 0`。于是

```c
if (let_ns && exec_ns > let_ns) st->let_overruns++;   /* plc_let_stat_exec */
```

因为 `let_ns == 0`，短路成假，`let_overruns` 对 supervisor **永远不计数**。
设计意图是 8/10 周期 = 800 µs。

这不是「少统计一个数」，是**判据静默消失**：改前跑任何负载，`LetSummary` 都会
打印 `let_overrun=0`，而那个 0 不代表「没有超期」，只代表「根本没判」。dmesg
里也没有任何提示 —— 只能靠读表发现。

## 2. 修的三层（每层能单独挡住这一类错误）

| 层 | 做法 | 挡住的场景 |
|---|---|---|
| 值 | plan 里 `let_us: 0 → 800` | 修掉当前实例 |
| 生成期 | `let_us=0` 必须显式写 `let_check_off=true`，否则 fail-closed | 表达式再算成 0 进不了表 |
| 运行期 | `mt_jobs_report_let()` 启动时打印判据状态 | 看 dmesg 就知道判据在不在，不用读表 |

`0` 在运行时是「关掉判据」的开关值，不是「let 为零」。所以它的合法来源只有
显式声明，不能由任何表达式意外算出。

## 3. 为什么 800 µs 是合理的：先测 exec 再填

supervisor 的任务体是 `g_mt_tick = loop; plc_fused_stats_tick(); loop++`。
用户态臂 30 s，trace 的 `finish_ns − dispatch_ns`：

| job | n | p50 | p99 | p99.9 | max |
|---|---|---|---|---|---|
| **supervisor** | 29997 | **0.17** | 0.19 | 0.41 | **0.85** |
| sensor_fusion | 2999 | 0.26 | 0.41 | 0.52 | 0.65 |
| pid_control | 1500 | 0.63 | 0.76 | 1.05 | 1.33 |
| watchdog | 5999 | 0.61 | 0.94 | 1.74 | 3.50 |
| alarm_log | 300 | 2.35 | 7.30 | 34.83 | 34.83 |
| stats_heap | 60 | 0.76 | 1.56 | 5.91 | 5.91 |

（单位 µs。`performance` 1.8 GHz，CPU3，FIFO 99。）

800 µs / 0.85 µs ≈ **940×** 余量。所以填 800 不会引入新的超期，也不会因为
「故意填一个够不着的上界」而让判据变成装饰。

## 4. 证据一：差异集受控（静态）

`scripts/test/mt_jobs_equiv__时序表等价性.py` 新增 `--expect-diff`。旧手写表
（`f8227f7`）与修正后的生成表逐字段比对：

```
  ✓ sensor_fusion  P=10000000 ph=0       let=3000000  prio=MT_PRIO_SENSOR   flags=PLC_LET_SKIP_MISSED
  ✓ pid_control    P=20000000 ph=5000000 let=5000000  prio=MT_PRIO_PID      flags=PLC_LET_SKIP_MISSED
  ✓ watchdog       P=5000000 ph=0       let=2000000  prio=MT_PRIO_WATCHDOG flags=0
  ✓ alarm_log      P=100000000 ph=0       let=15000000 prio=MT_PRIO_ALARM    flags=PLC_LET_SKIP_MISSED
  ✓ stats_heap     P=500000000 ph=0       let=30000000 prio=MT_PRIO_STATS    flags=PLC_LET_SKIP_MISSED
  ≠ supervisor.let_ns：旧 0，新 800000
✓ 1 处差异，与 --expect-diff 完全一致（差异集受控）
```

6 个 job × 7 个字段 + 数组顺序，只有一处不同，且正是要改的那一处。

## 5. 证据二：两版 `.ko` 的差异只在 `mt_let_setup`

| | 大小 | sha256 | `mt-jobs:` 串 |
|---|---|---|---|
| v0（let=0，M2 头） | 102 904 B | `81644875c3a9e2b6…` | `2e3d1aa129c4c6bb` |
| v1（let=800） | 102 880 B | `9ceefaaca37308c7…` | `5e36e713a82df86a` |

`.text` 段 0x6c04（27 652 B）vs 0x6c0c（27 660 B），差 8 B。按函数切分反汇编：

- 237 个函数，两版**同名同序**，无增删；
- 抹掉 `bl <目标地址>` 里的地址后逐函数比对，**唯一不同**的是
  `mt_let_setup`：27 条指令 vs 29 条。

原因是编译器把 `static` 的 `mt_jobs_report_let()` 内联进唯一调用点后，
`mt_let_jobs[]` 是 `static const`，`.let_ns` 成了编译期常量：v0 里
`if (j->let_ns == 0)` 恒真、走打印分支，`min_let` 比较被省掉；v1 里恒假、
走比较分支。**这 8 B 就是这次修的东西本身**，其它 236 个函数逐条相同。

## 6. 证据三：交替 A/B（3 轮 × 2 臂 × 25 s）

| 轮 | 臂 | cycles | releases | task_runs | let_overrun | deadline_miss | skipped | abs_max ns |
|---|---|---|---|---|---|---|---|---|
| 1 | v0 | 25006 | 34058 | 4051 | 0 | 0 | 0 | 37802 |
| 1 | v1 | 25006 | 34058 | 4051 | 0 | 0 | 0 | 37185 |
| 2 | v0 | 25007 | 34061 | 4052 | 0 | 0 | 0 | 36416 |
| 2 | v1 | 25006 | 34058 | 4051 | 0 | 0 | 0 | 37604 |
| 3 | v0 | 25006 | 34058 | 4051 | 0 | 0 | 0 | 38173 |
| 3 | v1 | 25006 | 34058 | 4051 | 0 | 0 | 0 | 38128 |

逐边（`MtCellEdge`，v0/v1 各 5 条）年龄 15.001–15.003 / 20.000–20.005 /
0–5.011 / 5.002–5.011 / 15.001–15.003 ms，`over=0` 全 6 轮。

两臂差异只在抖动的轮间噪声（`release_jitter_max` 36.4–38.2 µs 区间内，
与 let 无关）。**结论：改 let 不改变任何时延或释放行为** —— 与「`let_ns` 只进
`plc_let_stat_exec`，不进 `plc_let_pick_ready`/catch-up」一致。

两版 dmesg 的区分证据（同一条打印，两种输出）：

```
v0: mt-let: supervisor 的 let_ns=0 → 不判该 job 超期（plan 里显式 let_check_off 才会这样）
v1: mt-let: 6 个 job 都有 let 判据（最紧 supervisor=800.000 us）
```

## 7. 证据四：计数器真的带电（触发器验证）

「修完 let_overrun 还是 0」不能证明判据恢复 —— 只能证明这段负载没超期。
所以做一次负向触发：把生成头里 supervisor 的 `.let_ns` 临时压到 **100 ns**
（小于实测 exec p50 0.17 µs），编译用户态臂跑 10 s，跑完立刻恢复入库头
（`git status` 干净）：

```
MtSummary:  cycles=9996 task_runs=1620 jobs=6 let=strict
LetSummary: jobs=6 releases=13616 let_overrun=9996 deadline_miss=0 skipped=0
mt-let: 6 个 job 都有 let 判据（最紧 supervisor=0.100 us）
```

`let_overrun = 9996 = cycles`：supervisor 每一拍的执行都超过 100 ns，一拍计一次。
判据从「结构性恒 0」变成「真的在数」。这次触发也暴露了打印的截断问题
（`0 us`），已改成 `%llu.%03llu us`，100 ns 显示为 `0.100 us`。

## 8. 顺带恢复的一条断链（本次跑自测才暴露）

修完 let 跑全量自测，除了第 15 节的新断言，还有 3 条红。用 M2 版（`0449d34`）
的两个脚本做对照，**3 条在 M2 版同样红** —— 不是本步引入：

| 红项 | 真因 |
|---|---|
| 第 13 节「释放表不符合预期（plan=0 flat=5）」 | 断言 grep `/* g0 \*/`，生成器现在写 `/* g0 @ 0 µs */`，计数恒 0 → 断言过时 |
| 第 22 节「拒绝理由来自独立验证器」 | `fusion_codegen` 已没有 `--dag/--require-verified`，argparse 直接报 unrecognized arguments |
| 第 23 节「正常链路可跑通」 | 同上：`ecos_build.sh` 第 ④ 步调的就是这组参数 |

第 22/23 是**生产链路断了**：`6362e6a`「并入 Pi 上的 Gate 4/5/6」按「Pi 树为
基线」合并，Pi 版 codegen 没有验证闸门，于是本地版的 `--dag/--platforms/
--platform/--contract/--release-cost-us/--exec-us/--require-verified` 连同
`plan_verify.verify_plan` 调用一起被删（该文件 88 删 / 76 增）。这正是判据
「整方案合法性只认 verify 门禁、生成器 `--require-verified`」的实现。

`43241e4` 把这段按原样接回当前版本（保留「成本必须同源、绝不拿 0 代替」的语义），
本地验收三条：

- 无 `--dag` 正常生成 `rc=0`（不影响既有用法）；
- 倒序方案 + `--require-verified` → 3 条 `EDGE_ORDER` + 「拒绝生成代码」，**不留产物**；
- `ecos_build.sh` 正常链路 `rc=0`，落 `driver.c` + `manifest.txt`（`built=0` 如实）。

修完板上全量自测：**通过 146 / 失败 0**（M2 版是 138 / 4）。

## 9. 边界与未做

- **只改 let，不改结构**：`plc_let_job` 没有加字段，trace 仍是 5 列；
  `let_check_off` 是给「确实不需要判据」的 job 留的出口，不是这次的绕道。
- `deadline_ns`/`exec_budget_ns`/`let_read_ns`/`let_write_ns` 仍未加 —— 要动
  运行时段结构与 trace 语义，属 M1d 之后。
- 触发器验证只在用户态臂做（let 判定逻辑两臂共用同一份 `plc_let__LET.c`），
  内核臂的 `let_overrun` 由同一路径计数，未单独复测。
- 「合并丢入口」已是**第二次**（第一次是 `--enumerate`，这次是 `--require-verified`），
  合并检查清单里该加一条「自测全量跑绿再提交」。
