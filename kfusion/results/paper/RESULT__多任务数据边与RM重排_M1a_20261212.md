# RESULT — 多任务数据边显式化与 RM 重排（M1a，2026-12-12）

**一句话**：6 job 配置里 5 条跨任务数据边原来是"隐式同拍可见"，现在写成显式声明并
在启动时 fail-closed 复核；查出并修掉两个真缺陷（`g_alarm_active` 最坏 15 ms 陈旧、
固定优先级违反 RM）；单变量 A/B 证明重排不伤时延。**本节不含新性能结论。**

平台：Pi4B Rev1.5 / 5.15.49-rt47 PREEMPT_RT / `isolcpus=domain,managed_irq,3`，
governor=performance @1.8 GHz（A/B 批已实测落值）。

## 1. 为什么要做

`plc_multitask_scheduler__调度器.c` 的 `mt_let_jobs[]` 只有
period / phase / let / prio，**没有一条数据边声明**。任务之间靠
`pthread_mutex` + 全局变量取"最新值"，隐含假定 lag=0（同拍可见）。
这个假定在 6 job 配置里不成立：

- pid 每 20 ms 才更新 `g_alarm_active`，watchdog 每 5 ms 读一次
  → 中间三拍必然重复读同一版本；"5 ms 看门狗"对告警的响应上界实际是 15 ms。
- watchdog(5 ms) 的 dispatch 优先级（`prio=4`）低于 sensor(10 ms)（`prio=6`）
  → 违反 rate-monotonic。

这两条都不会让程序报错，只会让论文里的时间语义描述与实现不一致。

## 2. 判据

消费者第 k 拍 release 于 `t_c = φ_c + k·P_c`，能读到的最新版本 commit 于
`t_p + ℓ_p ≤ t_c`（`t_p = φ_p + m·P_p`），则

```
age = t_c − (t_p + ℓ_p)          age < P_c ⇒ same_period；≥ P_c ⇒ prev_period
```

用 **µs 绝对量**而不是"滞后几拍"：拍数依赖消费者周期，同一个 15 ms 滞后在
5 ms 消费者上是 3 拍、在 20 ms 上是 0.75 拍，语义会随配置漂。

两份独立实现互校（改坏哪边都会被另一边抓住）：

- C 侧 `mt_dep_check_config()`：`mt_let_setup()` 调用，失败即拒启动（fail-closed）。
- Python `ir/multitask_dep_check__多任务依赖判定.py`：**直接解析 C 源**的
  `mt_let_jobs[]` / `mt_job_io[]` / `mt_dep_edges[]`，不另抄一份 job 表
  （手抄快照会跟代码漂移——"20 ms vs 15 ms"那次就是抄错算错）。

## 3. 5 条边（当前配置）

| 变量 | 生产者 | 消费者 | 最坏 age | 折合消费者拍 | 判定 | 声明值 |
|---|---|---|---|---|---|---|
| `g_fused_temp` | sensor 10 ms | pid 20 ms | 2.00 ms | 0.10 | same_period | 2 ms |
| `g_fused_temp` | sensor 10 ms | alarm_log 100 ms | 7.00 ms | 0.07 | same_period | 7 ms |
| `g_pid_output` | pid 20 ms | alarm_log 100 ms | 10.00 ms | 0.10 | same_period | 10 ms |
| **`g_alarm_active`** | **pid 20 ms** | **watchdog 5 ms** | **15.00 ms** | **3.00** | **prev_period** | 15 ms |
| `g_alarm_active` | pid 20 ms | alarm_log 100 ms | 10.00 ms | 0.10 | same_period | 10 ms |

口径修正：先前说的"20 ms / 4 拍"错在用了生产者 **release** 而非 **commit**
（release+let），且未对齐相位。按 commit 算是 15 ms。

## 4. A/B：重排会不会把 late/exec 弄差

同一份源码 / 同一组编译选项 / 同一核 / 同一调度类，唯一差异 `-DMT_LEGACY_PRIO`
（旧 prio）。3 轮 × 60 s，CPU3，`chrt -f 99`。**两臂都含声明表与竞态修复**。

