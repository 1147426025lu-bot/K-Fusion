/*
 * plc_multitask_tasks__任务集.c — Q 定点传感融合、PID、日志、堆分配统计
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

#include "plc_multitask__多任务.h"
#include "plc_fixed__定点Q.h"

unsigned long g_mt_task_runs;
unsigned long g_alarm_edges;
/* M1c：三个跨任务变量带版本戳（见 mt_cell__版本化单元.h） */
struct mt_cell g_alarm_active;
struct mt_cell g_fused_temp;
struct mt_cell g_pid_output;

/* 负向测试用：把 pid 的生产推迟 N µs，验证"消费者拿到过旧数据"能被测出来。
 * 默认 0 = 不注入。sleep 而非忙等，因为它要模拟的是"这一拍没按时提交"，
 * 不是"算得慢"。（内核臂里 clock_nanosleep 由 Pass 映射到 plc_clock_nanosleep） */
#ifndef MT_INJECT_PID_DELAY_US
#define MT_INJECT_PID_DELAY_US 0
#endif

/* 负向测试用（M4）：把 pid 的"先读后写"倒过来 —— 先发布一个值，再读输入。
 * 这样那次读有可能看到本 job 本拍刚写出的值（快照不再一致），运行时的
 * 顺序判据必须计 order_violations。默认 0 = 不注入。
 * 值本身用 1.0 定点，故意与真实输出不同，便于在日志里认出注入臂。 */
#ifndef MT_INJECT_WRITE_BEFORE_READ
#define MT_INJECT_WRITE_BEFORE_READ 0
#endif

void mt_state_init(void)
{
	/* seq=0 表示"从未发布"：首拍读侧跳过 age 判据（启动预热），
	 * 否则 ts_ns=0 会让第一拍算出一个天文数字的 age。 */
	g_fused_temp.v = (int64_t)PLC_FIX32(48.0);
	memset(&g_pid_output, 0, sizeof(g_pid_output));
	memset(&g_alarm_active, 0, sizeof(g_alarm_active));
}

static plc_fix32_t g_sensors[4] = {
	PLC_FIX32(48.5), PLC_FIX32(49.2), PLC_FIX32(50.1), PLC_FIX32(49.8),
};
static plc_fix32_t g_weights[4] = {
	PLC_FIX32(0.25), PLC_FIX32(0.25), PLC_FIX32(0.30), PLC_FIX32(0.20),
};
static plc_fix32_t g_pid_integral;
static plc_fix32_t g_pid_prev_err;
static const plc_fix32_t Kp = PLC_FIX32(1.20);
static const plc_fix32_t Ki = PLC_FIX32(0.05);
static const plc_fix32_t Kd = PLC_FIX32(0.01);
static const plc_fix32_t g_setpoint = PLC_FIX32(50.0);
static const plc_fix32_t g_alarm_hi = PLC_FIX32(55.0);
static const plc_fix32_t g_alarm_lo = PLC_FIX32(42.0);

static void fix32_print_parts(plc_fix32_t v, int *whole, int *frac2)
{
	int64_t frac;

	if (whole)
		*whole = plc_fix32_to_int(v);
	frac = (int64_t)(v & 0xFFFFFFFF) * 100;
	if (frac2)
		*frac2 = (int)(frac >> 32);
}

static plc_fix32_t fix32_weighted_sum(void)
{
	plc_fix32_t fused = 0;
	int i;

	for (i = 0; i < 4; i++) {
		plc_fix32_t term =
			(plc_fix32_t)plc_fix_mul_i64(g_sensors[i], g_weights[i], 32);

		fused = fused + term;
	}
	return fused;
}

void task_sensor_fusion(void)
{
	plc_fix32_t fused, drift, scaled;
	int idx;

	fused = fix32_weighted_sum();
	idx = (int)(g_mt_tick % 4);
	drift = (plc_fix32_t)plc_fix_mul_i64(PLC_FIX32(0.02),
					     PLC_FIX32((double)((int)(g_mt_tick % 5) - 2)),
					     32);
	g_sensors[idx] = g_sensors[idx] + drift;
	scaled = (plc_fix32_t)plc_fix_mul_i64(drift, PLC_FIX32(0.1), 32);

	pthread_mutex_lock(&g_state_lock);
	MT_CELL_PUBLISH(g_fused_temp, fused + scaled);
	pthread_mutex_unlock(&g_state_lock);
}

