/* 自动生成，请勿手改。
 * 生成器：kfusion/scripts/fusion_codegen__生成融合代码.py --mt-jobs-out
 * 输入：mt_jobs.plan.json
 * 输入内容 sha256[:16] = 6f9364c64361f853
 *
 * 这里只写文件名不写路径：同一份 plan 从不同 cwd（比如自测里用
 * scripts/test/../../examples/... 调）生成时必须逐字节相同，否则
 * --mt-jobs-check 会把「调用方式不同」误判成「表漂移」。
 *
 * 这是 6 个 LET job 的时序契约（周期/相位/let/读写窗/发布区间/优先级/任务体）。
 * 读写窗是相对 release 的上界：所有读要在 let_read_ns 前完成、所有写要在
 * let_write_ns 前发出，且读窗不晚于写窗。0 表示该侧没有读（或没有写）。
 * 两项都 0 = 未声明窗口，运行期只判「同拍是否先读后写」这一条顺序。
 *
 * 发布区间 [let_write_min_ns, let_write_ns] 是写发出偏移 w 的声明范围（M6）。
 * 上端由 write_late 判，下端由 write_early 判。上端只证明「不算晚」，下端才是
 * 年龄上界的依据：age = 名义 age + (let − w) + 抖动，w 越小 age 越大，所以
 * 收紧只能用**下端**。把上端代进去是把上界放松 (let − let_write)，方向相反。
 * 下界写 0 = 只承诺 w ≥ release 时刻本身（trivial 可证），此时上界退回实测路径。
 * 数组顺序 = plan 里 groups 的顺序：逐拍 trace 的 job 列就是该下标，
 * 重排会让旧 trace 被静默错标；调度只看 prio，不看顺序。
 *
 * 漂移即失败：
 *   python3 scripts/fusion_codegen__生成融合代码.py \
 *       <plan.json> \
 *       --mt-jobs-check <本文件>
 */
#ifndef MT_JOBS_GENERATED_H
#define MT_JOBS_GENERATED_H

#include "plc_let__LET.h"

#define MT_JOBS_SOURCE_SHA "6f9364c64361f853"

#if !defined(MT_LET_JOB_COUNT)
#define MT_LET_JOB_COUNT 6
#endif
#if MT_LET_JOB_COUNT != 6
#error "job 表与 MT_LET_JOB_COUNT 不一致：生成器产 6 个，头文件声明别的值"
#endif

/* 宿主口径（M4b）
 * ----------------
 * 读/写窗是**相对 release 的端到端偏移**：里面含着该宿主的派发/唤醒
 * 延迟，所以同一个数不可能对两个宿主同时成立。M4 只声明了用户态臂的
 * 实测值（读 100 µs），套到融合臂上 read_late=32511/36404（89%）、
 * 实测最长 3381 µs —— 而汇总行照样打「违约 0」，因为判据套错了宿主。
 *
 * **不要用 __KERNEL__ 选表**（这是实测踩到的）：融合路径里应用侧的 TU
 * 由流水线用宿主编译器产出 `*_kernel.o_shipped`，kbuild 的 -D__KERNEL__
 * 到不了那里。用 __KERNEL__ 判的结果是 .ko 里只编进了 userspace 一份表
 * （`strings` 命中不到 "linux_kernel"），两臂都打 active=userspace，
 * 而没有任何报错 —— 又是一次静默选错。
 *
 * 所以改成**运行期选表**，身份由各宿主自己定义：
 *   内核   src/plc_hrtimer_core__定时核心.c   const int mt_jobs_host_is_kernel = 1;
 *   用户态 examples/.../plc_multitask_uspace_stubs__用户态桩.c  = 0;
 * 少定义一个就**链接失败**（未定义符号点名 mt_jobs_host_is_kernel），
 * 不会静默落到另一个宿主的表上。
 *
 * 声明覆盖的宿主：userspace, linux_kernel
 * 两张表除窗口三项外逐字相同 —— 这正是「宿主相关的只有窗口」的可 diff 形式。
 */
#define MT_JOBS_HOSTS_DECLARED "userspace, linux_kernel"
extern const int mt_jobs_host_is_kernel;

