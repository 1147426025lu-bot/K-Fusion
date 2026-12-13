/*
 * plc_let__LET.h — 项目级 Logical Execution Time (LET) 运行时
 *
 * STRICT 模式：单线程按逻辑 release 时刻调度；单任务 = 1 个 job，多任务 = N 个 job。
 * 依赖 POSIX clock_gettime / clock_nanosleep（相对 delta，flags=0）；fused 下由 Pass 映射到 plc_*。
 */
#ifndef PLC_LET_H
#define PLC_LET_H

#include <stdint.h>
#include <stdio.h>

#ifdef __cplusplus
extern "C" {
#endif

#define PLC_LET_MAX_JOBS 16
#define PLC_LET_MODE_STRICT        1
#define PLC_LET_SKIP_MISSED        2

struct plc_let_job {
	const char *name;
	void (*fn)(void *ctx);
	void *ctx;
	uint64_t period_ns;
	uint64_t phase_ns;
	uint64_t let_ns;
	unsigned prio;
	unsigned flags;
};

struct plc_let_stats {
	uint64_t releases;
	uint64_t let_overruns;
	uint64_t deadline_misses;
	uint64_t skipped;
	int64_t  release_jitter_max_ns;
	uint64_t exec_max_ns;
};

struct plc_let_job_state {
	const struct plc_let_job *desc;
	int64_t next_release_ns;
	struct plc_let_stats stats;
};

struct plc_let_runtime {
	const struct plc_let_job *jobs;
	unsigned job_count;
	unsigned mode;
	int stopped;
	struct plc_let_job_state state[PLC_LET_MAX_JOBS];
};

/* ---------------------------------------------------------------------------
 * 逐拍轨迹环（多任务抖动取证）
 *
 * 只在 dispatch 内记 3 个时间戳，不引入新的时钟读取：
 *   release_ns   逻辑 release 时刻（绝对周期网格上的点）
 *   dispatch_ns  tick 里第一次看到"该 job 已到期"的时刻（= 唤醒后取 now）
 *   finish_ns    job 体返回后取的时刻
 * 三者之差就是两类抖动的定义：
 *   release_late = dispatch - release   （唤醒路径：定时器到期 → 线程被调度到）
 *   exec         = finish  - dispatch   （job 体 + 同拍前面 job 的排队）
 * 环满则覆盖最旧；slot 数取 2 的幂，按 seq 取模。
 * 6 job / 1 ms~500 ms 周期下约 1362 拍/秒，2^19 槽 ≈ 6 分钟，够覆盖 130 s 窗口。
 * ------------------------------------------------------------------------- */
#ifndef PLC_LET_TRACE_SLOTS
#define PLC_LET_TRACE_SLOTS (1u << 19)
#endif

struct plc_let_trace_ent {
	uint32_t seq;          /* 全局递增序号（从 0 起） */
	uint32_t job;          /* job 下标 */
	int64_t  release_ns;
	int64_t  dispatch_ns;
	int64_t  finish_ns;
};

/* ---------------------------------------------------------------------------
 * 当前 dispatch 的上下文（供版本化单元打戳/归属，不参与调度决策）
 *
 *   plc_let_dispatch_ns()  本拍 dispatch 的起始时刻。
 *                          数据"何时可见"以此为戳：job 体开始执行时取，
 *                          与 trace 的 dispatch_ns 同源，不额外读时钟。
 *   plc_let_current_job()  正在执行的 job 名（dispatch 期间有效）。
 *                          读者/写者的归属由运行时给出，不由调用点自报 ——
 *                          job 名写错在编译期发现不了，只能靠运行时真值。
 * ------------------------------------------------------------------------- */
int64_t plc_let_dispatch_ns(void);
const char *plc_let_current_job(void);

/* 某个 job 到当前为止的最大 release 抖动（ns）。用于把"数据年龄"的上界
 * 抬高到调度抖动允许的量级：age 的上界 = 名义 age + 生产者 let + 双方抖动。
 * 名字不存在返回 0。 */
int64_t plc_let_jitter_max_ns(const struct plc_let_runtime *rt,
			      const char *job_name);

unsigned plc_let_trace_count(void);
int  plc_let_trace_get(unsigned idx, struct plc_let_trace_ent *out);
void plc_let_trace_reset(void);
/* 文本导出：# seq job release_ns dispatch_ns finish_ns（每行一条，按时间顺序） */
void plc_let_trace_dump(FILE *out);

int  plc_let_init(struct plc_let_runtime *rt,
		  const struct plc_let_job *jobs, unsigned job_count,
		  unsigned mode);
int  plc_let_run(struct plc_let_runtime *rt);
int  plc_let_tick(struct plc_let_runtime *rt);
void plc_let_stop(struct plc_let_runtime *rt);

void plc_let_get_stats(const struct plc_let_runtime *rt, unsigned job_id,
		       struct plc_let_stats *out);
void plc_let_aggregate_stats(const struct plc_let_runtime *rt,
			     struct plc_let_stats *out);
int  plc_let_find_job(const struct plc_let_runtime *rt, const char *name);

void plc_let_print_summary(FILE *out, const struct plc_let_runtime *rt,
			   const char *baseline, int exit_code);

#ifdef __cplusplus
}
#endif

#endif /* PLC_LET_H */
