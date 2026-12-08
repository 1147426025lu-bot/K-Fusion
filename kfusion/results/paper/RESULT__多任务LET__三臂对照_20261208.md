# RESULT — 多任务 LET：用户态 / 内核 FIFO / 内核 CFS 三臂对照（2026-12-08）

> **一句话**：把同一套 6 job 单核 schedule 放进 `.ko`，在**统一 `SCHED_FIFO 99`**、睡眠不分块的
> 前提下，主周期唤醒延迟 p50 比用户态低 **23–29%**、p99.9 低 **21–23%**，6 个格子（3 轮 × 2 负载）
> 全部同向；而**调度类本身是量级变量**——同一个 `.ko` 退回 CFS 就慢 2.07–2.38×（p50）、3.38×（p99.9）。

对应正文：`docs/PAPER_WALKTHROUGH__论文全貌与实验设计.md` §5.12。
作废批（12-06）说明见文末——那批的"8.7×"不得再引用。

---

## 1. 平台与口径

| 项 | 值 |
|---|---|
| 板卡 / 内核 | Pi4B Rev1.5 / `5.15.49-rt47` PREEMPT_RT（`realtime=1`，HZ=1000） |
| 隔离 | `isolcpus=domain,managed_irq,3` `nohz_full=3` `rcu_nocbs=3` `irqaffinity=0-2` `workqueue.cpumask=7` |
| 调频 | `performance`（1.8 GHz），每格前重设 |
| 测量核 | CPU3（隔离核） |
| 负载 | soak = iso 2（安静 L2）；stress = iso 1 + `hackbench -l 8 -pipe 1` 钉 cpu0–2 |
| 窗口 | 130 s = 10 s 预热 + 120 s 计时；`cycles` 129994–130166 |
| 代码 | 三臂**同一次构建**；`fused` 与 `fused_cfs` 是**同一个 `.ko`**，只改 module param |

三个 module param 决定口径，缺一个就不是单变量：

| param | 本批值 | 作用 |
|---|---|---|
| `fused_prio` | 99（`fused`）/ 0（`fused_cfs`） | 99 → `SCHED_FIFO 99`（`sched_setattr_nocheck`）；0 → 保持 `SCHED_OTHER` |
| `fused_sleep_chunk_us` | **0** | 0 = 整段一次睡，与 `clock_nanosleep` 等价；历史默认 100 会把 1 ms 切 10 段 |
| `fused_cpu` / `fused_hrtimer_cpu` | 3 / 3 | worker 与 hrtimer 都钉隔离核 |

用户态臂：`taskset -c 3 chrt -f 99`，`KF_MT_TRACE` 落逐拍轨迹。

---

## 2. 主周期唤醒延迟 p50（µs，逐轮 → 跨轮中位 [极差]）

| 负载 | userspace FIFO99 | fused FIFO99 | fused CFS | fused ÷ userspace | fused_cfs ÷ fused |
|---|---|---|---|---|---|
| soak | 10.59 / 10.45 / 10.54 → **10.54** [10.45–10.59] | 7.43 / 7.45 / 7.47 → **7.45** [7.43–7.47] | 17.75 / 17.70 / 17.72 → **17.72** [17.70–17.75] | **0.71×** | **2.38×** |
| stress | 17.71 / 17.60 / 17.34 → **17.60** [17.34–17.71] | 13.57 / 13.29 / 13.70 → **13.57** [13.29–13.70] | 28.15 / 28.83 / 28.06 → **28.15** [28.06–28.83] | **0.77×** | **2.07×** |

跨轮极差最宽 0.41 µs（`fused` stress），三臂在格内都很稳——没有 12-06 批那种"轮间差一倍"的假波动。

## 3. p99.9（µs，同一批逐拍轨迹）

| 负载 | userspace | fused | fused CFS | fused ÷ userspace | fused_cfs ÷ fused |
|---|---|---|---|---|---|
| soak | 17.92 | **13.88** | 35.52 | 0.77× | 2.56× |
| stress | 30.50 | **24.05** | 81.28 | 0.79× | 3.38× |

`fused_cfs` 在 stress 下的 p99.9 是 81 µs——**超过 1 ms 周期的 8%**，这一档在控制回路里不可用。

## 4. 主周期 abs_max（µs，每轮一个值，跨轮中位）

| 负载 | userspace | fused | fused CFS |
|---|---|---|---|
| soak | 31.1 [29.6–35.4] | **22.7** [21.9–22.8] | 60.7 [58.3–67.1] |
| stress | 38.5 [37.7–39.8] | **30.2** [29.9–32.6] | 99.9 [98.8–111.1] |

`abs_max` 与 p99.9 同向，但两者是**不同风险量**（一个是窗口内最坏，一个是 99.9% 分位），
不合并成单一倍数结论。

---

## 5. 统计