/* 表：linux_kernel —— 窗口三项按该宿主声明；其余字段两表逐字相同 */
static const struct plc_let_job mt_let_jobs__kernel[MT_LET_JOB_COUNT] = {
	{
		.name = "supervisor",
		.fn = mt_supervisor_job,
		.ctx = NULL,
		.period_ns = 1000000ULL,
		.phase_ns = 0ULL,
		.let_ns = 800000ULL,
		.let_read_ns = 0ULL,
		.let_write_ns = 0ULL,
		.let_write_min_ns = 0ULL,
		.prio = MT_PRIO_SUPERVISOR,
		.flags = 0,
	},
	{
		.name = "sensor_fusion",
		.fn = let_wrap_sensor,
		.ctx = NULL,
		.period_ns = 10000000ULL,
		.phase_ns = 0ULL,
		.let_ns = 3000000ULL,
		.let_read_ns = 0ULL,
		.let_write_ns = 1600000ULL,
		.let_write_min_ns = 105000ULL,
		.prio = MT_PRIO_SENSOR,
		.flags = PLC_LET_SKIP_MISSED,
	},
	{
		.name = "pid_control",
		.fn = let_wrap_pid,
		.ctx = NULL,
		.period_ns = 20000000ULL,
		.phase_ns = 5000000ULL,
		.let_ns = 5000000ULL,
		.let_read_ns = 3400000ULL,
		.let_write_ns = 3450000ULL,
		.let_write_min_ns = 120000ULL,
		.prio = MT_PRIO_PID,
		.flags = PLC_LET_SKIP_MISSED,
	},
	{
		.name = "watchdog",
		.fn = let_wrap_watchdog,
		.ctx = NULL,
		.period_ns = 5000000ULL,
		.phase_ns = 0ULL,
		.let_ns = 2000000ULL,
		.let_read_ns = 3400000ULL,
		.let_write_ns = 0ULL,
		.let_write_min_ns = 0ULL,
		.prio = MT_PRIO_WATCHDOG,
		.flags = 0,
	},
	{
		.name = "alarm_log",
		.fn = let_wrap_alarm,
		.ctx = NULL,
		.period_ns = 100000000ULL,
		.phase_ns = 0ULL,
		.let_ns = 15000000ULL,
		.let_read_ns = 500000ULL,
		.let_write_ns = 0ULL,
		.let_write_min_ns = 0ULL,
		.prio = MT_PRIO_ALARM,
		.flags = PLC_LET_SKIP_MISSED,
	},
	{
		.name = "stats_heap",
		.fn = let_wrap_stats,
		.ctx = NULL,
		.period_ns = 500000000ULL,
		.phase_ns = 0ULL,
		.let_ns = 30000000ULL,
		.let_read_ns = 0ULL,
		.let_write_ns = 0ULL,
		.let_write_min_ns = 0ULL,
		.prio = MT_PRIO_STATS,
		.flags = PLC_LET_SKIP_MISSED,
	},
};

/* 表：userspace —— 窗口三项按该宿主声明；其余字段两表逐字相同 */
static const struct plc_let_job mt_let_jobs__userspace[MT_LET_JOB_COUNT] = {
	{
		.name = "supervisor",
		.fn = mt_supervisor_job,
		.ctx = NULL,
		.period_ns = 1000000ULL,
		.phase_ns = 0ULL,
		.let_ns = 800000ULL,
		.let_read_ns = 0ULL,
		.let_write_ns = 0ULL,
		.let_write_min_ns = 0ULL,
		.prio = MT_PRIO_SUPERVISOR,
		.flags = 0,
	},
	{
		.name = "sensor_fusion",
		.fn = let_wrap_sensor,
		.ctx = NULL,
		.period_ns = 10000000ULL,
		.phase_ns = 0ULL,
		.let_ns = 3000000ULL,
		.let_read_ns = 0ULL,
		.let_write_ns = 500000ULL,
		.let_write_min_ns = 5000ULL,
		.prio = MT_PRIO_SENSOR,
		.flags = PLC_LET_SKIP_MISSED,
	},
	{
		.name = "pid_control",
		.fn = let_wrap_pid,
		.ctx = NULL,
		.period_ns = 20000000ULL,
		.phase_ns = 5000000ULL,
		.let_ns = 5000000ULL,
		.let_read_ns = 100000ULL,
		.let_write_ns = 200000ULL,
		.let_write_min_ns = 5000ULL,
		.prio = MT_PRIO_PID,
		.flags = PLC_LET_SKIP_MISSED,
	},
	{
		.name = "watchdog",
		.fn = let_wrap_watchdog,
		.ctx = NULL,
		.period_ns = 5000000ULL,
		.phase_ns = 0ULL,
		.let_ns = 2000000ULL,
		.let_read_ns = 100000ULL,
		.let_write_ns = 0ULL,
		.let_write_min_ns = 0ULL,
		.prio = MT_PRIO_WATCHDOG,
		.flags = 0,
	},
	{
		.name = "alarm_log",
		.fn = let_wrap_alarm,
		.ctx = NULL,
		.period_ns = 100000000ULL,
		.phase_ns = 0ULL,
		.let_ns = 15000000ULL,
		.let_read_ns = 300000ULL,
		.let_write_ns = 0ULL,
		.let_write_min_ns = 0ULL,
		.prio = MT_PRIO_ALARM,
		.flags = PLC_LET_SKIP_MISSED,
	},
	{
		.name = "stats_heap",
		.fn = let_wrap_stats,
		.ctx = NULL,
		.period_ns = 500000000ULL,
		.phase_ns = 0ULL,
		.let_ns = 30000000ULL,
		.let_read_ns = 0ULL,
		.let_write_ns = 0ULL,
		.let_write_min_ns = 0ULL,
		.prio = MT_PRIO_STATS,
		.flags = PLC_LET_SKIP_MISSED,
	},
};

#define mt_let_jobs \
    (mt_jobs_host_is_kernel ? mt_let_jobs__kernel : mt_let_jobs__userspace)
#define MT_JOBS_ACTIVE_HOST \
    (mt_jobs_host_is_kernel ? "linux_kernel" : "userspace")

/* 生成物身份：insmod 后 dmesg 打印、strings 可查。
 * FORCE_REBUILD_KERNEL_O 静默复用过陈旧 .o 时，这里不会出现新 sha ——
 * 这是「新表到底进没进 .ko」的唯一 fail-loud 证据。 */
static const char mt_jobs_source_id[] __attribute__((used)) =
    "mt-jobs:" MT_JOBS_SOURCE_SHA;

#endif /* MT_JOBS_GENERATED_H */