void task_pid_control(void)
{
	plc_fix32_t measured, err, deriv, p_term, i_term, d_term, out;

#if MT_INJECT_PID_DELAY_US > 0
	{
		struct timespec d;

		d.tv_sec = MT_INJECT_PID_DELAY_US / 1000000;
		d.tv_nsec = (long)(MT_INJECT_PID_DELAY_US % 1000000) * 1000L;
		clock_nanosleep(CLOCK_MONOTONIC, 0, &d, NULL);
	}
#endif

#if MT_INJECT_WRITE_BEFORE_READ > 0
	/* 故障注入：先写后读。运行时按"首个写之后仍有读"判违约。 */
	pthread_mutex_lock(&g_state_lock);
	MT_CELL_PUBLISH(g_pid_output, PLC_FIX32(1.0));
	pthread_mutex_unlock(&g_state_lock);
#endif

	pthread_mutex_lock(&g_state_lock);
	MT_CELL_READ(g_fused_temp, "g_fused_temp", measured);
	pthread_mutex_unlock(&g_state_lock);

	err = g_setpoint - measured;
	g_pid_integral = g_pid_integral +
		(plc_fix32_t)plc_fix_mul_i64(err, Ki, 32);
	deriv = err - g_pid_prev_err;
	g_pid_prev_err = err;

	p_term = (plc_fix32_t)plc_fix_mul_i64(err, Kp, 32);
	i_term = g_pid_integral;
	d_term = (plc_fix32_t)plc_fix_mul_i64(deriv, Kd, 32);
	out = p_term + i_term + d_term;

	if (plc_fix32_cmp(out, PLC_FIX32(100.0)) > 0)
		out = PLC_FIX32(100.0);
	else if (plc_fix32_cmp(out, PLC_FIX32(0.0)) < 0)
		out = PLC_FIX32(0.0);

	pthread_mutex_lock(&g_state_lock);
	MT_CELL_PUBLISH(g_pid_output, out);
	MT_CELL_PUBLISH(g_alarm_active,
			(plc_fix32_cmp(measured, g_alarm_hi) > 0 ||
			 plc_fix32_cmp(measured, g_alarm_lo) < 0) ? 1 : 0);
	pthread_mutex_unlock(&g_state_lock);
}

void task_alarm_log(void)
{
	int whole = 0, frac2 = 0;
	plc_fix32_t temp, out;
	int alarm;

	/* 三个值必须在同一把锁里取成快照：分次读会跨拍（pid 20 ms 才更新一次，
	 * 而 alarm_log 100 ms 一轮），日志里会出现 temp 与 alarm 不同拍的组合。 */
	pthread_mutex_lock(&g_state_lock);
	MT_CELL_READ(g_fused_temp, "g_fused_temp", temp);
	MT_CELL_READ(g_pid_output, "g_pid_output", out);
	MT_CELL_READ(g_alarm_active, "g_alarm_active", alarm);
	pthread_mutex_unlock(&g_state_lock);

	fix32_print_parts(temp, &whole, &frac2);
	printf("mt: tick=%lu temp=%d.%02d pid=%d alarm=%d\n",
	       g_mt_tick, whole, frac2, plc_fix32_to_int(out), alarm);
}

void task_stats_heap(void)
{
	char *buf;
	unsigned long n;

	buf = (char *)malloc(128);
	if (!buf)
		return;
	n = g_mt_task_runs;
	snprintf(buf, 128, "heap_stats runs=%lu tick=%lu", n, g_mt_tick);
	if ((n % 7) == 0)
		printf("mt: %s\n", buf);
	free(buf);
}

void task_watchdog_poll(void)
{
	static int last_alarm;
	int alarm_now;

	pthread_mutex_lock(&g_state_lock);
	MT_CELL_READ(g_alarm_active, "g_alarm_active", alarm_now);
	pthread_mutex_unlock(&g_state_lock);

	if (alarm_now && !last_alarm) {
		g_alarm_edges++;
		printf("mt: watchdog ALARM edge at tick=%lu\n", g_mt_tick);
	}
	last_alarm = alarm_now;
}
