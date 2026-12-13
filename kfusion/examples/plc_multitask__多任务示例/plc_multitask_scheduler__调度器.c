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
 * ========================================================================= */
#include "mt_jobs_generated__任务时序表.h"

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

/* 名义最坏 age（µs）：消费者前 horizon 拍里 age 的最大值。
 * 与 Python 版同一算法；两边独立实现，一致才说明表没写错。 */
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
 * 实测 age 是**测**出来的（读者时刻 − 发布时刻）。两者差一个生产者 let：
 * 实现是"算完立即发布"，而模型假定"let 窗口结束才可见"。所以判据取
 *
 *     实测 age <= max_age + let_prod + (jitter_cons + jitter_prod)
 *
 * 抖动项是代数恒等（dispatch_c − dispatch_p 展开），用运行时实测的最大抖动
 * 自适应，只留 50 µs 下限覆盖启动瞬态。超过它只可能是真故障：生产者这一拍
 * 晚提交（超期/丢拍），或读者被推迟到别的拍。
 * ========================================================================= */
struct mt_cell_obs {
	const struct mt_dep_edge *edge;
	uint64_t reads;
	uint64_t torn;		/* seq 双读不一致（读到半新半旧） */
	uint64_t over;		/* age 超过 max_age + let_prod + 双方抖动 */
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
	int64_t age, limit, slack;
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

	/* 上界 = 声明的名义 age（LET 提交语义）+ 生产者 let（实现是算完即发布）
	 *      + 双方实测最大抖动（代数恒等，见文件头）。 */
	slack = plc_let_jitter_max_ns(&g_mt_let, e->prod) +
		plc_let_jitter_max_ns(&g_mt_let, e->cons);
	if (slack < (int64_t)MT_CELL_SLACK_FLOOR_US * 1000)
		slack = (int64_t)MT_CELL_SLACK_FLOOR_US * 1000;
	limit = (int64_t)e->max_age_ns +
		(pi >= 0 ? (int64_t)mt_let_jobs[pi].let_ns : 0) + slack;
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

		if (!o->reads && !o->torn)
			continue;
		printf("MtCellEdge: %s %s->%s reads=%llu age_max_us=%lld "
		       "limit_us=%lld over=%llu excess_max_us=%lld\n",
		       e->var, e->prod, e->cons,
		       (unsigned long long)o->reads,
		       (long long)(o->max_age_ns / 1000),
		       (long long)(o->last_limit_ns / 1000),
		       (unsigned long long)o->over,
		       (long long)(o->max_excess_ns / 1000));
	}
	fflush(stdout);
}

/* 读写窗汇总（M4）。
 *
 * 三件事一起报，缺一样就说不清"契约到底成不成立"：
 *   声明值  read/write 期限（相对 release）
 *   实测值  本 job 观测到的最大读完成/写发出偏移（同一把尺子，相对 release）
 *   违约数  读晚于期限 / 写晚于期限 / 同一拍"写之后又读"
 * 全部为 0 才叫"声明与实现一致"；只报声明不报实测就是纸面契约。 */
void mt_win_print_summary(void)
{
	uint64_t order = 0, rl = 0, wl = 0, win_declared = 0;
	unsigned i;

	for (i = 0; i < MT_LET_JOB_COUNT; i++) {
		const struct plc_let_job *j = &mt_let_jobs[i];
		struct plc_let_stats st;

		plc_let_get_stats(&g_mt_let, i, &st);
		order += st.order_violations;
		rl += st.read_late;
		wl += st.write_late;
		if (j->let_read_ns || j->let_write_ns)
			win_declared++;
		if (!j->let_read_ns && !j->let_write_ns &&
		    !st.order_violations && !st.read_late && !st.write_late)
			continue;
		printf("MtWin: job=%s read_lim_us=%llu write_lim_us=%llu "
		       "read_off_max_us=%lld write_off_max_us=%lld "
		       "order_violation=%llu read_late=%llu write_late=%llu\n",
		       j->name,
		       (unsigned long long)(j->let_read_ns / 1000),
		       (unsigned long long)(j->let_write_ns / 1000),
		       (long long)(g_mt_let.state[i].win_read_off_max_ns / 1000),
		       (long long)(g_mt_let.state[i].win_write_off_max_ns / 1000),
		       (unsigned long long)st.order_violations,
		       (unsigned long long)st.read_late,
		       (unsigned long long)st.write_late);
	}
	printf("MtWinTotal: declared=%llu/%u order_violation=%llu "
	       "read_late=%llu write_late=%llu\n",
	       (unsigned long long)win_declared, (unsigned)MT_LET_JOB_COUNT,
	       (unsigned long long)order, (unsigned long long)rl,
	       (unsigned long long)wl);
	fflush(stdout);
}
