/*
 * plc_fused_host.c — 通用 fused 模块宿主（kthread 入口 / main 路径）
 *
 * 功能: 按 manifest 启动 FUSE_KTHREAD_ENTRY 或 FUSE_RUN_MAIN=1 时跑 main()
 * 构建: ignite_fused__通用ko构建.sh -DFUSED_ENTRY_SYMBOL=... -DFUSED_RUN_MAIN=...
 * 卸载: echo 1 > /sys/module/<name>_mod/parameters/shutdown_request && rmmod
 */
#include <linux/module.h>
#include <linux/kthread.h>
#include <linux/completion.h>
#include <linux/sched.h>
#include <linux/sched/rt.h>
/* 5.15 的 linux/sched/types.h 只有 task_cputime，struct sched_param 在 uapi 里 */
#include <uapi/linux/sched/types.h>
#include <linux/cpumask.h>
#include <linux/moduleparam.h>
#include <linux/debugfs.h>
#include <linux/seq_file.h>
#include <linux/atomic.h>
#include <linux/string.h>
#include <linux/uaccess.h>
#include <linux/version.h>

/* kthread_complete_and_exit() 是 5.17 才引入的；5.15 及更早只有 complete_and_exit()，
 * 两者都是 __noreturn、语义相同（都是「结束当前 kthread 并 complete」）。
 * 加这层宏是为了让同一份源码能在 5.15（Pi4 定制内核）与 6.x 上都能编。 */
#if LINUX_VERSION_CODE < KERNEL_VERSION(5, 17, 0)
#define kthread_complete_and_exit(comp, code) complete_and_exit(comp, code)
#endif

#ifndef FUSED_ENTRY_SYMBOL
#define FUSED_ENTRY_SYMBOL timerthread
#endif

#ifndef FUSED_RUN_MAIN
#define FUSED_RUN_MAIN 0
#endif

/* 定时宿主参数落地（M4c）：分块/CPU 钉扎提前到 worker 启动时，
 * 判据才不会读到"还没生效"的缺省值。定义在 plc_fused_timer_host.c。 */
void plc_fhr_apply_params(void);

#ifndef FUSED_MAIN_ARGS_DEFAULT
#define FUSED_MAIN_ARGS_DEFAULT ""
#endif

#define FUSED_MAX_ARGS 16
#define FUSED_ARG_BUF 256

#define STR(x) #x

#define FUSED_ENTRY_CONCAT2(a, b) a##b
#define FUSED_ENTRY_CONCAT(a, b) FUSED_ENTRY_CONCAT2(a, b)
#define fused_entry_fn FUSED_ENTRY_CONCAT(, FUSED_ENTRY_SYMBOL)

#if !FUSED_RUN_MAIN
extern void *fused_entry_fn(void *arg);
#else
extern int main(int argc, char **argv);
#endif

/* FUSE_GLOBALIZE_SYMBOLS=shutdown 时由融合 .o 导出；否则 weak 默认 0 */
__attribute__((weak)) int shutdown;

__attribute__((weak)) void plc_pthread_wake_all(void) { }

static struct task_struct *fused_task;
static struct completion fused_done;
static struct dentry *fused_stats_dentry;
static struct dentry *fused_stats_reset_dentry;
static struct dentry *fused_trace_dentry;
static int fused_cpu = -1;
static int fused_prio;
static bool shutdown_request;
static atomic64_t fused_loop_count = ATOMIC64_INIT(0);

/* ---------------------------------------------------------------------------
 * 逐拍轨迹环的导出口。环本身在 plc_let__LET.c 里（用户态臂写同一份环、同一套列，
 * 两臂只差运行位置）。没链接该运行时的 manifest 由 plc_runtime_stubs 给弱定义
 * （空环），所以这里用普通 extern，不取弱符号地址——arm64 5.15 的模块加载器
 * 不支持为此产生的 GOT 相对重定位。
 * ------------------------------------------------------------------------- */
struct fused_trace_ent {
	u32 seq;
	u32 job;
	s64 release_ns;
	s64 dispatch_ns;
	s64 finish_ns;
};

extern unsigned plc_let_trace_count(void);
extern int plc_let_trace_get(unsigned idx, struct fused_trace_ent *out);

#if FUSED_RUN_MAIN
static char fused_main_args[FUSED_ARG_BUF] = FUSED_MAIN_ARGS_DEFAULT;
module_param_string(main_args, fused_main_args, FUSED_ARG_BUF, 0644);
MODULE_PARM_DESC(main_args, "Arguments for fused main() (space-separated)");

static char fused_prog_name[32] = "plc_fused";
static char fused_token_storage[FUSED_MAX_ARGS][32];
static char *fused_argv_ptrs[FUSED_MAX_ARGS];
static int fused_argc;

