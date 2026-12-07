# 多任务 LET 转换方案

> 2026-12-06。基于当前分支实际代码核查（非推测），判断都附文件与行号。
> **修订说明**：初版方案假设"多任务需要从零写调度器"，核查后发现项目里已有
> `plc_multitask` 多任务 STRICT LET 实现（6 个不同周期 job，manifest 显示可整体
> 链接进内核）。本版据此重写，方案从"新建调度内核"改为"复用已有语义 + 补高精度路径"。

> **术语界定（2026-12-07 补，按代码核定，不按名字）**
>
> 本文标题与文件名沿用了"多任务"，但 `plc_multitask` 的准确形态是
> **单核非抢占的 cyclic executive**（多速率周期任务集 + LET 语义），不是抢占式多任务。
>
> | 能力 | 现状 | 依据 |
> |---|---|---|
> | 异构周期 / 相位 / LET 预算 | **有** | 6 job：1/5/10/20/100/500 ms，预算 0.8/3/5/2/15/30 ms |
> | 逐 job 截止期、超期、丢拍统计 | **有** | `plc_let_stat_exec` + `catch_up`，STRICT 下 `SKIP_MISSED` |
> | 优先级 | **仅"同时就绪时先跑谁"** | `pick_ready()` 只比较该先跑哪个 job |
> | 抢占 / 时间片 | **无** | `plc_let_dispatch()` 直接 `job->fn(job->ctx)` 跑到返回，无中途检查点 |
> | 独立栈 / 独立上下文 | **无** | 一个 `kthread`、一个栈，6 个 job 共用 |
> | 阻塞等待 / 故障隔离 | **无** | 一个 job 崩，整个宿主一起死 |
>
> 直接后果：`stats_heap`（500 ms 周期、LET 预算 30 ms、prio 1）一旦开跑，
> `watchdog`（5 ms 周期、prio 4，**优先级更高**）到期也只能排队，最坏等 30 ms = 6 个整周期。
> `deadline_miss` 能抓到，但现在 12 格全是 0，因为空载时每个 job 体只有几微秒。
>
> **任务间同步只是名义上的**：`task_sensor_fusion` 写 `g_fused_temp`、`task_pid_control`
> 读它，用 `pthread_mutex_lock`（被 Pass 映射到 `plc_mutex_lock`，32 槽 `spinlock_t`）。
> 但所有 job 在同一线程里顺序执行，这把锁**永不存在竞争**，一致性来自顺序执行，
> 不是来自锁，也与 D 组 `kf_stage_take()` 的版本门禁是两回事。一旦真把 job 拆到
> 不同上下文，这行立刻变成数据竞争 —— 这是真实的语义缺口，不只是叫法问题。
>
> **论文措辞**：不要写"真正的多任务"。写
> "6 个异构周期任务的 STRICT LET 任务集，按优先级在单核上非抢占顺序调度
> （cyclic executive）"。非抢占在这里是**可分析性的优点**（WCET 可直接相加、
> 无优先级反转、无锁竞争），但必须显式声明，否则读者会按抢占模型理解数字。

---

## 0. 结论

**能做，而且已经有成品。真正的问题不是"能不能"，而是"要哪一档精度"。**

项目里同时存在两条互不相同的 LET 路线：

| 路线 | 形态 | 多任务 | 相位精度 | 位置 |
|---|---|---|---|---|
| **A. plc_multitask** | C 源码整体链接进内核，`main` 跑 `plc_let_run*` | 6 个 job，1/5/10/20/100/500 ms（**非抢占**，见术语界定） | 中（`clock_nanosleep` 循环） | `examples/plc_multitask__多任务示例/`、`src/runtime/plc_let__LET.c` |
| **B. single_worker 生成器** | 编译期生成 `kf_slots[]` 槽表 + HARD hrtimer 桩 | ❌ 单任务单周期 | 高（C/D 组读 p50 1.25/1.28 µs） | `backend/synthesis/linux_kernel_single_worker.py` |

所以：

