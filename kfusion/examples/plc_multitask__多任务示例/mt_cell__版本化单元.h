/*
 * mt_cell__版本化单元.h — 跨任务共享变量的版本化单元（M1c）
 *
 * 为什么需要
 * ----------
 * M1a/M1b 把"谁读谁写、最坏滞后多少"写成了声明，但那是**算**出来的，不是
 * **测**出来的：消费者拿到的值属于哪一拍、这一拍的数据究竟有多旧，运行时
 * 一无所知。声明错了（改了 period 忘改 age、生产者悄悄超期）没人发现。
 *
 * 本单元给每个跨任务变量加三样东西：
 *   v      值（统一存 int64，定点与 int 共用，读出按调用点类型回转）
 *   seq    发布序号（0 = 从未发布；单调递增，回退即异常）
 *   ts_ns  发布时刻（在真正写值的那一行取时钟）
 *
 * 于是"数据年龄"从声明变成可观测量：读者拿到 ts_ns，与自己的读时刻相减，
 * 就是这一拍**实测**的 age，可与声明的 max_age 直接对照。
 *
 * 三个必须写死的约定
 * ------------------
 * 1) 时间戳在**真正发布/读取的那一行**取（clock_gettime；内核臂由 Pass 映射到
 *    plc_ktime_get_ts）。不能用"本拍 dispatch 时刻"代替 —— 那等于假定 job 体
 *    开头就写好值，job 体内任何前置耗时都被藏掉：注入 20 ms 延迟时会得出
 *    "age 只涨 27 µs" 的假象（本轮实测踩过）。代价是每次多一次时钟读取，
 *    约 20–40 ns，相对 let 预算可忽略。
 * 2) 归属名取 plc_let_current_job()，不允许调用点自报。job 名写错在编译期
 *    发现不了，只能靠运行时真值。
 * 3) seq 在最后写。读者按 seq→值→seq 双读判撕裂：两次 seq 不同说明读到
 *    半新半旧（生产者抢占/多核），这种读不能当有效样本，单独计 torn。
 *
 * 判据（上界为什么是 max_age + (let − w_min) + 双方抖动）
 * -----------------------------------------------------
 * 声明的 max_age 按 LET 提交语义算：数据到**生产者 let 窗口结束**才可见，
 * 即**声明提交时刻** commit = release + let。而实现是"算完立即发布"，
 * 实际发布时刻 = release + w，其中 w ∈ [let_write_min, let_write]
 * （M4 声明上界、M6 声明下界；越界分别由 write_late / write_early 判）。于是
 *
 *     实测 age = 名义 age + (let_p − w) + (jitter_c − jitter_p)
 *
 * **w 越小，实测 age 越大** —— 发布得越早，读者手上这份数据看起来越旧。
 * 所以能收紧上界的是 w 的**下界**，得
 *
 *     实测 age <= max_age + (let_p − w_min) + (jitter_c + jitter_p)
 *
 * 这里的 w_min 优先取**声明值** let_write_min_ns（M6）：它在 setup 阶段就是常量，
 * 审计不必带 trace。声明写 0（只承诺 w ≥ release）时退回运行时实测最早发布
 * （plc_let_job_state.win_write_off_min_ns）—— 那一版要跑起来才有，且 running min
 * 会随观测时长越来越小而让上界越来越松。两条路都只松不紧。
 *
 * 抖动用运行时实测最大值，判据自适应。唯一的人工常数是 50 µs 下限，只为覆盖
 * 启动最初几拍（那时 jitter_max 还是 0，而唤醒路径本来就有几十 µs 量级）。
 *
 * **方向别弄反**：声明的 let_write_ns 是 w 的**上界**，拿它替掉 let_p 会放松
 * (let − let_write) µs（本用例 sensor 2500 µs、pid 4800 µs，足够把 2 ms 的边
 * 放宽到 4.5 ms）。写窗进判据的方式是"把 w 钉在区间内、让 w_min 有意义"，
 * 不是直接加进上界。反过来，下界填得太大会让上界偏紧 —— 那不是"更严格"，
 * 是判据失真，由 write_early 在运行期抓出来。
 *
 * 超过上界只能有一个原因，都是真故障：生产者这一拍晚提交（超期/丢拍），
 * 或读者被推迟到别的拍。此时计 over 并报超出量。
 */
#ifndef MT_CELL_H
#define MT_CELL_H

#include <stdint.h>
#include <time.h>

#include "plc_fixed__定点Q.h"
#include "plc_let__LET.h"

#ifndef MT_CELL_SLACK_FLOOR_US
#define MT_CELL_SLACK_FLOOR_US 50	/* 仅覆盖启动瞬态，见上文 */
#endif

struct mt_cell {
	int64_t  v;
	uint32_t seq;
	int64_t  ts_ns;
};

static inline int64_t mt_cell_now_ns(void)
{
	struct timespec ts;

	if (clock_gettime(CLOCK_MONOTONIC, &ts) != 0)
		return 0;
	return (int64_t)ts.tv_sec * 1000000000LL + (int64_t)ts.tv_nsec;
}

/* 生产者：值 → 时间戳 → 序号（序号最后写，读者见 seq 变即三项已就绪）
 * 末尾打一个写标记，把它刚取的 ts_ns 顺手传进去：运行时据此判"本拍是否
 * 先读后写"与"写是否晚于声明期限"，**不额外读钟**。 */
#define MT_CELL_PUBLISH(c, val) do {					\
	int64_t _mt_w = mt_cell_now_ns();				\
	(c).v = (int64_t)(val);						\
	(c).ts_ns = _mt_w;						\
	(c).seq = (c).seq + 1u;						\
	plc_let_phase_mark_at(PLC_LET_PHASE_WRITE, _mt_w);		\
} while (0)

/* 消费者：seq → 值/时间戳 → seq，双读判撕裂后交运行时记账
 * 读时刻只取一次，既用于 age 也用于读窗判定。 */
#define MT_CELL_READ(c, nm, out) do {					\
	uint32_t _mt_s0 = (c).seq;					\
	int64_t  _mt_v = (c).v;						\
	int64_t  _mt_ts = (c).ts_ns;					\
	uint32_t _mt_s1 = (c).seq;					\
	int64_t  _mt_now = mt_cell_now_ns();				\
	(out) = (__typeof__(out))_mt_v;					\
	mt_cell_observe((nm), plc_let_current_job(), _mt_ts, _mt_s0, _mt_s1, \
			_mt_now);					\
	plc_let_phase_mark_at(PLC_LET_PHASE_READ, _mt_now);		\
} while (0)

/* 读侧记账：按 (var, cons) 找到声明边，累加计数与最大 age。
 * seq0 == 0 表示从未发布（启动预热），不计 age；seq0 != seq1 计 torn。 */
void mt_cell_observe(const char *var, const char *cons,
		     int64_t ts_ns, uint32_t seq0, uint32_t seq1,
		     int64_t now_ns);

/* 汇总一行（MtCell: ...），无违规时也应打印，避免"没打印 = 没跑"的歧义。 */
void mt_cell_print_summary(void);

#endif /* MT_CELL_H */