static void fused_prepare_main_argv(void)
{
	int i = 0;
	char *p = fused_main_args;
	char *tok;

	fused_argc = 0;
	fused_argv_ptrs[fused_argc++] = fused_prog_name;

	while (fused_argc < FUSED_MAX_ARGS && p && *p) {
		while (*p == ' ' || *p == '\t')
			p++;
		if (!*p)
			break;
		tok = p;
		while (*p && *p != ' ' && *p != '\t')
			p++;
		if (*p)
			*p++ = '\0';
		strscpy(fused_token_storage[i], tok, sizeof(fused_token_storage[i]));
		fused_argv_ptrs[fused_argc++] = fused_token_storage[i];
		i++;
	}
}
#endif

void plc_fused_stats_tick(void)
{
	atomic64_inc(&fused_loop_count);
}
module_param(fused_cpu, int, 0644);
MODULE_PARM_DESC(fused_cpu, "CPU to pin fused worker (-1=any)");
module_param(fused_prio, int, 0644);
MODULE_PARM_DESC(fused_prio, "SCHED_FIFO priority for fused worker (0=keep SCHED_OTHER)");

/* 逃生开关（M4c）：窗口判据只在"整段睡 + FIFO"这个姿势下成立。默认撞上
 * 非规范姿势就拒启（见 mt_dep_check_config ⑦）—— 因为那种数据最坏：
 * chunk=100 时读偏移整体平移 +45~55 µs、read_late 全晚，看起来像"宿主差
 * 一个数量级"，其实是分块。要专门研究分块影响时才开这个开关，那时窗口
 * 判据被标为 UNAVAILABLE，违约数不参与结论。 */
static bool fused_win_allow_noncanonical;
module_param(fused_win_allow_noncanonical, bool, 0644);
MODULE_PARM_DESC(fused_win_allow_noncanonical,
		 "允许在非规范测量姿势(chunk!=0 或 CFS)下跑；窗口判据将标为不可用");

int plc_fused_worker_prio_get(void)
{
	return fused_prio;
}

int plc_win_allow_noncanonical_get(void)
{
	return fused_win_allow_noncanonical ? 1 : 0;
}

static void fused_request_stop(void)
{
	WRITE_ONCE(shutdown, 1);
	plc_pthread_wake_all();
	if (fused_task)
		wake_up_process(fused_task);
}

static int shutdown_request_set(const char *val, const struct kernel_param *kp)
{
	bool req = false;

	(void)kp;
	if (kstrtobool(val, &req))
		return -EINVAL;
	if (req)
		fused_request_stop();
	return 0;
}

static const struct kernel_param_ops shutdown_request_ops = {
	.set = shutdown_request_set,
	.get = param_get_bool,
};

module_param_cb(shutdown_request, &shutdown_request_ops, &shutdown_request, 0644);
MODULE_PARM_DESC(shutdown_request, "Write 1 to stop fused worker and allow rmmod");

static int fused_stats_show(struct seq_file *m, void *v)
{
	(void)v;
	seq_printf(m, "shutdown=%d\n", READ_ONCE(shutdown));
	seq_printf(m, "loops=%lld\n", (long long)atomic64_read(&fused_loop_count));
	seq_printf(m, "run_main=%d\n", FUSED_RUN_MAIN);
	seq_printf(m, "entry=%s\n", FUSED_RUN_MAIN ? "main" : STR(FUSED_ENTRY_SYMBOL));
	return 0;
}

static int fused_stats_open(struct inode *inode, struct file *file)
{
	return single_open(file, fused_stats_show, NULL);
}

static const struct file_operations fused_stats_fops = {
	.owner = THIS_MODULE,
	.open = fused_stats_open,
	.read = seq_read,
	.llseek = seq_lseek,
	.release = single_release,
};

static ssize_t fused_stats_reset_write(struct file *file, const char __user *ubuf,
				       size_t count, loff_t *ppos)
{
	char buf[16];
	ssize_t n;

	(void)file;
	if (!count)
		return 0;
	n = simple_write_to_buffer(buf, sizeof(buf) - 1, ppos, ubuf, count);
	if (n <= 0)
		return n;
	buf[n < (ssize_t)sizeof(buf) ? n : sizeof(buf) - 1] = '\0';
	if (strncmp(buf, "reset_stats", 11) != 0 && strncmp(buf, "reset", 5) != 0)
		return -EINVAL;
	atomic64_set(&fused_loop_count, 0);
	return count;
}

static const struct file_operations fused_stats_reset_fops = {
	.write = fused_stats_reset_write,
	.llseek = noop_llseek,
};

static int fused_trace_show(struct seq_file *m, void *v)
{
	unsigned i, count;

	(void)v;
	count = plc_let_trace_count();
	seq_printf(m, "# entries=%u\n", count);
	seq_puts(m, "# seq job release_ns dispatch_ns finish_ns\n");
	for (i = 0; i < count; i++) {
		struct fused_trace_ent e;

		if (plc_let_trace_get(i, &e) != 0)
			continue;
		seq_printf(m, "%u %u %lld %lld %lld\n", e.seq, e.job,
			   (long long)e.release_ns, (long long)e.dispatch_ns,
			   (long long)e.finish_ns);
	}
	return 0;
}