- 只要"多任务 LET 能跑通、有统计"→ **A 已经实现了，不需要新方案**。三个前提里已有两项落地：
  1. 现存 W5 数据是 **Pi 5 + `6.12.62+rpt-rpi-v8-rt`** 采的，按项目口径**已作废**，不能直接引用；
  2. ~~测量矩阵脚本不存在~~ → **已补齐（2026-12-06）**：
     `kfusion/scripts/paper/run_paper_multitask__论文多任务.sh` 在仓库历史中**从未提交过**，
     本次新写；它依赖的 `paper_common__论文公共.sh` 在目录重构 `014e39a` 时丢失，
     已从 `321d456` 原样恢复，仅给 `paper_parse_abs_max` 增加了 `MtSummary:` 分支；
  3. W5 的 `soak 3` 与 `stress 1–3` 四个 cell 从未补跑（当时被清理脚本误删 `.ko` 中断），
     本次按完整矩阵（2 baseline × 2 kind × 3 runs）重跑。
  剩下只有一步：在 Pi4（5.15-rt47）上实际跑完矩阵。
  → **已完成（2026-12-06，批次 `mt_20261206_183903`，12/12 格全绿）：
  fused 6–8× 于同源码用户态臂，实测数字与踩坑见 §9。**
- 要"多任务**且**拿到 B 的相位精度"→ 这才需要新工作，也就是本方案的目标。

**推荐目标：C 档——多任务 + 高精度。** 做法不是从零造第三套调度器，而是
把 A 的 job 语义搬进 B 的槽表模型。

---

## 1. 现状核查：A 路线到底做到什么程度

### 1.1 job 描述已经是完整的 LET 模型

`plc_multitask_scheduler__调度器.c:44-105` 里 6 个 job 的字段：

```c
{ .name, .fn, .ctx,
  .period_ns,   /* 周期 */
  .phase_ns,    /* 相位（pid 有 5 ms 偏移） */
  .let_ns,      /* 逻辑执行预算，超了计 let_overruns */
  .prio,        /* 同刻多 job 时谁先跑 */
  .flags }      /* PLC_LET_SKIP_MISSED */
```

这个模型比"单周期 + 拍内多组"更通用：**每个 job 有自己的周期、相位、预算、优先级**。
`linux_kernel_single_worker.py` 的 `kf_slot{phase_ns,kind,id,irq_path,let_op}` 缺的正是
`period` 与 `prio` 两个维度。

### 1.2 运行时的正确性做得不错

`src/runtime/plc_let__LET.c`：

| 性质 | 实现 | 评价 |
|---|---|---|
| **不漂移** | `js->next_release_ns = release_ns + period_ns`（:158），绝对时刻累加 | ✅ 这是 LET 的命门，做对了 |
| 追赶 | `plc_let_catch_up()`（:75-96），`SKIP_MISSED` 时整拍跳过 | ✅ 与 `skip_commit` 语义一致 |
| 同刻选举 | `plc_let_pick_ready()`（:98-116）按 `prio` 取最高 | ⚠ 只取**一个**，其余留到下一轮 |
| 相位偏差 | `release_jitter = now - release_ns`（:146） | ⚠ 见 §3，多任务下不可直接解释 |
| 预算超期 | `exec > let_ns → let_overruns`；`finish > release + period → deadline_misses` | ✅ |

### 1.3 它已经在内核里跑过

`manifests/manifest_plc_multitask__多任务优先级.env`：

```
FUSE_RUN_MAIN=1
FUSE_HOST=hrtimer
FUSE_LINK_RUNTIME_STUBS=1
FUSE_EXTRA_SOURCES='... src/runtime/plc_let__LET.c'
FUSE_HOT_PATH_FUNCTIONS='main,plc_let_run,plc_let_tick,...'
```

即：整个 C 程序（含调度器）被链接进内核，`main` 在 hrtimer 宿主里跑。
**这条路已经没有"能不能进内核"的问题了。**

> 证据范围要诚实：manifest 与源码证明它**可**这样构建、设计文档也记录了曾跑出结果，
> 但测量矩阵脚本缺失、现存数据来自已换掉的 Pi5/6.12 平台。所以"能跑通"有据，
> "现有数字可用"无据。

