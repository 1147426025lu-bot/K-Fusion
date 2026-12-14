/*
 * plc_let__LET.c — STRICT LET 调度器（单线程，逻辑 release + 相对 delta sleep）
 */
#include "plc_let__LET.h"

#include <errno.h>
#include <string.h>
#include <time.h>

extern volatile int shutdown;

#ifndef PLC_LET_MAX_JOBS
#define PLC_LET_MAX_JOBS 16
#endif

#define PLC_LET_NS_PER_SEC 1000000000LL

/* 逐拍轨迹环：只在 dispatch 里多写 5 个字段，不额外取时钟 */
static struct plc_let_trace_ent plc_let_trace_ring[PLC_LET_TRACE_SLOTS];
static uint32_t plc_let_trace_seq;

/* dispatch 上下文：给版本化单元打戳/定归属。只在 dispatch 内改写，
 * 单线程语义下无并发；写 NULL 表示"当前不在某个 job 体内"。 */
static int64_t plc_let_s_dispatch_ns;
static const char *plc_let_s_current_job;

/* 本拍相位记账（M4）。
 *
 * 判据只用两类东西：**顺序**（纯计数器，无时钟）和**偏移**（复用调用点
 * 本来就要取的时钟，不额外读钟）。版本化单元在 PUBLISH 时已经取了写时刻、
 * 在 READ 时已经取了读时刻，把它顺手传进来即可 —— 所以这套检查对被测路径
 * 的增量是"几个整数比较"，不是又一次 clock_gettime。
 *
 * 偏移的基准是 **release**，不是 dispatch：let 判据本来就是"从 release 起
 * 多久"，两者同源才能互相比较（dispatch 抖动会原样计入窗口，这正是我们
 * 想让它计入的地方）。
 */
static uint32_t plc_let_s_phase_seq;
static uint32_t plc_let_s_phase_reads;
static uint32_t plc_let_s_phase_writes;
static uint32_t plc_let_s_phase_first_write;
static uint32_t plc_let_s_phase_last_read;
static int64_t  plc_let_s_release_ns;
static struct plc_let_job_state *plc_let_s_cur_state;

/* 探针分支里用到（定义在下面） */
static int64_t plc_let_now_ns(void);

int64_t plc_let_dispatch_ns(void)
{
	return plc_let_s_dispatch_ns;
}

const char *plc_let_current_job(void)
{
	return plc_let_s_current_job;
}

/* 偏移 → 粗分桶（M4b）。桶边界是 µs 级常量，只为回答"典型多远、尾部多远"，
 * 不参与任何判定 —— 判定仍然是 read_late / write_late 的计数。 */
static unsigned plc_let_off_bucket(int64_t off_ns)
{
	static const int64_t edges_us[7] = {50, 100, 200, 500, 1000, 2000, 4000};
	int64_t us = off_ns / 1000;
	unsigned i;

	if (us < 0)
		us = 0;
	for (i = 0; i < 7; i++)
		if (us < edges_us[i])
			return i;
	return 7;
}

void plc_let_phase_mark_at(unsigned kind, int64_t now_ns)
{
	struct plc_let_job_state *js = plc_let_s_cur_state;
	int64_t off = now_ns - plc_let_s_release_ns;

	plc_let_s_phase_seq++;
	if (kind == PLC_LET_PHASE_WRITE) {
		plc_let_s_phase_writes++;
		if (!plc_let_s_phase_first_write)
			plc_let_s_phase_first_write = plc_let_s_phase_seq;
		if (js) {
			js->stats.write_off_hist[plc_let_off_bucket(off)]++;
			if (off > js->win_write_off_max_ns)
				js->win_write_off_max_ns = off;
			/* 最早一次写发出（M5b）：M6 起只作对照，不再参与判定。
			 * 0 是"还没有样本"的哨兵，偏移恒 ≥0 所以不会与首个真实样本混淆；
			 * 若某次写恰好落在 release 那一纳秒，这里会继续当作无样本 ——
			 * 后果只是对照值偏保守，不影响判据。 */
			if (!js->win_write_off_min_ns || off < js->win_write_off_min_ns)
				js->win_write_off_min_ns = off;
			/* 声明的写期限：数据必须在这之前发出去（早发合法，晚发违约） */
			if (js->desc->let_write_ns && off > (int64_t)js->desc->let_write_ns)
				js->stats.write_late++;
			/* 声明的发布下界（M6）：实测比声明的还早就说明**声明撒谎**。
			 * 发布早本身不是故障，故障是"上界里减 min 这一项失去依据"——
			 * 那条上界会比真实需要更紧，进而把正常情况判成超期。
			 * 所以这一项与 write_late 分开计：一个是"实现没做到"，
			 * 一个是"声明说错了"，处置完全不同。 */
			if (js->desc->let_write_min_ns &&
			    off < (int64_t)js->desc->let_write_min_ns)
				js->stats.write_early++;
		}
	} else {
		plc_let_s_phase_reads++;
		plc_let_s_phase_last_read = plc_let_s_phase_seq;
		if (js) {
			js->stats.read_off_hist[plc_let_off_bucket(off)]++;
			if (off > js->win_read_off_max_ns)
				js->win_read_off_max_ns = off;
			if (js->desc->let_read_ns && off > (int64_t)js->desc->let_read_ns)
				js->stats.read_late++;
		}
	}
}