| job | late p50 旧→新 | late p99.9 旧→新 | exec p50 | exec max（新）÷ let |
|---|---|---|---|---|
| supervisor | 11.08 → 11.16 | 34.82 → 28.86 | 0.13 → 0.13 | 1.65 / 800 µs（485×） |
| sensor_fusion | 11.37 → 12.38 | 34.10 → 31.49 | 0.26 → 0.22 | 0.93 / 3000 µs（3239×） |
| pid_control | 11.28 → 11.59 | 32.85 → 25.57 | 0.33 → 0.26 | 1.30 / 5000 µs（3858×） |
| watchdog | 11.62 → 11.39 | 35.13 → 28.52 | 0.17 → **0.24** | 3.28 / 2000 µs（610×） |
| alarm_log | 11.87 → 12.69 | 37.22 → 22.20 | 1.35 → 1.37 | 110.0 / 15000 µs（136×） |
| stats_heap | 13.52 → 14.15 | 135.56 → 113.35 | 0.91 → 0.78 | 86.2 / 30000 µs（348×） |

判读：

1. **p50 变化 −2.0%…+8.9%，方向 5 升 1 降（符号检验 p=0.109）→ 无系统性差异。**
   代价出现在 watchdog 自己身上（exec 0.17→0.24 µs，它现在先跑、少排队），
   sensor/pid 反而变小。
2. **exec 全部远低于 let，最紧一条还有 136× 余量** → 顺序调整不可能造成提交超期。
3. **p99.9 六项全低（0.60–0.92×）不作证据**：两臂先后跑（旧在前），存在时间混杂；
   单项 1/2⁶=0.016，两项量 Bonferroni 0.031 刚好在边上。只能说"没变差"。

## 5. 边界

- 这批**没走 L2 隔离与 `paper_env_setup`**（只 pin 核 + FIFO + performance），
  故 p50≈11 µs、abs_max 40–62 µs **不可与 §5.12 的 10.54 / 31 µs 拼接**，
  仅量级一致。
- A/B 的 trace 里 `job` 下标是当时的临时顺序
  （0 supervisor, 1 watchdog, 2 sensor, 3 pid, 4 alarm, 5 stats）；数组顺序后来
  复原成原顺序（0/1 sensor/2 pid/3 watchdog），因为 trace 的 `job` 列就是数组下标，
  改顺序会让旧 trace 被新脚本静默错标。调度只看 prio，复原不改变行为。
- 15 ms 这条边**只声明、未收窄**：收窄要么把 pid 周期压到 10 ms（计算量翻倍），
  要么让 watchdog 自算阈值（跨任务边变任务内判断）。都属设计变更。
- 声明值是**名义**值（不超期、无抖动）；抖动看逐拍 late，超期看 `let_overruns`。

## 6. 顺带修的第三个坑（比前两个更危险）

`FORCE_REBUILD_KERNEL_O=0` 时 `plc_ignite_ensure_kernel_o()` 会在
`plc_multitask_kernel.o` 存在时什么都不做，或把 `.o_shipped` 拷回覆盖。
实测后果：改完 scheduler.c 后构建出的 `.ko` 里 `mt_let_setup` 反汇编**没有**
自检调用、`strings` 里没有 `mt-dep`，而 dmesg 一切正常、不报错。

处置：

1. `run_paper_multitask__论文多任务.sh` 的 `build_fused` 改 `FORCE_REBUILD_KERNEL_O=1`；
2. 构建库加"任一 manifest 源码比 `.o` 新就强制重建"的检查并打印被检出的文件。

**遗留审计项**：12-08 / 12-12 两批（§5.12 / §5.13）跑在旧 `.ko` 上，
需按同一方法复建比对，确认那两批的 `.ko` 确实含当时的源码。

## 7. 产物与复现

- 数据：`kfusion/results/paper/multitask/m1a_prio/summary.md`（6 格 trace 在板端
  `results/paper/multitask/m1a_prio/*.trace`）
- 对照：`sudo PRJ=/home/pi/K-Fusion/kfusion RUNS=3 DUR=60 IDLE=15 \
  bash scripts/paper/ab_m1a_prio__重排前后对照.sh`
- 判据：`python3 ir/multitask_dep_check__多任务依赖判定.py`（0 = 全边已声明且 age
  与声明一致、RM 成立；`--legacy` 复现旧 FP 的违规，退出码 1）
- 板端自检日志行：`mt-dep: 5 条数据边已声明，RM 顺序成立，检查通过`
  （两臂都有：userspace 走 stdout，fused 走 dmesg；已验证重建后 `.ko` 里确实有这一行）
