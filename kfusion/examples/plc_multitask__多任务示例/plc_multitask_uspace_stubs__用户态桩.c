/* 仅用户态 gcc 演示链接用；不参与 PLCFusion 融合 */
#include <stdint.h>

/* 宿主身份（M4b）：多任务时序表按宿主分治，窗口随宿主而变。本文件只在用户态
 * 链接里出现，所以这里出声就是"我在用户态"；内核侧由 plc_hrtimer_core.c 定义 1。
 * 两处少一个就链接失败（未定义 mt_jobs_host_is_kernel），不会静默选错表。 */
const int mt_jobs_host_is_kernel = 0;

/* 测量姿势查询（M4c）。窗口判据要问"这轮测的是契约还是分块/CFS"。
 * 用户态臂没有分块这个概念（它直接 clock_nanosleep），线程优先级由调用方
 * 设，所以这两个问题的答案对它是"不适用"——返回规范值，让门禁通过。
 * 内核侧由 plc_hrtimer_core.c / plc_fused_host.c 各自定义；少一个就链接失败。 */
unsigned long long plc_hr_sleep_chunk_ns_get(void) { return 0; }
int plc_fused_worker_prio_get(void) { return 1; }
int plc_win_allow_noncanonical_get(void) { return 1; }

void plc_fused_stats_tick(void) { }

int64_t plc_fix_mul_i64(int64_t a, int64_t b, int frac_bits)
{
	return (int64_t)(((__int128)a * (__int128)b) >> frac_bits);
}

int64_t plc_fix_div_i64(int64_t a, int64_t b, int frac_bits)
{
	if (!b)
		return 0;
	return (int64_t)(((__int128)a << frac_bits) / (__int128)b);
}
