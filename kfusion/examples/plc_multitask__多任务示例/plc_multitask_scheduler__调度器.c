/*
 * plc_multitask_scheduler__调度器.c — STRICT LET job 表与运行入口
 */
#include <stdio.h>
#include <string.h>

#include "plc_multitask__多任务.h"

struct plc_let_runtime g_mt_let;

static void let_wrap_sensor(void *ctx)
{
	(void)ctx;
	task_sensor_fusion();
	g_mt_task_runs++;
}

static void let_wrap_pid(void *ctx)
{
	(void)ctx;
	task_pid_control();
	g_mt_task_runs++;
}

static void let_wrap_alarm(void *ctx)
{
	(void)ctx;
	task_alarm_log();
	g_mt_task_runs++;
}

static void let_wrap_stats(void *ctx)
{
	(void)ctx;
	task_stats_heap();
	g_mt_task_runs++;
}

static void let_wrap_watchdog(void *ctx)
{
	(void)ctx;
	task_watchdog_poll();
}

/* prio 是**同拍就绪时的 dispatch 顺序**（plc_let_pick_ready 取最大者），
 * 不是 OS 线程优先级（线程优先级由宿主 fused_prio / chrt 给）。
 *
 * 默认按 rate-monotonic 排：1 ms > 5 ms > 10 ms > 20 ms > 100 ms > 500 ms。
 * M1a 之前 watchdog(5 ms) 排在 sensor(10 ms) 之后，违反 RM。
 *
 * 数组顺序**故意不动**（supervisor, sensor, pid, watchdog, alarm, stats）：
 * 逐拍轨迹里 `job` 列就是数组下标，改顺序会让旧 trace 被新脚本静默错标。
 * 调度只看 prio，不看数组顺序，所以 RM 重排不需要挪位置。
 *
 * 单变量对照：编译时加 -DMT_LEGACY_PRIO 可回到旧 prio，**只用于**
 * "重排会不会把 late/exec 弄差"的 A/B。该臂下 RM 检查降级为告警（见
 * mt_dep_check_config），其余判据照旧，所以它不能当正式配置用。 */
#ifdef MT_LEGACY_PRIO
#define MT_PRIO_SUPERVISOR 7
#define MT_PRIO_WATCHDOG   4
#define MT_PRIO_SENSOR     6
#define MT_PRIO_PID        5
#define MT_PRIO_ALARM      3
#define MT_PRIO_STATS      1
#else
#define MT_PRIO_SUPERVISOR 7
#define MT_PRIO_WATCHDOG   6
#define MT_PRIO_SENSOR     5
#define MT_PRIO_PID        4
#define MT_PRIO_ALARM      3
#define MT_PRIO_STATS      2
#endif

/* 这里原来是手写的 mt_let_jobs[]（M1a 版，6 条 job 的 period/phase/let/prio/flags）。
 *
 * M2 起改为**从时序计划生成**：
 *     examples/plc_multitask__多任务示例/mt_jobs.plan.json
 *         → scripts/fusion_codegen__生成融合代码.py --mt-jobs-out
 *         → examples/plc_multitask__多任务示例/mt_jobs_generated__任务时序表.h
 *
 * 这样「编译器 → 内核多任务」是 plan → 生成头 → ignite → .ko 一条链：
 * 时序契约由编译器出口产出，.ko 里的表不再是手抄的。生成物入库、可 diff；
 * 改了周期/相位/let/prio 就要重新生成，否则 --mt-jobs-check 退出码 1：
 *
 *     python3 scripts/fusion_codegen__生成融合代码.py \
 *         examples/plc_multitask__多任务示例/mt_jobs.plan.json \
 *         --mt-jobs-check examples/plc_multitask__多任务示例/mt_jobs_generated__任务时序表.h
 *
 * include 位置在 prio 宏之后：生成表里的 .prio 引用 MT_PRIO_*，而那两个定义
 * 块是 -DMT_LEGACY_PRIO 对照臂的唯一差异点，必须先生效。
 *
 * 路径可覆盖（MT_JOBS_HEADER）：反例臂要跑"声明写错了"的表，只能换表，
 * 不能换运行时里的判据 —— 后者才叫单变量实验。默认仍是入库的那份。
 * ========================================================================= */
#ifndef MT_JOBS_HEADER
#define MT_JOBS_HEADER "mt_jobs_generated__任务时序表.h"
#endif
#include MT_JOBS_HEADER

/* 宿主口径（M4b）：按宿主分治的表会带这两个宏；手写表（自测里的反例表、
 * M1a 的旧表）没有它们 —— 给"未声明"的兜底而不是让它编不过，否则换表做
 * 单变量实验时就被迫改表以外的东西，那就不是单变量了。 */
#ifndef MT_JOBS_ACTIVE_HOST
#define MT_JOBS_ACTIVE_HOST "single"
#endif
#ifndef MT_JOBS_HOSTS_DECLARED
#define MT_JOBS_HOSTS_DECLARED MT_JOBS_ACTIVE_HOST
#endif

/* 测量姿势查询（M4c）。窗口是"相对 release 的端到端偏移"，它里面含着该宿主的
 * 派发/唤醒延迟 —— 所以只有在**规定的测量姿势**下，那些数才在描述契约：
 *   · 整段一次睡（分块=0）：分块>0 时每块白付一次唤醒延迟，1 ms 睡 10 块
 *     累计 +45~55 µs，读偏移整体平移、read_late 必然全晚（§5.26 的 2×2）；
 *   · worker 走 SCHED_FIFO：CFS 只动尾部（读 max 23→2989 µs）。
 * 两个都不是"宿主性质"，是**测量姿势**。缺省值恰好是两个都错（chunk=100、
 * prio=0），所以"忘了带参数"必然产出一份看起来像结论的错数据。
 *
 * 两个宿主各定义一次：
 *   内核  src/plc_hrtimer_core.c（分块生效值）/ src/plc_fused_host.c（prio、逃生开关）
 *   用户态 plc_multitask_uspace_stubs.c（用户态没有分块这回事，返回规范值）
 * 少定义一处就是链接失败，不会静默落到"看起来通过"。 */