### 1.4 A 路线的精度天花板：实测差两个数量级

`kfusion/docs/paper/MULTITASK_EVAL__多任务评估.md:113-124` 留有一批 W5 数据
（Pi5 / 6.12 RT / 120 s / soak，**平台已作废，仅用于看量级**）：

| baseline | run | `abs_max_ns`（supervisor 1 ms job 的 release 偏差） | let_overrun |
|---|---|---:|---:|
| userspace | 1 | 242 372 | 0 |
| fused | 1 | 102 216 | 0 |
| userspace | 2 | 188 608 | 0 |
| fused | 2 | 208 150 | 0 |

即 **100–250 µs 量级**。对比 B 路线同一项目的实测：C/D 组读写 `|t_after − nominal|` p50 **1.25 / 1.28 µs**。

两者口径不完全相同（A 是"release 相对理想时刻"，含 `nanosleep` 唤醒；
B 是"hrtimer 到期 → 计时点"的入口），但**差 100 倍恰好印证了那条已经封顶的命题**：

```
A 的路径：定时器到期 → 唤醒 kthread → while 循环 → pick_ready 扫描 → dispatch → 统计 → job
B 的路径：hrtimer HARD 回调 → 直接 kf_let_exec → 两个 ktime_get 夹住 let_run
```

B 之所以是 µs 级，是因为它把**唤醒路径整段删掉了**（PR-10D 的结论：CFS→FIFO 之后，
差异只剩 ioctl 握手；真正贵的是"醒来"这一步）。A 无法删掉这一步，因为它是通用运行时、
必须允许任务里有阻塞语义。

**所以 A 的精度天花板不是调参能突破的，这是本方案存在的唯一理由。**

---

## 2. 目标：C 档怎么做

### 2.1 不造第三套调度器

原则：**调度语义**沿用 `plc_let`（它是项目级契约的另一半），**执行路径**沿用 B（hrtimer 槽表）。
两边各取所长，避免出现"三份 pick_ready 各算一遍"——这与项目一贯的"唯一实现"
原则（时间单递推 `schedule()` 只此一处、反馈死区只此一公式）一致。

### 2.2 核心改造：槽表加任务维度

B 路线现在的定时器推进是单计数器（`linux_kernel_single_worker.py:806-823`）：

```c
at = kf_base_ns + (s64)kf_cycle * period_us * 1000LL + kf_slots[kf_next_slot].phase_ns;
kf_next_slot++;  if (>= KF_N_SLOTS) { 0; kf_cycle++; }
```

一个 `kf_cycle` 只服务一个周期。改成每任务独立计数 + 每任务一个槽段：

```c
#define KF_N_TASKS %(ntasks)d

struct kf_slot {
    u8  task;          /* 新增 */
    s64 phase_ns;
    u32 kind;
    u32 id;            /* 任务内编号 */
    u8  irq_path;
    u8  let_op;
};

static const u32 kf_task_period_us[KF_N_TASKS] = { %(task_periods)s };
static const u8  kf_task_prio[KF_N_TASKS]      = { %(task_prios)s };
static u64 kf_cyc[KF_N_TASKS];
static u32 kf_slot_idx[KF_N_TASKS];

/* 槽表按任务分段：[off[t], off[t]+n[t])，段内仍用现有 _key 排序 */
static const u16 kf_task_off[KF_N_TASKS] = { %(slot_off)s };
static const u16 kf_task_num[KF_N_TASKS] = { %(slot_num)s };

static inline s64 kf_task_due(u32 t)
{
	return kf_base_ns
	     + (s64)kf_cyc[t] * (s64)kf_task_period_us[t] * 1000LL
	     + kf_slots[kf_task_off[t] + kf_slot_idx[t]].phase_ns;
}

/* 最小到期；同刻按 prio 再按 task id 打破（确定性，保证可复现） */
static u32 kf_pick_task(void)
{
	u32 t, best = 0;
	s64 bd = kf_task_due(0);
	for (t = 1; t < KF_N_TASKS; t++) {
		s64 d = kf_task_due(t);
		if (d < bd || (d == bd && kf_task_prio[t] > kf_task_prio[best])) {
			bd = d; best = t;
		}
	}
	return best;
}
```

