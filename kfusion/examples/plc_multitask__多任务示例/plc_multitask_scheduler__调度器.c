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

static const struct plc_let_job mt_let_jobs[MT_LET_JOB_COUNT] = {
	{
		.name = "supervisor",
		.fn = mt_supervisor_job,
		.ctx = NULL,
		.period_ns = MT_MS_TO_NS(MT_LOOP_MS),
		.phase_ns = 0,
		.let_ns = MT_MS_TO_NS(MT_LOOP_MS * 8 / 10),
		.prio = MT_PRIO_SUPERVISOR,
		.flags = 0,
	},
	{
		.name = "sensor_fusion",
		.fn = let_wrap_sensor,
		.ctx = NULL,
		.period_ns = MT_MS_TO_NS(10),
		.phase_ns = 0,
		.let_ns = MT_MS_TO_NS(3),
		.prio = MT_PRIO_SENSOR,
		.flags = PLC_LET_SKIP_MISSED,
	},
	{
		.name = "pid_control",
		.fn = let_wrap_pid,
		.ctx = NULL,
		.period_ns = MT_MS_TO_NS(20),
		.phase_ns = MT_MS_TO_NS(5),
		.let_ns = MT_MS_TO_NS(5),
		.prio = MT_PRIO_PID,
		.flags = PLC_LET_SKIP_MISSED,
	},
	{
		.name = "watchdog",
		.fn = let_wrap_watchdog,
		.ctx = NULL,
		.period_ns = MT_MS_TO_NS(5),
		.phase_ns = 0,
		.let_ns = MT_MS_TO_NS(2),
		.prio = MT_PRIO_WATCHDOG,
		.flags = 0,
	},
	{
		.name = "alarm_log",
		.fn = let_wrap_alarm,
		.ctx = NULL,
		.period_ns = MT_MS_TO_NS(100),
		.phase_ns = 0,
		.let_ns = MT_MS_TO_NS(15),
		.prio = MT_PRIO_ALARM,
		.flags = PLC_LET_SKIP_MISSED,
	},
	{
		.name = "stats_heap",
		.fn = let_wrap_stats,
		.ctx = NULL,
		.period_ns = MT_MS_TO_NS(500),
		.phase_ns = 0,
		.let_ns = MT_MS_TO_NS(30),
		.prio = MT_PRIO_STATS,
		.flags = PLC_LET_SKIP_MISSED,
	},
};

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

/* 两处"看着像边、其实不是"，写在这里免得后来人当漏登处理：
 *   · sensor_fusion 的 g_sensors 是 tasks.c 里的 static，只有它自己读写 ——
 *     列进来只为标明数据来源，不产生跨任务边。
 *   · stats_heap 读的 g_mt_task_runs 由 let_wrap_* 在 dispatch 内累加，
 *     是运行时计数而不是某个 job 的产出 —— 没有生产者 job，也就没有边。
 *     它的"滞后"没有意义（单调递增，晚读只少几次计数）。 */
static const struct mt_job_io mt_job_io[MT_LET_JOB_COUNT] = {
	[0] = { .name = "supervisor",   .reads = { NULL }, .writes = { NULL } },
	[1] = { .name = "sensor_fusion",.reads = { "g_sensors", NULL }, .writes = { "g_fused_temp", NULL } },
	[2] = { .name = "pid_control",  .reads = { "g_fused_temp", NULL }, .writes = { "g_pid_output", "g_alarm_active", NULL } },
	[3] = { .name = "watchdog",     .reads = { "g_alarm_active", NULL }, .writes = { "g_alarm_edges", NULL } },
	[4] = { .name = "alarm_log",    .reads = { "g_fused_temp", "g_pid_output", "g_alarm_active", NULL }, .writes = { NULL } },
	[5] = { .name = "stats_heap",   .reads = { "g_mt_task_runs", NULL }, .writes = { NULL } },
};

/* max_age_ns 由 period/phase/let_ns 精确推出，改任何一个参数都必须同步改这里，
 * 否则 mt_dep_check_config() 直接拒启动（这就是"声明"的意义）。 */
static const struct mt_dep_edge mt_dep_edges[] = {
	{ .var = "g_fused_temp",   .prod = "sensor_fusion", .cons = "pid_control", .max_age_ns = 2000000ULL },
	{ .var = "g_fused_temp",   .prod = "sensor_fusion", .cons = "alarm_log",   .max_age_ns = 7000000ULL },
	{ .var = "g_pid_output",   .prod = "pid_control",   .cons = "alarm_log",   .max_age_ns = 10000000ULL },
	/* 这条是 6 job 里最坏的：pid 20 ms 产一次，watchdog 5 ms 读四次 →
	 * 最坏读到 15 ms 前的值（3 个自身周期）。收窄的唯一办法是把 pid 周期
	 * 缩到 10 ms 或让 watchdog 自算告警，属设计变更（见 docs §5.12 缺口）。 */
	{ .var = "g_alarm_active", .prod = "pid_control",   .cons = "watchdog",    .max_age_ns = 15000000ULL },
	{ .var = "g_alarm_active", .prod = "pid_control",   .cons = "alarm_log",   .max_age_ns = 10000000ULL },
};

#define MT_DEP_EDGE_COUNT (sizeof(mt_dep_edges) / sizeof(mt_dep_edges[0]))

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
		if (rm_violations)
			printf("mt-dep: %u 条数据边已声明，检查通过（RM 违反 %u 处，"
			       "对照臂只告警）\n", declared, rm_violations);
		else
			printf("mt-dep: %u 条数据边已声明，RM 顺序成立，检查通过\n",
			       declared);
	}
	return bad ? -1 : 0;
}

int mt_let_setup(void)
{
	mt_state_init();
	if (mt_dep_check_config() != 0) {
		printf("mt: 数据边声明与作业表不符，拒绝启动\n");
		return -1;
	}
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