extern unsigned long long plc_hr_sleep_chunk_ns_get(void);
extern int plc_fused_worker_prio_get(void);
extern int plc_win_allow_noncanonical_get(void);

/* 窗口判据是否可用（M4c）。1=可用；0=这轮姿势非规范且显式开了逃生开关，
 * 此时 read_late/write_late/write_early 全部**不参与结论**，只描述分块/CFS 影响。 */
static int g_mt_win_verdict = 1;

/* setup 是否走完（M4c）。拒启时 main 仍会调 mt_print_summary(1) —— 那是为了把
 * setup 阶段的诊断留在日志里，不是因为有样本。此时 plc_let 还没 init，窗口/
 * 违约数一条都没有：打"不适用"而不是打一排 0，否则"全 0"会被当成结论
 * （而且未 init 时 get_stats 的 out 曾是栈垃圾，打出 1.8e19 那种天文数）。 */
static int g_mt_let_ready;

/* ===========================================================================
 * 跨任务数据边声明（唯一真值）
 *
 * 为什么需要
 * ----------
 * mt_let_jobs[] 只说"谁什么时候跑"，不说"谁读谁写的变量"。任务之间靠
 * pthread_mutex + 全局变量拿最新值，代码隐含假定 lag=0（同拍可见）。但
 *   pid 每 20 ms 才更新 g_alarm_active，watchdog 每 5 ms 读一次
 * → 中间三拍必然重复读同一版本。把"读到 15 ms 前的值"当成"最新值"，
 * 看门狗告警响应的隐含假设就不成立了。所以把每条边写下来：谁产、谁消、
 * 允许的数据年龄上界。
 *
 * 判据（与 ir/multitask_dep_check__多任务依赖判定.py 同一算法，两份实现）
 * ----------------------------------------------------------------------
 *   消费者第 k 拍 release 于 t_c = phase_c + k·P_c；
 *   能读到的最新版本 commit 于 t_p + let_p <= t_c（t_p = phase_p + m·P_p）；
 *   age = t_c - (t_p + let_p)，取各拍最坏值。
 *   age >= P_c   ⇒ 消费者本拍释放时手上是上一拍之前的数据（prev_period）；
 *   age <  P_c   ⇒ 同拍内新数据（same_period）。
 * max_age_ns 填**名义**最坏 age（不超期、无抖动）。抖动与 let 超期由运行时
 * let_overruns / release_jitter 单独计，不折进本表——否则声明会随噪声漂。
 *
 * 本表是 fail-closed 的：mt_dep_check_config() 在 setup 时用同一算复核，
 * 只要上表任何一条边漏登、age 与声明不等、或 prio 违反 RM，就直接返回 -1。
 * ========================================================================= */

/* 这里原来有两张手写表（mt_job_io[] 与 mt_dep_edges[]，M1a 版）。
 *
 * M1b 起改为**从任务函数体抽取生成**：`ir/mt_contract__任务契约抽取.py` 对 job 的
 * 执行体做调用闭包，收集对非 static 跨文件全局的读写，把"写者 → 每个读者"配成边，
 * 再按 period/phase/let 算名义最坏 age，输出 mt_contract_generated__任务契约自动生成.h。
 * 生成物入库、可 diff；改了任务函数体或时序参数就要重新生成：
 *
 *     python3 ir/mt_contract__任务契约抽取.py --check     # 与生成物比对，漂移即退出码 1
 *     python3 ir/mt_contract__任务契约抽取.py --emit-header \
 *         examples/plc_multitask__多任务示例/mt_contract_generated__任务契约自动生成.h
 *
 * 与 M1a 手写表的两处差异（都是手写表里**标注性**的项，不是边）：
 *   · sensor_fusion 的 g_sensors 是 tasks.c 里的 static，只有它自己读写 ——
 *     抽取规则只认跨文件全局，故不再列入。它本来就不产生跨任务边。
 *   · stats_heap 读的 g_mt_task_runs 是运行时计数，没有生产者 job ——
 *     归入 R4 记账白名单，同样不再列入。
 * 两者都不参与边集合，故 mt_dep_edges 与 M1a 完全一致（5 条、age 逐项相同），
 * 运行时行为不变（板上逐拍等价已验，见 docs §5.16）。
 *
 * 判据不变，仍是 fail-closed：mt_dep_check_config() 在 setup 时用同一算法复核
 * 每条边（prod 真写 / cons 真读 / age 与配置一致 / 无漏登），加上 RM 检查，
 * 任何一条不符就返回 -1 拒绝启动。
 * ========================================================================= */

#include "mt_contract_generated__任务契约自动生成.h"

static const char *mt_io_has(const char *const *list, const char *var)
{
	unsigned i;

	for (i = 0; i < MT_IO_MAX && list[i]; i++)
		if (strcmp(list[i], var) == 0)
			return list[i];
	return NULL;
}

static int mt_find_job(const char *name)
{
	unsigned i;

	for (i = 0; i < MT_LET_JOB_COUNT; i++)
		if (strcmp(mt_let_jobs[i].name, name) == 0)
			return (int)i;
	return -1;
}

/* 生产者的声明写窗（0 = 未声明）。单独抽出来只为让故障注入能改一处。 */
static uint64_t mt_prod_write_win_ns(int pi)
{
#ifdef MT_INJECT_DROP_PROD_WIN
	/* 自测注入：让"边上的生产者没有写窗"这一情形可复现。
	 * 没有它，⑥ 只能靠 grep 证明代码存在，不能证明它会拒启。 */
	if (pi >= 0 && strcmp(mt_let_jobs[pi].name, "pid_control") == 0)
		return 0;
#endif
	return pi >= 0 ? mt_let_jobs[pi].let_write_ns : 0;
}

/* 生产者的**声明发布下界**（0 = 只承诺 w ≥ release，即 trivial 可证）。
 * 年龄上界要靠它收紧：age = 名义 age + (let − w) + 抖动，w 越小 age 越大。 */
static uint64_t mt_prod_pub_min_ns(int pi)
{
	return pi >= 0 ? mt_let_jobs[pi].let_write_min_ns : 0;
}