void plc_let_phase_mark(unsigned kind)
{
	plc_let_phase_mark_at(kind, plc_let_now_ns());
}

uint32_t plc_let_phase_reads(void)
{
	return plc_let_s_phase_reads;
}

uint32_t plc_let_phase_writes(void)
{
	return plc_let_s_phase_writes;
}

static void plc_let_phase_reset(void)
{
	plc_let_s_phase_seq = 0;
	plc_let_s_phase_reads = 0;
	plc_let_s_phase_writes = 0;
	plc_let_s_phase_first_write = 0;
	plc_let_s_phase_last_read = 0;
}

/* job 体返回后判"本拍是否先读后写"。
 * 违反 = 存在一次读发生在首个写之后 —— 那次读可能看到本 job 本拍刚写出的值，
 * 快照就不再是拍首一致快照。这是"读窗早于写窗"的实现版本判据。 */
static void plc_let_phase_check(struct plc_let_job_state *js)
{
	if (plc_let_s_phase_first_write &&
	    plc_let_s_phase_last_read > plc_let_s_phase_first_write)
		js->stats.order_violations++;
}

int64_t plc_let_jitter_max_ns(const struct plc_let_runtime *rt,
			      const char *job_name)
{
	unsigned i;

	if (!rt || !job_name)
		return 0;
	for (i = 0; i < rt->job_count; i++) {
		if (rt->jobs[i].name && strcmp(rt->jobs[i].name, job_name) == 0)
			return rt->state[i].stats.release_jitter_max_ns;
	}
	return 0;
}

static void plc_let_trace_record(unsigned job_id, int64_t release_ns,
				 int64_t dispatch_ns, int64_t finish_ns)
{
	struct plc_let_trace_ent *e;

	/* SLOTS 必须是 2 的幂；位与取模，避免除法进入 1 ms 快路径 */
	e = &plc_let_trace_ring[plc_let_trace_seq & (PLC_LET_TRACE_SLOTS - 1u)];
	e->job = job_id;
	e->release_ns = release_ns;
	e->dispatch_ns = dispatch_ns;
	e->finish_ns = finish_ns;
	/* seq 最后写：读者按 seq 判"哪几条已写全" */
	e->seq = plc_let_trace_seq;
	plc_let_trace_seq++;
}

unsigned plc_let_trace_count(void)
{
	return plc_let_trace_seq < (uint32_t)PLC_LET_TRACE_SLOTS
		       ? (unsigned)plc_let_trace_seq
		       : (unsigned)PLC_LET_TRACE_SLOTS;
}

int plc_let_trace_get(unsigned idx, struct plc_let_trace_ent *out)
{
	unsigned count = plc_let_trace_count();
	uint32_t oldest;
	struct plc_let_trace_ent *e;

	if (!out || idx >= count)
		return -1;
	oldest = plc_let_trace_seq - count;
	e = &plc_let_trace_ring[(oldest + idx) & (PLC_LET_TRACE_SLOTS - 1u)];
	*out = *e;
	return 0;
}

void plc_let_trace_reset(void)
{
	plc_let_trace_seq = 0;
}

void plc_let_trace_dump(FILE *out)
{
	unsigned i, count;

	if (!out)
		return;
	count = plc_let_trace_count();
	fprintf(out, "# seq job release_ns dispatch_ns finish_ns\n");
	for (i = 0; i < count; i++) {
		struct plc_let_trace_ent e;

		if (plc_let_trace_get(i, &e) != 0)
			continue;
		fprintf(out, "%u %u %lld %lld %lld\n", e.seq, e.job,
			(long long)e.release_ns, (long long)e.dispatch_ns,
			(long long)e.finish_ns);
	}
	fflush(out);
}

static int64_t plc_let_now_ns(void)
{
	struct timespec ts;

	if (clock_gettime(CLOCK_MONOTONIC, &ts) != 0)
		return 0;
	return (int64_t)ts.tv_sec * PLC_LET_NS_PER_SEC + ts.tv_nsec;
}