`kf_advance()` 只推进 `kf_slot_idx[t]`，越界才 `kf_cyc[t]++`。
**不动其它任务**——这是与旧 `kf_advance_slot()`（全局单游标）最本质的区别。

**为什么仍用单 hrtimer**：LET 的资产是相位精度。N 个独立 HARD 回调会叠加唤醒开销，
且回调顺序不确定。单定时器 + 线性取最小，N=4 时约 20–30 ns（A72），相对 400 µs 相位可忽略；
且这段在 `kf_let_exec` 的计时点之外，不进被测窗口。

### 2.3 就绪门禁必须按任务隔离

现在是单例（`:441 static struct kf_stage_mark kf_mark;`），多任务下会被互相覆盖：

```c
static struct kf_stage_mark kf_mark[KF_N_TASKS];
static unsigned long kf_ready_stale[KF_N_TASKS];
```

`kf_mark_stage(task, ...)` / `kf_stage_take(task, ...)` / `kf_let_gate_take(task, ...)`
全部加 task 参数，调用点从 `ev.task` 取。

**这不是性能问题，是静默错值**——和上一轮修掉的 `kf_let_ready` 单布尔同一类错误，
维度从"组"升到"任务"。阶段 1 必须带用例：**A 超时不得影响 B 的发布**。

### 2.4 契约 v2（兼容 plc_let 的 job 描述）

```json
{
  "version": 2,
  "tasks": [
    { "name": "ctrl", "period_us": 1000, "deadline_us": 1000, "prio": 7,
      "let_us": 800,
      "pins": { "stage_commit": { "phase_us": 400, "path": "irq", ... } } },
    { "name": "log", "period_us": 2000, "deadline_us": 2000, "prio": 3,
      "let_us": 300,
      "pins": { ... },
      "inputs": [ { "var": "g_cmd", "from": "ctrl", "version": "g_cmd_ver" } ] }
  ],
  "shared_objects": [
    { "name": "g_cmd", "writer": "ctrl.stage_commit",
      "readers": ["log.stage_fetch"], "version": "g_cmd_ver" }
  ],
  "timing_constraints": { "utilization_max": 0.85 }
}
```

字段命名刻意与 `plc_let_job` 对齐（`period_us`/`phase_us`/`let_us`/`prio`），
这样同一份契约既能驱动生成器，也能（必要时）降级成 `plc_let` 的 job 表，
两条路线共享一个事实源。

**兼容规则（写死）**：`tasks` 缺省 ⇒ 等价于单任务
`[{name: <原 task>, period_us: <原>, pins: <原 pins>}]`，产物必须与改造前**逐字节相同**（§5）。

---

## 3. 测量学：多任务必须多记一个量

这是本方案里最容易被忽略、但会直接毁掉结论的一点。

单任务时：

```
jitter = t_after − nominal = 入口延迟 + 函数体
```

多任务时，同刻/邻近时刻多个 job 只能串行（单核物理限制），后跑的 job：

```
jitter = (被前序 job 占用的排队等待) + (入口延迟) + (函数体)
         └────────── queue_wait ─────────┘
```

`plc_let` 现在的 `release_jitter = now − release_ns`（:146），其中 `now` 是 pick 时刻，
**已经包含了前面 job 的执行时间**。如果不拆开，就无法回答"多任务下相位是否仍准"——
因为分不清"准不准"和"排队排了多久"。

所以样本必须三分：

```c
struct kf_let_sample {
    u32 cycle_id;
    u8  task;        /* 新增 */
    u8  op;
    u8  status;
    u8  ctx;
    s64 nominal_ns;
    s64 start_ns;    /* 新增：进入 job 体的时刻 */
    s64 t_before_ns; /* 现有的两个计时点保持不动 */
    s64 t_after_ns;
    u32 version;
} __packed;          /* 32 B → 41 B，hdr.sample_bytes 需同步 */
```

统计三列，**不可合并**：