/* 年龄上界里的"生产者项"（ns）—— **判据与 setup 打印的唯一来源**。
 *
 * 抽成函数不是为了复用，是为了防分叉：M6 第一版把这段写在 mt_cell_observe()
 * 里、setup 打印另写一遍，结果对照臂的 prod_term 在 setup 那行仍显示声明值，
 * "用实测 vs 用声明"这件事在启动日志上根本看不出来 —— 而静态可复核恰恰是
 * 这一版要证明的东西。同类的"两处写一样"此前也栽过（M5 的 63 位 sha）。
 *
 * src 回填实际用了哪条路径，打印出来才有可能复核：
 *   decl / meas / let / legacy / use_win
 */
static int64_t mt_age_prod_term_ns(int pi, const char **src)
{
	int64_t letp, pubmin, wmin, term;

	if (pi < 0) {
		if (src)
			*src = "none";
		return 0;
	}
	letp = (int64_t)mt_let_jobs[pi].let_ns;
	pubmin = (int64_t)mt_prod_pub_min_ns(pi);
	wmin = g_mt_let.state[pi].win_write_off_min_ns;

#ifdef MT_AGE_LIMIT_LEGACY
	term = letp;			/* A/B 对照臂：M1c 那一版的松上界 */
	if (src) *src = "legacy";
#elif defined(MT_AGE_LIMIT_USE_WIN)
	/* 反例臂（论文用，**不要**出现在任何正式数据里）：把上界里的 let 直接
	 * 换成声明的 let_write，也就是"把写窗接进年龄上界"最直觉的那种接法。
	 * 它放松 (let − let_write)：本用例 sensor 2500 µs、pid 4800 µs，
	 * 结果是把 2 ms 的边压到 2550 µs——比实测 age（≈5009 µs）还小，
	 * 于是几乎每次读都被判超期。用它来证明"方向错了"不是纸面推理。 */
	term = (int64_t)mt_let_jobs[pi].let_write_ns;
	if (src) *src = "use_win";
#elif defined(MT_AGE_LIMIT_MEASURED)
	term = letp - (wmin > 0 ? wmin : 0);	/* A/B：M5b 基线 */
	if (src) *src = wmin > 0 ? "meas" : "let";
#else
	if (pubmin > 0) {
		term = letp - pubmin;		/* M6：声明下界，静态 */
		if (src) *src = "decl";
	} else {
		term = letp - (wmin > 0 ? wmin : 0);	/* M5b：实测兜底 */
		if (src) *src = wmin > 0 ? "meas" : "let";
	}
#endif
	return term;
}

/* 名义最坏 age（µs）：消费者前 horizon 拍里 age 的最大值。
 * 与 Python 版同一算法；两边独立实现，一致才说明表没写错。
 *
 * **这是"声明提交时刻"的口径：commit = release + let。不能改成 let_write。**
 * 契约模型说"数据到 let 窗口结束才可见"，所以 max_age 是**上界**；若按写窗
 * （更早）算，声明值会变小，而实测 age 反而更大 —— 等于悄悄放宽判据。
 * 实现侧的"实际发布时刻 = release + w"由 mt_cell_observe() 的上界处理。 */
static uint64_t mt_dep_nominal_age_us(const struct plc_let_job *prod,
				      const struct plc_let_job *cons,
				      int *no_data)
{
	uint64_t worst = 0;
	int k;

	*no_data = 0;
	for (k = 0; k < 16; k++) {
		int64_t t_c = (int64_t)cons->phase_ns + (int64_t)k * (int64_t)cons->period_ns;
		int64_t num = t_c - (int64_t)prod->let_ns - (int64_t)prod->phase_ns;
		int64_t m, t_p, commit, age;

		if (num < 0) {
			if (k == 0)
				*no_data = 1;
			continue;
		}
		m = num / (int64_t)prod->period_ns;
		t_p = (int64_t)prod->phase_ns + m * (int64_t)prod->period_ns;
		commit = t_p + (int64_t)prod->let_ns;
		if (commit > t_c)	/* 本拍还读不到 → 用上一拍 */
			continue;
		age = t_c - commit;
		if ((uint64_t)age > worst)
			worst = (uint64_t)age;
	}
	return worst / 1000ULL;	/* ns → µs（本用例参数都是整数 µs） */
}