static int plc_let_sleep_until_ns(int64_t target_ns)
{
	struct timespec ts;
	int64_t now = plc_let_now_ns();
	int64_t delta = target_ns - now;

	if (delta <= 0)
		return 0;

	ts.tv_sec = (time_t)(delta / PLC_LET_NS_PER_SEC);
	ts.tv_nsec = (long)(delta % PLC_LET_NS_PER_SEC);
	for (;;) {
		if (clock_nanosleep(CLOCK_MONOTONIC, 0, &ts, NULL) == 0)
			return 0;
		if (errno != EINTR)
			return -1;
		if (shutdown)
			return -1;
		now = plc_let_now_ns();
		delta = target_ns - now;
		if (delta <= 0)
			return 0;
		ts.tv_sec = (time_t)(delta / PLC_LET_NS_PER_SEC);
		ts.tv_nsec = (long)(delta % PLC_LET_NS_PER_SEC);
	}
}

static void plc_let_stat_release_jitter(struct plc_let_stats *st, int64_t jitter_ns)
{
	int64_t abs_j = jitter_ns < 0 ? -jitter_ns : jitter_ns;

	if (abs_j > st->release_jitter_max_ns)
		st->release_jitter_max_ns = abs_j;
}

static void plc_let_stat_exec(struct plc_let_stats *st, uint64_t exec_ns,
			      uint64_t let_ns, int64_t release_ns,
			      int64_t finish_ns, uint64_t period_ns)
{
	st->releases++;
	if (exec_ns > st->exec_max_ns)
		st->exec_max_ns = exec_ns;
	if (let_ns && exec_ns > let_ns)
		st->let_overruns++;
	if (period_ns && finish_ns > release_ns + (int64_t)period_ns)
		st->deadline_misses++;
}

static void plc_let_catch_up(struct plc_let_job_state *js, int64_t now)
{
	const struct plc_let_job *job = js->desc;
	int64_t period = (int64_t)job->period_ns;
	int64_t late, missed;

	if (period <= 0 || now < js->next_release_ns + period)
		return;

	late = now - js->next_release_ns;
	missed = late / period;
	if (missed <= 0)
		return;

	if (job->flags & PLC_LET_SKIP_MISSED) {
		js->stats.skipped += (uint64_t)missed;
		js->next_release_ns += missed * period;
	} else {
		js->stats.skipped++;
		js->next_release_ns += period;
	}
}

static int plc_let_pick_ready(struct plc_let_runtime *rt, int64_t now)
{
	unsigned i;
	int best = -1;
	unsigned best_prio = 0;

	for (i = 0; i < rt->job_count; i++) {
		struct plc_let_job_state *js = &rt->state[i];

		plc_let_catch_up(js, now);
		if (now >= js->next_release_ns) {
			if (best < 0 || js->desc->prio > best_prio) {
				best = (int)i;
				best_prio = js->desc->prio;
			}
		}
	}
	return best;
}

static int64_t plc_let_next_release(struct plc_let_runtime *rt, int64_t now)
{
	unsigned i;
	int64_t next = 0;
	int have = 0;

	for (i = 0; i < rt->job_count; i++) {
		struct plc_let_job_state *js = &rt->state[i];
		int64_t candidate;

		plc_let_catch_up(js, now);
		candidate = js->next_release_ns;
		if (!have || candidate < next) {
			next = candidate;
			have = 1;
		}
	}
	return have ? next : now;
}

static void plc_let_dispatch(struct plc_let_runtime *rt, int job_id, int64_t now)
{
	struct plc_let_job_state *js = &rt->state[job_id];
	const struct plc_let_job *job = js->desc;
	int64_t release_ns = js->next_release_ns;
	int64_t t0, t1;
	uint64_t exec_ns;

	/* 先发布上下文再跑 job 体：job 体内的版本化单元读 plc_let_dispatch_ns()
	 * 作为"本拍可见时刻"。放在 fn 之前，所以读到的一定是本拍，不会跨拍。 */
	plc_let_s_dispatch_ns = now;
	plc_let_s_release_ns = release_ns;
	plc_let_s_current_job = job->name;
	plc_let_s_cur_state = js;
	plc_let_phase_reset();

	plc_let_stat_release_jitter(&js->stats, now - release_ns);

	if (job->fn)
		job->fn(job->ctx);

	t1 = plc_let_now_ns();
	plc_let_phase_check(js);
	plc_let_s_cur_state = NULL;
	t0 = now;
	exec_ns = (uint64_t)(t1 - t0);
	plc_let_stat_exec(&js->stats, exec_ns, job->let_ns, release_ns, t1,
			  job->period_ns);
	plc_let_trace_record((unsigned)job_id, release_ns, now, t1);

	plc_let_s_current_job = NULL;

	if (job->period_ns)
		js->next_release_ns = release_ns + (int64_t)job->period_ns;
}