| 量 | 定义 | 回答什么问题 |
|---|---|---|
| `queue_wait` | `start_ns − nominal_ns` | 同核上被别的任务挤掉多少（调度问题） |
| `entry` | `t_before_ns − start_ns` | 回调/唤醒路径的入口延迟（与单任务可比） |
| `total` | `t_after_ns − nominal_ns` | 端到端，对外承诺的那个数 |

**只有 `entry` 可以与单任务基线（C/D 组 1.25 µs）直接比较。**
`total` 在多任务下必然变大，那不是退化，是排队。把 `total` 拿去和单任务比，
会得出"多任务精度差 3 倍"的错误结论。

---

## 4. 判据侧

| 判据 | 做法 | 现状 |
|---|---|---|
| 每任务时间线 | `schedule(groups_of_task)` 各跑一遍 | 可直接复用 `temporal_model.schedule()` |
| **单核利用率** | `U = Σ_t (Σ C_i / P_t) ≤ U_max`（默认 0.85） | **新增，约 30 行；必须硬拒** |
| 相位冲突 | 同刻两任务槽允许共存，但需算串行导致的 `queue_wait` 上界是否超 `let_us` | 新增，复用 `timeline()` |
| 跨任务数据 | 生产者任务 ≠ 消费者任务 → `rate_ratio()` | **已有**（`temporal_model.py:160`） |
| 跨任务版本 | 无相位证明 → `prev_period` | **已有**（`ir/version_deps.py`） |
| 跨任务成环 | A 消费 B、B 又消费 A：按环分类判相位反向边 | 已有，需把"任务"加进环的节点类别 |

**利用率必须 fail-closed**：单核 `U > 1` 时，"逻辑时刻 = 物理时刻"这个前提直接不成立，
生成出来的代码是"看起来对、必然超期"的。与项目"整方案合法性只认 verify 门禁"一致，
不能只给 warning 继续生成。

---

## 5. 分阶段（目标 C 档）

### 阶段 0：契约与示例（1–2 天）
- 契约 v2 schema + 解析器（含兼容规则）
- 两任务最小例：`ctrl` 1 ms（0/400/500/700）+ `log` 2 ms（0/1000），无跨任务数据
- 验收：`util = 0.6` 通过；`tasks` 缺省时产物与 HEAD 逐字节一致

### 阶段 1：槽表多任务化（4–6 天）← 主要工作量
- `kf_slot.task`、`kf_cyc[]`、`kf_pick_task()`、`kf_advance()` 按任务推进
- 门禁数组化、三层计时（`start_ns`）
- 验收（板上）：
  1. 两任务 `ver` 独立递增，比值 = 周期比（2:1）
  2. **A 超时不影响 B**（门禁隔离）
  3. 单任务回归：`.text` 逐字节不变
  4. `entry` 的 p50 与单任务基线同量级（±20% 内）

### 阶段 2：跨任务数据语义（3–5 天）
- `shared_objects` 的 writer/readers 带任务前缀；按 `rate_ratio` 选 `prev_period` / `same_period`
- 验收：2 ms 生产 + 1 ms 消费 → 消费者每两拍拿到一次新版本，`version_mismatch_cycles = 0`；
  反向（1 ms 生产 + 2 ms 消费）不出现半更新

### 阶段 3：判据与验证（3–4 天）
- 利用率硬门禁、相位冲突上界、多任务时间线合并
- 验收：构造 `U = 1.15` 夹具必须被拒，错误信息指出哪个任务超载

### 阶段 4：取证与实验（3–5 天）
- dump 按 task 切分；三列统计（queue_wait / entry / total）
- 实验：N = 1 / 2 / 4，同口径（performance 1.8 GHz、5 × 60 s、截预热 10 s）
- 结论只能写"多任务引入的 `queue_wait` 是多少、`entry` 是否退化"，
  **不能写"多任务比单任务好/差"**

合计 **2–2.5 周**，阶段 1 占一半。

---

## 6. 回归门禁（不可省）

改造最大的风险不是"任务集跑不通"，而是**把已经测好的单任务结论弄脏**。
四组主表（A 8.31 / B 7.95 / C 1.25 / D 1.28 µs）花了整整两天才拿干净。