int mt_dep_check_config(void)
{
	unsigned i, j;
	unsigned declared = 0;
	unsigned rm_violations = 0;
	unsigned win_ok = 0;	/* ①⑥ 用：多少条边的生产者声明了写窗 */
	unsigned pub_ok = 0;	/* ⑥（M6）：其中多少条还声明了发布下界 */
	int bad = 0;

	/* ① job 名字与 io 表按索引对齐 */
	for (i = 0; i < MT_LET_JOB_COUNT; i++) {
		if (!mt_job_io[i].name || strcmp(mt_job_io[i].name, mt_let_jobs[i].name) != 0) {
			printf("mt-dep: io[%u]=\"%s\" 与 job[%u]=\"%s\" 不对齐\n",
			       i, mt_job_io[i].name ? mt_job_io[i].name : "(null)",
			       i, mt_let_jobs[i].name);
			bad = 1;
		}
	}

	/* ② 每条声明边：prod 真写、cons 真读、age 与配置一致 */
	for (i = 0; i < MT_DEP_EDGE_COUNT; i++) {
		const struct mt_dep_edge *e = &mt_dep_edges[i];
		int pi = mt_find_job(e->prod), ci = mt_find_job(e->cons);
		uint64_t nominal;
		int no_data = 0;

		if (pi < 0 || ci < 0) {
			printf("mt-dep: 边 %s: 未知作业 %s→%s\n", e->var, e->prod, e->cons);
			bad = 1;
			continue;
		}
		if (!mt_io_has(mt_job_io[pi].writes, e->var)) {
			printf("mt-dep: 边 %s: %s 并未写它\n", e->var, e->prod);
			bad = 1;
		}
		if (!mt_io_has(mt_job_io[ci].reads, e->var)) {
			printf("mt-dep: 边 %s: %s 并未读它\n", e->var, e->cons);
			bad = 1;
		}
		nominal = mt_dep_nominal_age_us(&mt_let_jobs[pi], &mt_let_jobs[ci], &no_data);
		if (nominal * 1000ULL != e->max_age_ns) {
			printf("mt-dep: 边 %s %s→%s: 声明 %llu µs，配置算出 %llu µs"
			       "（改 period/phase/let 后必须同步改声明）\n",
			       e->var, e->prod, e->cons,
			       (unsigned long long)(e->max_age_ns / 1000ULL),
			       (unsigned long long)nominal);
			bad = 1;
		}
	}

	/* ③ 反向覆盖：io 表里每一个跨任务 (var,prod→cons) 都必须有声明 */
	for (i = 0; i < MT_LET_JOB_COUNT; i++) {
		unsigned v;

		for (v = 0; v < MT_IO_MAX && mt_job_io[i].writes[v]; v++) {
			const char *var = mt_job_io[i].writes[v];

			for (j = 0; j < MT_LET_JOB_COUNT; j++) {
				unsigned w, hit = 0;

				if (j == i || !mt_io_has(mt_job_io[j].reads, var))
					continue;
				for (w = 0; w < MT_DEP_EDGE_COUNT; w++)
					if (strcmp(mt_dep_edges[w].var, var) == 0 &&
					    strcmp(mt_dep_edges[w].prod, mt_let_jobs[i].name) == 0 &&
					    strcmp(mt_dep_edges[w].cons, mt_let_jobs[j].name) == 0)
						hit = 1;
				if (!hit) {
					printf("mt-dep: 边 %s %s→%s 被读写表引用但未声明滞后\n",
					       var, mt_let_jobs[i].name, mt_let_jobs[j].name);
					bad = 1;
				}
			}
		}
	}
	declared = MT_DEP_EDGE_COUNT;

	/* ⑤ 读写窗（M4）：生成期已判过，运行时再兜一层 —— 手改生成的表、
	 * 或者旧头的 .o 被静默复用，都会在这里被挡住。
	 * 判据：读窗不晚于写窗（写为 0 表示该 job 不写，不参与比较）；
	 *       两者都不超过 let（没有 let 预算时窗口无意义）。 */
	for (i = 0; i < MT_LET_JOB_COUNT; i++) {
		const struct plc_let_job *j = &mt_let_jobs[i];

		if (!j->let_read_ns && !j->let_write_ns)
			continue;
		if (j->let_ns == 0) {
			printf("mt-win: %s 声明了读写窗但 let_ns=0"
			       "（没有 let 预算就没有窗口）\n", j->name);
			bad = 1;
			continue;
		}
		if (j->let_write_ns && j->let_read_ns > j->let_write_ns) {
			printf("mt-win: %s 读窗 %llu us 晚于写窗 %llu us"
			       "（同拍先读后写的契约不成立）\n", j->name,
			       (unsigned long long)(j->let_read_ns / 1000),
			       (unsigned long long)(j->let_write_ns / 1000));
			bad = 1;
		}
		if (j->let_read_ns > j->let_ns || j->let_write_ns > j->let_ns) {
			printf("mt-win: %s 的窗口超出 let=%llu us\n", j->name,
			       (unsigned long long)(j->let_ns / 1000));
			bad = 1;
		}
		/* 发布区间（M6）：w ∈ [min, max]。下端 > 上端 = 空区间；
		 * 有下端却没有上端 = 这个 job 声称"发布在某时刻之后"却不说何时之前，
		 * 上界那一侧就没有判据（write_late 永远不响）。 */
		if (j->let_write_min_ns) {
			if (!j->let_write_ns) {
				printf("mt-win: %s 声明了发布下界 %llu us 但没有上界"
				       "（write_late 无判据）\n", j->name,
				       (unsigned long long)(j->let_write_min_ns / 1000));
				bad = 1;
			} else if (j->let_write_min_ns > j->let_write_ns) {
				printf("mt-win: %s 的发布区间为空：min %llu us > max %llu us\n",
				       j->name,
				       (unsigned long long)(j->let_write_min_ns / 1000),
				       (unsigned long long)(j->let_write_ns / 1000));
				bad = 1;
			}
			if (j->let_write_min_ns > j->let_ns) {
				printf("mt-win: %s 的发布下界 %llu us 超出 let %llu us"
				       "（不可能落在本拍内）\n", j->name,
				       (unsigned long long)(j->let_write_min_ns / 1000),
				       (unsigned long long)(j->let_ns / 1000));
				bad = 1;
			}
		}
	}

	/* ⑥ 年龄上界要用到"发布时刻"，所以边上每个生产者必须有声明写窗（M5b）
	 *
	 * 运行时上界 = 名义 age + (let_p − w 的下界) + 双方抖动。
	 * 这个式子成立的前提是"发布落在 [0, let_write_p] 内"——也就是 M4 的写窗
	 * 契约（越界由 write_late 判）。生产者不声明写窗时，w 没有任何区间可依，
	 * 上界里那一段就退化成"减一个实测最小值"，说不清它在约束什么。
	 *
	 * **方向别弄反**：不能把上界里的 let 换成 let_write。let_write 是 w 的
	 * **上界**，而 age 随 w 变小而变大，代入等于放松 (let − let_write) µs ——
	 * 本用例 sensor 2500 µs、pid 4800 µs，足够把 2 ms 的边放宽到 4.5 ms。
	 *
	 * M6：写窗升级为**发布区间** [min, max]。下界 min 才是收紧项的来源。
	 * min 为 0 时不拒启（那是"只承诺 trivial 下界"，合法），但要打出来：
	 * 这条边的上界将退回 M5b 的实测路径，即"要跑起来才有、随观测时长漂"。
	 */
	for (i = 0; i < MT_DEP_EDGE_COUNT; i++) {
		const struct mt_dep_edge *e = &mt_dep_edges[i];
		int pi = mt_find_job(e->prod);

		if (pi < 0)		/* 未知作业已在 ② 报过 */
			continue;
		if (!mt_prod_write_win_ns(pi)) {
			printf("mt-dep: 边 %s: 生产者 %s 没有声明写窗（let_write_us=0），"
			       "发布时刻不可约束，年龄上界不成立\n", e->var, e->prod);
			bad = 1;
			continue;
		}
		win_ok++;
		if (!mt_prod_pub_min_ns(pi)) {
			printf("mt-age: 边 %s: 生产者 %s 的发布下界=0，"
			       "上界退回实测最早发布（静态不可复核）\n", e->var, e->prod);
			continue;
		}
		pub_ok++;
	}

	/* ④ 固定优先级必须 rate-monotonic（周期越短 prio 越大） */
	for (i = 0; i < MT_LET_JOB_COUNT; i++) {
		for (j = i + 1; j < MT_LET_JOB_COUNT; j++) {
			if (mt_let_jobs[i].period_ns < mt_let_jobs[j].period_ns &&
			    mt_let_jobs[i].prio <= mt_let_jobs[j].prio) {
				printf("mt-dep: RM 违反：%s(P=%llu µs,prio=%u) 应高于 "
				       "%s(P=%llu µs,prio=%u)\n",
				       mt_let_jobs[i].name,
				       (unsigned long long)(mt_let_jobs[i].period_ns / 1000),
				       mt_let_jobs[i].prio,
				       mt_let_jobs[j].name,
				       (unsigned long long)(mt_let_jobs[j].period_ns / 1000),
				       mt_let_jobs[j].prio);
				rm_violations++;
#ifdef MT_LEGACY_PRIO
				printf("    （MT_LEGACY_PRIO 对照臂：RM 违反是已知的，只告警不拒启）\n");
#else
				bad = 1;
#endif
			}
		}
	}

	/* ⑦ 测量姿势（M4c）：声明了窗口 ⇒ 判据必须在规定姿势下取
	 *
	 * 这一条不是"额外的严格"，是窗口判据自己的前提。分块与调度类都会把
	 * 读/写偏移整体推移（+45~55 µs / 尾部到 3 ms 量级），而判据看不出来 ——
	 * 它只报"晚了几微秒"，不报"这轮多了十次唤醒"。于是姿势错的时候，100%
	 * 的 read_late 会被读成"这个宿主不行"（M4 那批 89% 就是这么来的）。
	 *
	 * 处置分两档：
	 *   · 默认拒启（fail-closed）：忘了带参数 = 这一批板上数据不可用。宁可
	 *     现在报错，也不产出一份要跑几小时才能推翻的"结论"；
	 *   · 显式开 plc_win_allow_noncanonical=1 才放行，并把判据标为
	 *     UNAVAILABLE —— 那时这些数描述的是分块/CFS，不是契约。
	 *
	 * 只对内核宿主生效：用户态臂没有分块（它直接 clock_nanosleep），线程
	 * 优先级由调用方设定，本 TU 没有可查的依据；它的窗口另有实测支撑
	 * （§5.24：用户态读 27–29 / 写 11–28 µs vs 声明 100/200）。 */
	if (mt_jobs_host_is_kernel) {
		uint64_t chunk = plc_hr_sleep_chunk_ns_get();
		int wprio = plc_fused_worker_prio_get();
		unsigned with_win = 0;

		for (i = 0; i < MT_LET_JOB_COUNT; i++)
			if (mt_let_jobs[i].let_read_ns || mt_let_jobs[i].let_write_ns)
				with_win++;
		if (with_win && (chunk != 0 || wprio <= 0)) {
			if (plc_win_allow_noncanonical_get()) {
				g_mt_win_verdict = 0;
				printf("mt-win: 姿势非规范（chunk=%llu us, worker prio=%d），"
				       "按 plc_win_allow_noncanonical 放行："
				       "窗口判据标为 UNAVAILABLE，违约数只描述分块/CFS 影响\n",
				       (unsigned long long)(chunk / 1000), wprio);
			} else {
				printf("mt-win: 拒启 —— %u 个 job 声明了读写窗，但测量姿势"
				       "不是「整段睡 + FIFO」（chunk=%llu us, worker prio=%d）\n"
				       "    分块>0 时每块白付一次唤醒延迟（1 ms 睡 10 块 ≈ +45~55 us），"
				       "读偏移整体平移、read_late 必然全晚；\n"
				       "    worker prio=0（CFS）只坏尾部（读 max 23→2989 us）。"
				       "两者都不是宿主性质，是测量姿势。\n"
				       "    正式测量：insmod … fused_sleep_chunk_us=0 fused_prio=99\n"
				       "    研究分块：同上再加 plc_win_allow_noncanonical=1"
				       "（判据会被标为不可用）\n",
				       with_win, (unsigned long long)(chunk / 1000), wprio);
				bad = 1;
			}
		} else if (with_win) {
			printf("mt-win: 姿势规范（chunk=0, worker FIFO prio=%d），"
			       "窗口判据有效\n", wprio);
		}
	}

	if (!bad) {
		/* 生成表身份：把 plan 指纹打出来。这是判"新表进没进 .ko"的
		 * fail-loud 证据 —— 静默复用过陈旧 .o 时这行会是旧 sha。 */
		printf("mt-jobs: source=%s jobs=%u\n",
		       mt_jobs_source_id, (unsigned)MT_LET_JOB_COUNT);
		if (rm_violations)
			printf("mt-dep: %u 条数据边已声明，检查通过（RM 违反 %u 处，"
			       "对照臂只告警）\n", declared, rm_violations);
		else
			printf("mt-dep: %u 条数据边已声明，RM 顺序成立，检查通过\n",
			       declared);
		/* 年龄上界的两个前提各打一行：声明（生产者写窗/发布区间）与实测（最早发布）。
		 * 只打一个数字等于纸面契约 —— 声明在 setup 时已知，实测在运行后才有。
		 * M6 起上界的静态部分在**这里**就能算出来（还不用跑），这正是"声明"
		 * 相对 M5b 的"实测"的差别：可离线复核。逐边打是为了让人不必反推。 */
		printf("mt-age: %u/%u 条边的生产者已声明写窗，%u/%u 声明了发布下界\n",
		       win_ok, (unsigned)MT_DEP_EDGE_COUNT,
		       pub_ok, (unsigned)MT_DEP_EDGE_COUNT);
		for (i = 0; i < MT_DEP_EDGE_COUNT; i++) {
			const struct mt_dep_edge *e = &mt_dep_edges[i];
			int pi = mt_find_job(e->prod);
			const char *src = "none";
			int64_t letp, pmin, term;

			if (pi < 0)
				continue;
			letp = (int64_t)mt_let_jobs[pi].let_ns;
			pmin = (int64_t)mt_prod_pub_min_ns(pi);
			/* 与运行时判据同一个函数：setup 这一行就是"上界在启动时已知"的
			 * 证据。实测臂此刻还没有样本，只能给 +let 的松上界 —— 打印出来
			 * 两臂的差就是"声明 vs 实测"的全部差别。 */
			term = mt_age_prod_term_ns(pi, &src);
			printf("mt-age: %s %s->%s nominal=%lldus pub=[%lld,%llu]us "
			       "prod_term=%lldus(%s) limit_floor=%lldus\n",
			       e->var, e->prod, e->cons,
			       (long long)(e->max_age_ns / 1000),
			       (long long)(pmin / 1000),
			       (unsigned long long)(mt_let_jobs[pi].let_write_ns / 1000),
			       (long long)(term / 1000), src,
			       (long long)((e->max_age_ns + term +
					    (int64_t)MT_CELL_SLACK_FLOOR_US * 1000) / 1000));
		}
		printf("mt-age: 上界 = 名义 age + (let − 发布下界) + 双方实测抖动；"
		       "抖动项 ≤ 0 时取 %d us 地板\n", MT_CELL_SLACK_FLOOR_US);
	}
	return bad ? -1 : 0;
}