| 对比 | 同向格数 | 单侧符号检验（单量） | 两量 Bonferroni |
|---|---|---|---|
| fused p50 < userspace p50 | 6/6（3 轮 × 2 负载） | 1/2⁶ = 0.0156 | — |
| fused p99.9 < userspace p99.9 | 6/6 | 0.0156 | **0.031** |
| fused_cfs > fused（p50 / p99.9） | 6/6 | 0.0156 | 0.031 |

按 §3.2 第 9 条纪律：报中位与极差、同向轮数、符号检验；两量同时比较时做 Bonferroni。

---

## 6. 三张图

`figs_mt/` 下：

| 文件 | 内容 | 用途 |
|---|---|---|
| `fig1_late_series.png` | 6 格（3 臂 × 2 负载）× 每轮一条线，1 s 桶的 p99（粗）与 max（细） | 看抖动随时间的形状，有没有台阶/漂移 |
| `fig2_tail_bars.png` | 6 格的 p50/p90/p99/p99.9/max，log y | 看尾部有多厚 |
| `fig3_run_spread.png` | 每格 3 个点 + 跨轮中位 + 极差标签 | 看跨轮稳定性（防止拿单轮当结论） |

`multitask_trace_summary.csv` 是逐 trace 的拍数与 p50/p99.9，图与表同源。

> 读图注意：fig1 左下（userspace stress）最后一秒的下探是**末桶不完整**（窗口边界只含部分拍），
> 不是真实改善。

---

## 7. 为什么 12-06 那批的"8.7×"作废

那时报告 fused 242 µs vs userspace 27.8 µs，得"内核化慢 8.7×"。真实原因是**两处口径错误叠加**：

1. **调度类错配**：用户态 `chrt -f 99`，内核 kthread 从未设调度类（CFS）。测的是
   "CFS 唤醒延迟 vs FIFO 唤醒延迟"，与运行位置无关。同一批里 `fused_cfs` 臂现在给出直接证据：
   同一个 `.ko`、同一份代码，只把 `fused_prio` 从 99 改成 0，p50 就从 7.45 变 17.72（2.38×）。
2. **睡眠分块**：`PLC_HR_SLEEP_CHUNK_NS = 100 µs`，1 ms 睡眠被切成 10 段，每段各付一次
   "定时器到期 → 线程被调度到"。改 `chunk=0` 后实测 p50 **129.27 → 26.15 µs**，
   差额 ≈ 10 × 10 µs，与分段数一致。

修正后方向**反转**。12-06 的 12 行仍在 CSV 里作原始台账保留，但**不得进任何表、图、正文**；
文件实体已移入 `aborted_20261208_1343/`（13:43 那批只跑完 1 格就掉链，同批作废）。

---

## 8. 本批不能主张

- **尾部只有 p99.9 与单值 abs_max**，没有"n 个 9"的完整曲线；逐拍环容量 2¹⁹ 事件，
  本批 177 130 条未溢出，但若把 6 个 job 全设成 1 ms 周期（130 s × 6 = 780 k）会覆盖最早事件。
- **只有 A 档**（6 job、单核、100–250 µs 量级）。C 档"读写真的在硬中断里"的高精度多任务未做。
- **没有多任务 × 同核工作集梯度**：stress 只有 hackbench 一档，不能反推 L2 容量在多任务下的敏感度
  （§5.11 的 5 档探针没用到多任务上）。
- 没有跨核/跨域场景，也没有 XIPC 版本协商参与。

---

## 9. 复现

```bash
# 板上，root
cd /home/pi/K-Fusion/kfusion
PAPER_RUNS=3 DURATION_SEC=120 MT_SETTLE_SEC=10 \
BASELINES=userspace,fused,fused_cfs MEASURE_KINDS=soak,stress \
bash scripts/paper/run_paper_multitask__论文多任务.sh

# 出图（板上直接出，PNG 再取回）
python3 scripts/paper/plot_multitask_trace__多任务逐拍出图.py \
    --dir results/paper/multitask -o results/paper/multitask/figs_mt
```

18 格约 72 分钟（每格 130 s 窗口 + 90 s PRE_IDLE + 隔离装拆）。

---

## 10. 环境坑（本轮踩到的，会影响后续所有长测）

1. **`ethtool --set-eee eth0 eee off` 不持久**。Pi 的 bcmgenet 在 EEE 使能状态下会周期性
   `Link is Down/Up`（13:43 那批就是 13:47:56 掉链后才作废的）。每 boot 需重设。
2. **测量期间 Pi 不响应新的 ARP 请求 / 新 SSH 连接，但已建立的连接正常**。所以
   "ping 不通 + 新 SSH 连不上"**不等于**机器挂了——14:22 那批在我判定"又失联"之后仍然完整跑完了
   18 格（15:34 结束）。判断板上是否在跑，要看**已有连接的输出**或板上日志文件，不要只 ping。
3. journald 只有当前 boot 的记录（断电重启会丢上一次），排障要靠 `tee` 落到 `/home/pi/` 的日志文件。