1. **`.text` 逐字节**：`tasks` 缺省时生成的 `.ko`，`.text` 段 sha256 必须与 `e7f5892` 产物一致
   （方法同上一轮 C/D 共用宿主：`objcopy -O binary --only-section=.text` + `cmp`）。
2. **旧数据不动**：`results/let_jitter_20261121/` 不重测、不覆盖；
   多任务实验另放 `results/multitask_let_2026xxxx/`。
3. **N=1 时零分支残留**：新增逻辑用 `#if KF_N_TASKS > 1` 包住，或退化为恒等
   （N=1 时 `kf_pick_task()` 返回 0，编译器应优化掉）。

---

## 7. 不做什么

- **不做动态任务创建/销毁**：相位必须编译期钉死，运行时变周期等于放弃判据。
- **不做跨核迁移**：任务绑核是 `isolcpus` + `FIFO` 的前提。
- **不做抢占式多任务**：抢占会让低优先级任务的相位被推迟，与 LET 语义直接冲突。
  单核多任务必须是"**非抢占 + 静态相位**"。
- **不合并 A 与 B 两套运行时**（本轮不做）：`plc_multitask` 定位"通用、全语义、中等精度"，
  生成器定位"高精度实验装置"。合并会同时伤害两端。只需**共享 job 描述字段**（§2.4）。

---

## 8. 三个需要拍板的点

1. **要哪一档？**
   - 只要能跑多任务、有统计 → **用 A（plc_multitask）**。但需先补
     `run_paper_multitask__论文多任务.sh`（缺失）+ 在 Pi4/5.15-rt47 上重跑，
     约 3–5 天，出的是 100 µs 量级的数据。
   - 要"多任务 + 1.25 µs 级精度" → 做本方案 C 档，2–2.5 周。
   - 两者不冲突：A 的数据可以先出（作为"通用运行时"的基线），C 再回答"精度能到多少"。
2. **任务数上限定多少？** 建议 `KF_N_TASKS ≤ 4`（线性扫描成本与 GPIO 针数都够用）。
3. **利用率上限硬拒还是警告？** 建议硬拒（fail-closed）。

---

## 9. A 档实测结果（2026-12-06，Pi4 5.15.49-rt47 PREEMPT_RT）

**口径**：6 个异构周期 job（1/5/10/20/100/500 ms，STRICT LET）的单核非抢占
cyclic executive，CPU3 `isolcpus` 隔离，
`performance` 1.8 GHz，每格前 90 s 静置，**两臂等长窗口 130 s**（=120 s 测量 + 10 s 稳定期，
fused 的计数器从 insmod 起算，见 §9.2），3 轮 × 2 baseline × 2 kind，
批次 `mt_20261206_183903`，12/12 格 `exit_code=0`、`spike_resync=0`。

| Baseline | soak（L2 断网） | stress（L1 + hackbench CPU0-2） |
|---|---|---|
| userspace（taskset+chrt FIFO99） | **27.8** µs（27.4–31.3） | **40.3** µs（38.7–55.3） |
| fused（PLCFusion `.ko`，hrtimer 宿主） | **242.9** µs（220.4–247.7） | **245.2** µs（244.4–247.7） |
| 比值 | **8.7×** | **6.1×** |

- 表内为 `abs_max`（1 ms 主周期最大偏差）的**中位数与极差**，不报均值——均值被异常拍拉偏。
  逐轮明细见 `kfusion/results/paper/multitask/paper_multitask_summary.md`。
- `cycles` 两臂均 ≈130000，窗口确实等长；`let_overrun=0`、`deadline_miss=0`、`skipped=0`。
- **结论**：A 档的精度天花板是结构性的，实测 **6–8×** 于同源码用户态臂，落在方案 §0 预估的
  100–250 µs 量级内。瓶颈不在计算体，而在"hrtimer 到期 → 唤醒线程 → `while` →
  `pick_ready` → `dispatch`"这条唤醒路径上（与 PR-10C/10D 的结论一致：跨界与握手占大头）。
  要 1.25 µs 级精度必须走 C 档的单 hrtimer 直调，而不是把 A 档调参。