int plc_let_init(struct plc_let_runtime *rt,
		 const struct plc_let_job *jobs, unsigned job_count,
		 unsigned mode)
{
	unsigned i;
	int64_t now;

	if (!rt || !jobs || !job_count || job_count > PLC_LET_MAX_JOBS)
		return -1;

	memset(rt, 0, sizeof(*rt));
	rt->jobs = jobs;
	rt->job_count = job_count;
	rt->mode = mode ? mode : PLC_LET_MODE_STRICT;
	plc_let_trace_reset();

	now = plc_let_now_ns();
	for (i = 0; i < job_count; i++) {
		int64_t period = (int64_t)jobs[i].period_ns;
		int64_t phase = (int64_t)jobs[i].phase_ns;
		int64_t rel = phase;

		rt->state[i].desc = &jobs[i];
		if (period > 0 && now > rel) {
			int64_t elapsed = now - phase;

			rel = phase + (elapsed / period + 1) * period;
		}
		rt->state[i].next_release_ns = rel;
	}

	return 0;
}

int plc_let_tick(struct plc_let_runtime *rt)
{
	int64_t now;
	int job_id;

	if (!rt || rt->stopped)
		return -1;

	now = plc_let_now_ns();
	job_id = plc_let_pick_ready(rt, now);
	if (job_id < 0) {
		int64_t next = plc_let_next_release(rt, now);

		if (next > now && !shutdown) {
			if (plc_let_sleep_until_ns(next) != 0)
				return shutdown ? 0 : -1;
		}
		return 0;
	}

	plc_let_dispatch(rt, job_id, now);
	return 1;
}

int plc_let_run(struct plc_let_runtime *rt)
{
	if (!rt)
		return -1;

	while (!shutdown && !rt->stopped) {
		if (plc_let_tick(rt) < 0 && !shutdown)
			return -1;
	}
	return 0;
}

void plc_let_stop(struct plc_let_runtime *rt)
{
	if (rt)
		rt->stopped = 1;
}

void plc_let_get_stats(const struct plc_let_runtime *rt, unsigned job_id,
		       struct plc_let_stats *out)
{
	if (!out)
		return;
	/* 无效请求也**写零**：调用方普遍是 `struct plc_let_stats st;` 再逐字段
	 * 累加/打印。此前这里直接 return，拒启路径（job_count 还是 0）就把栈上
	 * 的旧值打成了 order_violation=18446742425311209664 —— 一个看起来像
	 * 计数器的天文数，比不打印更坏。 */
	memset(out, 0, sizeof(*out));
	if (!rt || job_id >= rt->job_count)
		return;
	*out = rt->state[job_id].stats;
}

void plc_let_aggregate_stats(const struct plc_let_runtime *rt,
			     struct plc_let_stats *out)
{
	unsigned i;
	struct plc_let_stats sum;

	if (!rt || !out)
		return;

	memset(&sum, 0, sizeof(sum));
	for (i = 0; i < rt->job_count; i++) {
		const struct plc_let_stats *st = &rt->state[i].stats;

		sum.releases += st->releases;
		sum.let_overruns += st->let_overruns;
		sum.deadline_misses += st->deadline_misses;
		sum.skipped += st->skipped;
		sum.exec_max_ns += st->exec_max_ns;
		sum.order_violations += st->order_violations;
		sum.read_late += st->read_late;
		sum.write_late += st->write_late;
		if (st->release_jitter_max_ns > sum.release_jitter_max_ns)
			sum.release_jitter_max_ns = st->release_jitter_max_ns;
	}
	*out = sum;
}

int plc_let_find_job(const struct plc_let_runtime *rt, const char *name)
{
	unsigned i;

	if (!rt || !name)
		return -1;
	for (i = 0; i < rt->job_count; i++) {
		if (rt->state[i].desc->name &&
		    strcmp(rt->state[i].desc->name, name) == 0)
			return (int)i;
	}
	return -1;
}

void plc_let_print_summary(FILE *out, const struct plc_let_runtime *rt,
			   const char *baseline, int exit_code)
{
	struct plc_let_stats agg;

	if (!out || !rt)
		return;

	plc_let_aggregate_stats(rt, &agg);
	fprintf(out,
		"LetSummary: baseline=%s jobs=%u releases=%llu let_overrun=%llu "
		"deadline_miss=%llu skipped=%llu release_jitter_max_ns=%lld "
		"win_order_violation=%llu win_read_late=%llu win_write_late=%llu "
		"win_write_early=%llu exit=%d\n",
		baseline ? baseline : "app",
		rt->job_count,
		(unsigned long long)agg.releases,
		(unsigned long long)agg.let_overruns,
		(unsigned long long)agg.deadline_misses,
		(unsigned long long)agg.skipped,
		(long long)agg.release_jitter_max_ns,
		(unsigned long long)agg.order_violations,
		(unsigned long long)agg.read_late,
		(unsigned long long)agg.write_late,
		(unsigned long long)agg.write_early,
		exit_code);
	fflush(out);
}