/* let_ns=0 不是「let 为零」，而是 plc_let_stat_exec 里的**不判超期**开关。
 * 生成期已要求这种配置显式写 let_check_off；这里再打一行，让 dmesg 里能
 * 直接看出「判据在不在」。M2 之前 supervisor 的 let 被整数除法算成 0，
 * 而没有任何输出提示 —— 判据静默消失，只能靠读表发现。 */
static void mt_jobs_report_let(void)
{
	unsigned i, off = 0;
	unsigned long long min_let = 0;
	const char *min_name = NULL;

	for (i = 0; i < MT_LET_JOB_COUNT; i++) {
		const struct plc_let_job *j = &mt_let_jobs[i];

		if (j->let_ns == 0) {
			printf("mt-let: %s 的 let_ns=0 → 不判该 job 超期"
			       "（plan 里显式 let_check_off 才会这样）\n", j->name);
			off++;
			continue;
		}
		if (!min_name || j->let_ns < min_let) {
			min_let = j->let_ns;
			min_name = j->name;
		}
	}
	if (!off)
		printf("mt-let: %u 个 job 都有 let 判据（最紧 %s=%llu.%03llu us）\n",
		       (unsigned)MT_LET_JOB_COUNT, min_name,
		       min_let / 1000ULL, min_let % 1000ULL);
}