### 9.1 这一轮踩过的三个坑（都已修，会重犯）

1. **L2 断网把 SSH 弄死 2 小时**：soak 格位 `ip link set eth0 down` 后 teardown 只做
   `ip link set up`，链路 down 时 dhcpcd 已把 L3 摘掉 → 有链路无 IP。当时误判成"板子卡死"。
   现在 `rt_host_isolate` 会快照 addr/gw，teardown 三级恢复（等 dhcpcd → `dhcpcd -n` →
   回填快照）+ `carrier=0` 时再弹一次链路。板上两次真实回归均 30 s 内自愈。
2. **两臂窗口不等长**：fused 的 `cycles` 从 insmod 起算，稳定期 10 s 也被算进 `abs_max`
   （首轮实测 cycles=130007 vs 119994，r1 多出一个 252 µs 的预热残峰）。现改为
   userspace 也跑 `DURATION_SEC + MT_SETTLE_SEC`，两臂等长，CSV `notes` 记 `window=Ns`。
3. **CSV 列序错位**：表头是 `run_id,timestamp,...`，写入却把 wall-clock 放第 1 列、
   STAMP 放第 2 列，整行错一列 → 批次过滤失效。已改正，旧 CSV 归档为
   `paper_multitask_merged_20261206_1537.csv`。

### 9.2 仍未做

- **抢占、per-job 独立栈、故障域**（能力缺口，非测量缺口）：现有实现是单 kthread
  非抢占 cyclic executive。真要叫"多任务"需 per-job RT 线程/独立 hrtimer + 抢占 +
  独立栈 + per-task watchdog，属 C 档之外再一层。折中办法是保留非抢占，但在 job 体内
  插超预算检查点，超过 LET 预算就 abort 当前拍并记 fault，这样"一个 job 拖垮整系统"
  就不会发生；代价是 job 体要配合插桩。
- 多任务侧的负载梯度（A 档只在 soak/stress 两档上测过，没有梯度）。
- 每 task 的分层计时（queue_wait / entry / total），这是 C 档要引入的量；A 档只有总偏差。
- GPIO 外部计时交叉验证（当前 `kf_gpio_mark` 只做在单任务生成器上，多任务宿主还没接）。

### 9.3 从单任务负载实验得到的部署约束（2026-12-07 补）

单任务四组的负载实验（`docs/PAPER_WALKTHROUGH` §5.10 / §5.11）有三条直接约束到 A 档：

1. **压别的核不管用。** 在 cpu0–2 把 CPU 压到实测 98.5%，四臂 p50 全部 1.00×（§5.10 表 1）。
   soak / stress 两档（L2 断网、hackbench 压 cpu0–2）之所以只让 A 档从 27.8 涨到 40.3 µs，
   是因为它们本来就不在测量核上——**这两个档位测不到 A 档真正的软肋**。
2. **同核工作集才致命。** 同一个核上另起一个 100% 占用的任务，最短路径从 1.36 → 2.49 µs
   （1.83×），主因是 1 MiB **L2 容量**被灌满，不是 CPU 占用、也不是 DRAM 带宽、也不是中断
   （§5.11 五档中断率跨档不变）。而 A 档 cyclic executive 恰恰是"6 个 job 塞进同一个核"——
   job 之间的工作集就在互相抢 L2。
3. **部署约束因此不是"用 isolcpus"，而是"独占核"。** `isolcpus=3` 只挡调度器自动迁移，
   挡不住显式 `taskset` 上去的同核任务（§5.10 结论 4，含 SCHED_FIFO 的 A 也一样变慢）。
   多任务节点要保精度，必须保证测量核上除本 job 集外**没有任何**其他可运行任务。

对应的**未测缺口**：多任务侧的工作集梯度——即 job 数与 job 工作集大小对 A 档 `abs_max` 的影响。
现有 243 / 245 µs 是在"核上只有本 job 集"的前提下测的，job 间 L2 竞争的影响尚未量化。

