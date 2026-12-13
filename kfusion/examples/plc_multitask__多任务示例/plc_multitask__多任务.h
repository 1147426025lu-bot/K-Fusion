/*
 * plc_multitask__多任务.h — STRICT LET 多 job 演示（PLCFusion）
 */
#ifndef PLC_MULTITASK_H
#define PLC_MULTITASK_H

#include <pthread.h>
#include "plc_fixed__定点Q.h"
#include "plc_let__LET.h"
#include "mt_cell__版本化单元.h"

#define MT_MAX_PRIO     8
#define MT_TASK_COUNT   4
#define MT_LET_JOB_COUNT 6
#define MT_LOOP_MS      1
#define MT_MS_TO_NS(ms) ((uint64_t)(ms) * 1000000ULL)

/* 每个 job 声明读写哪些跨任务共享变量。私有 static（g_pid_integral 等）不列。
 * 这张表与 mt_dep_edges[] 一起构成"数据依赖"的唯一真值：写了没声明、
 * 声明了没写、滞后与配置不符，都由 mt_dep_check_config() 在 setup 阶段
 * fail-closed，不靠人眼核对。 */
#define MT_IO_MAX 8
struct mt_job_io {
	const char *name;
	const char *reads[MT_IO_MAX];
	const char *writes[MT_IO_MAX];
};

/* 一条跨任务数据边 + 允许的数据年龄上界（名义值，不含抖动/超期）。 */
struct mt_dep_edge {
	const char *var;
	const char *prod;
	const char *cons;
	uint64_t max_age_ns;
};

#ifndef MT_RUN_LOOPS
#define MT_RUN_LOOPS    500
#endif

/* 全局状态（manifest 导出）
 *
 * M1c 起三个跨任务变量是版本化单元（值 + 发布序号 + 发布时刻），不再是裸标量：
 * 消费者能拿到"这一拍的数据是哪一拍产的"，运行时据此实测数据年龄。 */
extern volatile int shutdown;
extern unsigned long g_mt_tick;
extern unsigned long g_mt_task_runs;
extern unsigned long g_alarm_edges;
extern struct mt_cell g_alarm_active;
extern struct mt_cell g_fused_temp;
extern struct mt_cell g_pid_output;

extern pthread_mutex_t g_state_lock;
extern struct plc_let_runtime g_mt_let;

void mt_state_init(void);
int  mt_let_setup(void);
int  mt_let_run(void);
/* 校验 mt_job_io[] / mt_dep_edges[] 与 mt_let_jobs[] 一致、FP 符合 RM。
 * 0 = 通过；-1 = 声明与配置不符（调用方应拒绝启动）。 */
int  mt_dep_check_config(void);

/* 读写窗汇总（M4）：每个声明了窗口的 job 报声明期限 / 实测最大偏移 /
 * 三类违约（读晚、写晚、同拍"写后又读"）。收尾打印一次。 */
void mt_win_print_summary(void);

void task_sensor_fusion(void);
void task_pid_control(void);
void task_alarm_log(void);
void task_stats_heap(void);
void task_watchdog_poll(void);

void mt_supervisor_job(void *ctx);

#endif /* PLC_MULTITASK_H */