int mt_let_setup(void)
{
	mt_state_init();
	if (mt_dep_check_config() != 0) {
		printf("mt: 数据边声明与作业表不符，拒绝启动\n");
		return -1;
	}
	mt_jobs_report_let();
	if (plc_let_init(&g_mt_let, mt_let_jobs, MT_LET_JOB_COUNT,
			  PLC_LET_MODE_STRICT) != 0) {
		printf("mt: plc_let_init failed\n");
		return -1;
	}
	g_mt_let_ready = 1;
	return 0;
}

int mt_let_run(void)
{
	return plc_let_run(&g_mt_let);
}

/* ===========================================================================
 * 版本化单元：读侧记账（M1c）
 *
 * 声明的 max_age 是**算**出来的（LET 提交语义：commit = release + let），
 * 实测 age 是**测**出来的（读者时刻 − 发布时刻）。两者差一个 (let − w)：
 * 模型假定"let 窗口结束才可见"，实现是"算完立即发布"，发布越早差得越多。
 * 所以判据取
 *
 *     实测 age <= max_age + (let_prod − w_min) + (jitter_cons + jitter_prod)
 *
 * w_min 是运行时实测的最早发布偏移（M5b）。抖动项是代数恒等
 * （dispatch_c − dispatch_p 展开），用运行时实测的最大抖动自适应，只留 50 µs
 * 下限覆盖启动瞬态。超过它只可能是真故障：生产者这一拍晚提交（超期/丢拍），
 * 或读者被推迟到别的拍。方向为什么不能反，见 mt_cell__版本化单元.h 的推导。
 * ========================================================================= */
struct mt_cell_obs {
	const struct mt_dep_edge *edge;
	uint64_t reads;
	uint64_t torn;		/* seq 双读不一致（读到半新半旧） */
	uint64_t over;		/* age 超过 max_age + (let_prod − w_min) + 双方抖动 */
	int64_t  max_age_ns;
	int64_t  max_excess_ns;
	int64_t  last_limit_ns;
};

static struct mt_cell_obs mt_cell_obs[MT_DEP_EDGE_COUNT];
static uint64_t mt_cell_undeclared;

static int mt_edge_lookup(const char *var, const char *cons)
{
	/* 单变量 MRU：连续读通常来自同一消费者，命中只需 2 次 strcmp。
	 * 不能按指针比：调用点的字面量与生成头里的字面量地址不同。 */
	static const char *cached_var;
	static const char *cached_cons;
	static int cached_idx = -1;
	int i;

	if (cached_idx >= 0 && strcmp(var, cached_var) == 0 &&
	    strcmp(cons, cached_cons) == 0)
		return cached_idx;
	for (i = 0; i < (int)MT_DEP_EDGE_COUNT; i++) {
		if (strcmp(mt_dep_edges[i].var, var) == 0 &&
		    strcmp(mt_dep_edges[i].cons, cons) == 0) {
			cached_var = var;
			cached_cons = cons;
			cached_idx = i;
			return i;
		}
	}
	cached_idx = -1;
	return -1;
}