static int fused_trace_open(struct inode *inode, struct file *file)
{
	return single_open(file, fused_trace_show, NULL);
}

static const struct file_operations fused_trace_fops = {
	.owner = THIS_MODULE,
	.open = fused_trace_open,
	.read = seq_read,
	.llseek = seq_lseek,
	.release = single_release,
};

static int fused_worker(void *arg)
{
	(void)arg;

	/* 分块/CPU 钉扎必须在 main 之前落地：`mt_let_setup()` 的测量姿势门禁
	 * 读的是**生效值**，而 plc_nanosleep 里的懒初始化要等到第一次睡眠 ——
	 * 那已经是 main 之后了（M4c：A 格传 chunk=0 却被判成 100）。 */
	plc_fhr_apply_params();

	if (fused_cpu >= 0 && fused_cpu < nr_cpu_ids && cpu_online(fused_cpu))
		set_cpus_allowed_ptr(current, cpumask_of(fused_cpu));

	/* 调度类必须与对照臂一致，否则测的是 CFS 唤醒延迟而不是运行位置。
	 * 默认 0 = 不改（保持历史行为）；测量脚本显式给 99，与 chrt -f 99 对齐。 */
	if (fused_prio > 0) {
		/* sched_setscheduler_nocheck 在 5.15 没导出给模块；sched_setattr_nocheck
		 * 是 GPL 导出且能直接给任意优先级，等价于 chrt -f N 的效果。 */
		struct sched_attr attr = {
			.size = sizeof(attr),
			.sched_policy = SCHED_FIFO,
			.sched_priority = (u32)fused_prio,
		};
		int err = sched_setattr_nocheck(current, &attr);

		if (err)
			printk("PLCFusion: SCHED_FIFO prio=%d 设置失败 err=%d\n",
			       fused_prio, err);
		else
			printk("PLCFusion: worker policy=FIFO prio=%d cpu=%d\n",
			       fused_prio, fused_cpu);
	} else {
		printk("PLCFusion: worker policy=SCHED_OTHER prio=0 cpu=%d\n",
		       fused_cpu);
	}

#if FUSED_RUN_MAIN
	int mrc;

	fused_prepare_main_argv();
	printk("PLCFusion: running fused main() argc=%d\n", fused_argc);
	mrc = main(fused_argc, fused_argv_ptrs);
	/* 模块加载本身仍返回 0（main 在 kthread 里），所以判"这轮到底跑没跑"
	 * 只能看这一行与它前面的拒启文案 —— 否则拒启和正常跑完在 rc 上一样。 */
	printk("PLCFusion: fused main rc=%d%s\n", mrc,
	       mrc ? "（setup 被拒或异常退出：本批数据不可用）" : "");
#else
	printk("PLCFusion: running fused entry %s()\n", STR(FUSED_ENTRY_SYMBOL));
	fused_entry_fn(NULL);
#endif

	printk("PLCFusion: fused worker done (shutdown=%d)\n", READ_ONCE(shutdown));
	kthread_complete_and_exit(&fused_done, 0);
}

static int __init fused_host_init(void)
{
	init_completion(&fused_done);
	fused_stats_dentry = debugfs_create_file("fused_stats", 0444, NULL, NULL,
						 &fused_stats_fops);
	fused_stats_reset_dentry = debugfs_create_file("fused_stats_reset", 0200,
						       NULL, NULL,
						       &fused_stats_reset_fops);
	fused_trace_dentry = debugfs_create_file("fused_mt_trace", 0444, NULL, NULL,
						 &fused_trace_fops);	fused_task = kthread_create(fused_worker, NULL, "plc_fused_worker");
	if (IS_ERR(fused_task))
		return PTR_ERR(fused_task);
	wake_up_process(fused_task);
#if FUSED_RUN_MAIN
	printk("PLCFusion: loaded generic host (run_main=1, entry=main)\n");
#else
	printk("PLCFusion: loaded generic host (run_main=0, entry=%s)\n",
	       STR(FUSED_ENTRY_SYMBOL));
#endif
	return 0;
}

static void __exit fused_host_exit(void)
{
	fused_request_stop();
	debugfs_remove(fused_stats_reset_dentry);
	fused_stats_reset_dentry = NULL;
	debugfs_remove(fused_trace_dentry);
	fused_trace_dentry = NULL;
	debugfs_remove(fused_stats_dentry);
	fused_stats_dentry = NULL;

	if (fused_task) {
		wait_for_completion_timeout(&fused_done, msecs_to_jiffies(15000));
		fused_task = NULL;
	}
	printk("PLCFusion: unloaded generic host\n");
}

module_init(fused_host_init);
module_exit(fused_host_exit);
MODULE_LICENSE("GPL");
MODULE_DESCRIPTION("PLCFusion generic fused host");
