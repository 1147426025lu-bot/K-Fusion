/* 自动生成，请勿手改。
 * 生成器：kfusion/ir/mt_contract__任务契约抽取.py --emit-header
 * 输入：调度器.c + 任务集.c + 主程序.c（supervisor 的执行体在主程序里）
 * 输入内容 sha256[:16] = a75b141ab44be1ad
 *
 * 规则：只统计任务集里**非 static** 的跨文件全局；锁与运行时计数
 * （g_mt_task_runs, g_mt_tick）不计；同一变量多写者直接报错。
 * 改任务函数体或时序参数后重新生成，否则 mt_dep_check_config() 会拒启动。
 */
#ifndef MT_CONTRACT_GENERATED_H
#define MT_CONTRACT_GENERATED_H

static const struct mt_job_io mt_job_io[MT_LET_JOB_COUNT] = {
	[0] = { .name = "supervisor", .reads = { NULL }, .writes = { NULL } },
	[1] = { .name = "sensor_fusion", .reads = { NULL }, .writes = { "g_fused_temp", NULL } },
	[2] = { .name = "pid_control", .reads = { "g_fused_temp", NULL }, .writes = { "g_alarm_active", "g_pid_output", NULL } },
	[3] = { .name = "watchdog", .reads = { "g_alarm_active", NULL }, .writes = { "g_alarm_edges", NULL } },
	[4] = { .name = "alarm_log", .reads = { "g_alarm_active", "g_fused_temp", "g_pid_output", NULL }, .writes = { NULL } },
	[5] = { .name = "stats_heap", .reads = { NULL }, .writes = { NULL } },
};

static const struct mt_dep_edge mt_dep_edges[] = {
	{ .var = "g_alarm_active", .prod = "pid_control", .cons = "alarm_log", .max_age_ns = 10000000ULL },
	{ .var = "g_alarm_active", .prod = "pid_control", .cons = "watchdog", .max_age_ns = 15000000ULL },
	{ .var = "g_fused_temp", .prod = "sensor_fusion", .cons = "alarm_log", .max_age_ns = 7000000ULL },
	{ .var = "g_fused_temp", .prod = "sensor_fusion", .cons = "pid_control", .max_age_ns = 2000000ULL },
	{ .var = "g_pid_output", .prod = "pid_control", .cons = "alarm_log", .max_age_ns = 10000000ULL },
};

#define MT_DEP_EDGE_COUNT (sizeof(mt_dep_edges) / sizeof(mt_dep_edges[0]))

#endif /* MT_CONTRACT_GENERATED_H */