void mt_cell_observe(const char *var, const char *cons,
		     int64_t ts_ns, uint32_t seq0, uint32_t seq1,
		     int64_t now_ns)
{
	const struct mt_dep_edge *e;
	struct mt_cell_obs *o;
	int64_t age, limit, slack, prod_term;
	int idx, pi;

	if (!var || !cons)
		return;
	idx = mt_edge_lookup(var, cons);
	if (idx < 0) {
		/* 读了没声明的变量：M1b 的静态门禁该拦住，运行时再兜一层 */
		mt_cell_undeclared++;
		return;
	}
	o = &mt_cell_obs[idx];
	e = &mt_dep_edges[idx];
	if (seq0 != seq1)
		o->torn++;
	if (seq0 == 0 || ts_ns <= 0)	/* 启动预热：该变量还没发布过 */
		return;

	age = now_ns - ts_ns;
	if (age < 0)
		age = 0;		/* 同拍内先发布后读，理论不会为负 */
	pi = mt_find_job(e->prod);

	/* 上界 = 声明的名义 age +（生产者 let − **w 的下界**）
	 *      + 双方实测最大抖动。
	 *
	 * 推导（w = 本拍发布偏移，j = release 抖动）：
	 *     age = t_c − ts = 名义 age + (let_p − w) + (j_c − j_p)
	 *     ⇒ age ≤ 名义 age + (let_p − w_min) + (jit_c + jit_p)
	 *
	 * **发布越早，实测 age 越大** —— 所以能收紧上界的是 w 的**下界**。
	 * 声明的 let_write_ns 是 w 的**上界**，拿它替换 let_p 会把上界放松
	 * (let − let_write)，方向正好错（本用例 sensor 2500 µs、pid 4800 µs）。
	 * 写窗的作用不是收紧，而是把 w 钉在区间里，让"取哪个下界"这件事有意义。
	 *
	 * w 的下界有两个来源，优先用声明（M6）：
	 *   声明 let_write_min_ns > 0  ⇒ 静态常量，setup 阶段就能算，可离线复核；
	 *   min = 0（只承诺 trivial 下界）⇒ 退回 M5b 的实测最早发布（running min），
	 *                             要跑起来才有、随观测时长只松不紧。
	 *
	 * **三条臂（单变量 A/B）**
	 *   MT_AGE_LIMIT_LEGACY     = M1c 原版，prod_term = let（最松）
	 *   MT_AGE_LIMIT_MEASURED   = M5b，用实测 w_min（不看声明）
	 *   默认                    = M6，用声明下界
	 * 只有 LIMIT_USE_WIN 那条是**反例**（把上界代进去），论文用它证明方向。
	 * 具体选哪条在 mt_age_prod_term_ns() 里，setup 打印走同一个函数。
	 */
	slack = plc_let_jitter_max_ns(&g_mt_let, e->prod) +
		plc_let_jitter_max_ns(&g_mt_let, e->cons);
	if (slack < (int64_t)MT_CELL_SLACK_FLOOR_US * 1000)
		slack = (int64_t)MT_CELL_SLACK_FLOOR_US * 1000;
	prod_term = mt_age_prod_term_ns(pi, NULL);
	limit = (int64_t)e->max_age_ns + prod_term + slack;
	o->last_limit_ns = limit;

	o->reads++;
	if (age > o->max_age_ns)
		o->max_age_ns = age;
	if (age > limit) {
		o->over++;
		if (age - limit > o->max_excess_ns)
			o->max_excess_ns = age - limit;
	}
}

void mt_cell_print_summary(void)
{
	uint64_t reads = 0, torn = 0, over = 0;
	unsigned i;

	for (i = 0; i < MT_DEP_EDGE_COUNT; i++) {
		reads += mt_cell_obs[i].reads;
		torn += mt_cell_obs[i].torn;
		over += mt_cell_obs[i].over;
	}
	printf("MtCell: reads=%llu torn=%llu over=%llu undeclared=%llu edges=%u\n",
	       (unsigned long long)reads, (unsigned long long)torn,
	       (unsigned long long)over, (unsigned long long)mt_cell_undeclared,
	       (unsigned)MT_DEP_EDGE_COUNT);
	for (i = 0; i < MT_DEP_EDGE_COUNT; i++) {
		const struct mt_cell_obs *o = &mt_cell_obs[i];
		const struct mt_dep_edge *e = &mt_dep_edges[i];
		int pi;
		const char *src = "none";

		if (!o->reads && !o->torn)
			continue;
		/* 上界的来源全部打出来，缺一项就没法复核：
		 *   nominal 是声明（commit = release + let）
		 *   pub     是生产者声明的发布区间，dec 项取它的下端
		 *   wmin    是实测最早发布，仅作对照（M6 起不参与判定） */
		pi = mt_find_job(e->prod);
		(void)mt_age_prod_term_ns(pi, &src);
		printf("MtCellEdge: %s %s->%s reads=%llu age_max_us=%lld "
		       "limit_us=%lld over=%llu excess_max_us=%lld "
		       "prod_let_us=%llu pub_us=%lld..%llu pub_src=%s wmin_us=%lld\n",
		       e->var, e->prod, e->cons,
		       (unsigned long long)o->reads,
		       (long long)(o->max_age_ns / 1000),
		       (long long)(o->last_limit_ns / 1000),
		       (unsigned long long)o->over,
		       (long long)(o->max_excess_ns / 1000),
		       pi >= 0 ? (unsigned long long)(mt_let_jobs[pi].let_ns / 1000) : 0ULL,
		       pi >= 0 ? (long long)(mt_prod_pub_min_ns(pi) / 1000) : -1LL,
		       pi >= 0 ? (unsigned long long)(mt_let_jobs[pi].let_write_ns / 1000) : 0ULL,
		       src,
		       pi >= 0 ? (long long)(g_mt_let.state[pi].win_write_off_min_ns / 1000) : -1LL);
	}
	fflush(stdout);
}

