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
	/* 读/写窗（相对 release 的偏移，M4）。
	 *
	 * 语义：本 job 在本拍里的**所有读**必须在 let_read_ns 之前完成，
	 * **所有写**必须在 let_write_ns 之后发生。契约要求
	 * let_read_ns <= let_write_ns —— 读窗与写窗不重叠，于是"同一拍内
	 * 先读后写"由**声明**保证，而不是靠任务体的语句顺序 + 数组下标 + prio
	 * 这三件互不相干的事情凑巧对齐。
	 *
	 * 两项都为 0 = 未声明：只做运行时顺序检查（不判窗口偏移），
	 * 供没有跨任务变量的例子与历史配置兼容。
	 * 单独一项为 0 是合法的：只有写没有读的 job 读窗为空，反之写窗为空。 */
	uint64_t let_read_ns;
	uint64_t let_write_ns;
};

struct plc_let_stats {
	uint64_t releases;
	uint64_t let_overruns;
	uint64_t deadline_misses;
	uint64_t skipped;
	int64_t  release_jitter_max_ns;
	uint64_t exec_max_ns;
	/* 同一拍内"某次读发生在首个写之后"的次数（M4）。
	 * 这类读可能看到本 job 刚写出的值，快照就不再是拍首一致快照。
	 * 只在 job 体内真的读+写时才可能非 0。 */
	uint64_t order_violations;
	/* 声明窗口的违约次数（M4）：读完成晚于 let_read_ns / 写发出晚于
	 * let_write_ns。两项都是**上界**（早完成合法），只在声明了窗口的
	 * job 上才可能非 0。 */
	uint64_t read_late;
	uint64_t write_late;
};

struct plc_let_job_state {
	const struct plc_let_job *desc;
	int64_t next_release_ns;
	struct plc_let_stats stats;
	/* 实测的最大偏移（相对 release），供报告对照声明值；不参与判定 */
	int64_t win_read_off_max_ns;
	int64_t win_write_off_max_ns;
	/* 实测的**最早**一次写发出偏移（M5b），0 = 还没有样本。
	 * 年龄上界要减掉它：age = 名义 age + (let − w) + 抖动，发布越早 age 越大，
	 * 所以收上界只能用 w 的**下界**，声明的 let_write_ns 是上界、方向相反。
	 * 0 同时是"无样本"哨兵 —— 偏移恒 ≥ 0，用 == 0 判首样本不会错；
	 * 退化时上界就是旧行为（+ let），只会更松、不会更紧。 */
	int64_t win_write_off_min_ns;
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

/* ---------------------------------------------------------------------------
 * 本拍相位记账（M4）
 *
 * 版本化单元在每次读/写时各调一次。判据只用两类东西：
 *   顺序 —— 纯计数器，不读时钟。违反 = 存在一次读发生在首个写之后
 *           （last_read_seq > first_write_seq），那次读可能看到本 job 本拍
 *           刚写出的值，快照不再一致，计 order_violations。
 *   偏移 —— **复用调用点本来就要取的时钟**（PUBLISH 取写时刻、READ 取读时刻），
 *           所以整套检查对被测路径的增量只是几个整数比较。
 *
 * 偏移基准是 **release**（与 let 判据同源），于是"读完成期限 / 写发出期限"
 * 与"let 期限"是同一把尺子，dispatch 抖动被如实计入再比较。
 *
 * 声明版本是 plc_let_job.let_read_ns/let_write_ns（生成期校验读窗早于写窗）；
 * 这里是实现版本的同一件事。两者都成立才叫"契约成立"，只有声明叫纸面契约。
 * ------------------------------------------------------------------------- */
#define PLC_LET_PHASE_READ  0u
#define PLC_LET_PHASE_WRITE 1u

/* 调用点已经取了时刻时用这个，避免二次读钟 */
void plc_let_phase_mark_at(unsigned kind, int64_t now_ns);
/* 没有现成时刻时用这个（自己取一次） */
void plc_let_phase_mark(unsigned kind);
uint32_t plc_let_phase_reads(void);
uint32_t plc_let_phase_writes(void);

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