/* 读写窗汇总（M4）与发布区间（M6）。
 *
 * 三件事一起报，缺一样就说不清"契约到底成不成立"：
 *   声明值  read/write 期限 + 发布区间 [min,max]（相对 release）
 *   实测值  本 job 观测到的最大读完成/写发出偏移、**最早**写发出偏移
 *   违约数  读晚于期限 / 写晚于期限 / 写早于声明的下界 / 同一拍"写之后又读"
 * 全部为 0 才叫"声明与实现一致"；只报声明不报实测就是纸面契约。
 *
 * write_early 与 write_late 必须分开看：前者是**声明说错了**（发布比承诺的更早，
 * 年龄上界里"减 min"失去依据），后者是**实现没做到**（发布比承诺的更晚）。
 * 一个是改表，一个是改代码，处置完全不同。 */
/* 偏移分桶的一行输出（M4b）。桶边界与 plc_let_off_bucket() 同一组数：
 *   [0,50) [50,100) [100,200) [200,500) [500,1k) [1k,2k) [2k,4k) [4k,∞)
 * 只回答"典型多远、尾部多远"，不参与判定。 */
static void mt_win_hist_line(const char *job, const char *kind,
			     const uint64_t *h)
{
	printf("MtWinHist: job=%s kind=%s b=50/100/200/500/1k/2k/4k/inf "
	       "n=%llu/%llu/%llu/%llu/%llu/%llu/%llu/%llu\n", job, kind,
	       (unsigned long long)h[0], (unsigned long long)h[1],
	       (unsigned long long)h[2], (unsigned long long)h[3],
	       (unsigned long long)h[4], (unsigned long long)h[5],
	       (unsigned long long)h[6], (unsigned long long)h[7]);
}

void mt_win_print_summary(void)
{
	uint64_t order = 0, rl = 0, wl = 0, we = 0, win_declared = 0, pub_declared = 0;
	unsigned i;

	/* setup 没走完 ⇒ 这些数一条都不存在。宁可少打一段，也不要打一排 0
	 * 让人当"契约成立"引用。 */
	if (!g_mt_let_ready) {
		printf("MtWinHost: active=%s declared=%s window_verdict=N/A"
		       "（setup 未完成：本批没有窗口样本，违约数不适用）\n",
		       MT_JOBS_ACTIVE_HOST, MT_JOBS_HOSTS_DECLARED);
		fflush(stdout);
		return;
	}

	/* 先报"这套数属于哪个宿主"。M4 的错不是算错，是拿用户态的数去判内核臂：
	 * 汇总行必须自带宿主身份，否则 89% 和 0% 看起来同样可信。 */
	printf("MtWinHost: active=%s declared=%s window_verdict=%s"
	       "（窗口按宿主声明；换宿主必须换表，不是换判据）\n",
	       MT_JOBS_ACTIVE_HOST, MT_JOBS_HOSTS_DECLARED,
	       g_mt_win_verdict ? "valid" : "UNAVAILABLE");

	for (i = 0; i < MT_LET_JOB_COUNT; i++) {
		const struct plc_let_job *j = &mt_let_jobs[i];
		struct plc_let_stats st;

		plc_let_get_stats(&g_mt_let, i, &st);
		order += st.order_violations;
		rl += st.read_late;
		wl += st.write_late;
		we += st.write_early;
		if (j->let_read_ns || j->let_write_ns)
			win_declared++;
		if (j->let_write_min_ns)
			pub_declared++;
		if (!j->let_read_ns && !j->let_write_ns &&
		    !st.order_violations && !st.read_late && !st.write_late &&
		    !st.write_early)
			continue;
		printf("MtWin: job=%s read_lim_us=%llu pub_us=%llu..%llu "
		       "read_off_max_us=%lld write_off_max_us=%lld "
		       "write_off_min_us=%lld order_violation=%llu "
		       "read_late=%llu write_late=%llu write_early=%llu\n",
		       j->name,
		       (unsigned long long)(j->let_read_ns / 1000),
		       (unsigned long long)(j->let_write_min_ns / 1000),
		       (unsigned long long)(j->let_write_ns / 1000),
		       (long long)(g_mt_let.state[i].win_read_off_max_ns / 1000),
		       (long long)(g_mt_let.state[i].win_write_off_max_ns / 1000),
		       (long long)(g_mt_let.state[i].win_write_off_min_ns / 1000),
		       (unsigned long long)st.order_violations,
		       (unsigned long long)st.read_late,
		       (unsigned long long)st.write_late,
		       (unsigned long long)st.write_early);
		if (st.read_off_hist[0] | st.read_off_hist[1] | st.read_off_hist[2] |
		    st.read_off_hist[3] | st.read_off_hist[4] | st.read_off_hist[5] |
		    st.read_off_hist[6] | st.read_off_hist[7])
			mt_win_hist_line(j->name, "read", st.read_off_hist);
		if (st.write_off_hist[0] | st.write_off_hist[1] | st.write_off_hist[2] |
		    st.write_off_hist[3] | st.write_off_hist[4] | st.write_off_hist[5] |
		    st.write_off_hist[6] | st.write_off_hist[7])
			mt_win_hist_line(j->name, "write", st.write_off_hist);
	}
	printf("MtWinTotal: declared=%llu/%u pub_declared=%llu/%u "
	       "order_violation=%llu read_late=%llu write_late=%llu write_early=%llu\n",
	       (unsigned long long)win_declared, (unsigned)MT_LET_JOB_COUNT,
	       (unsigned long long)pub_declared, (unsigned)MT_LET_JOB_COUNT,
	       (unsigned long long)order, (unsigned long long)rl,
	       (unsigned long long)wl, (unsigned long long)we);
	/* 判据不可用时必须在数旁边说，而不是在别处说：这一行是最容易被复制
	 * 进表里的那一行，脱离上下文之后就只剩"全 0"或"全红"。 */
	if (!g_mt_win_verdict)
		printf("MtWinTotal: ↑ 判据 UNAVAILABLE（测量姿势非规范），"
		       "上面四个违约数只描述分块/CFS 影响，不可当契约结论\n");
	fflush(stdout);
}
