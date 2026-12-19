// SPDX-License-Identifier: GPL-2.0
/* One pinned timer and one compute thread. Only the I/O owner ever accesses
 * bus[]. In IRQ mode the worker touches only its private per-release frames.
 * In thread mode the timer only advances the event counter and wakes it. */
#include <linux/module.h>
#include <linux/hrtimer.h>
#include <linux/kthread.h>
#include <linux/sched.h>
#include <linux/hardirq.h>
#include <linux/debugfs.h>
#include <linux/seq_file.h>
#include <linux/slab.h>
#include <linux/vmalloc.h>
#include <linux/completion.h>
#include <linux/cpu.h>
#include "layout.h"

static int cpu = 3;
static bool irq_io = true;
static unsigned int repeats = 4;
module_param(cpu, int, 0444);
module_param(irq_io, bool, 0444);
module_param(repeats, uint, 0444);

struct frame {
    s64 input[NCELLS], output[NCELLS];
    u64 release, ready_at;
    u32 valid;
};
struct cell { s64 value; u32 version; };
static struct cell bus[NCELLS];
static struct frame *active_frame;
static u64 epoch;

#ifndef MT_TACLE_PROFILE
static unsigned long g_mt_tick, g_mt_task_runs, g_alarm_edges;
static unsigned long ticks;
static char last_log[160];

typedef s64 plc_fix32_t;
static inline s64 plc_fix_mul_i64(s64 a, s64 b, unsigned int bits)
{
    return (s64)(((__int128)a * b) >> bits);
}
static inline int plc_fix32_cmp(s64 a, s64 b) { return (a > b) - (a < b); }
static inline int plc_fix32_to_int(s64 x) { return x >> 32; }
static inline s64 tick_drift(unsigned long tick)
{
    /* Match the source's (s64)(x * 2^32 + 0.5), including negative x. */
    s64 x = (int)(tick % 5) - 2;
    return x * 4294967296LL + (x < 0);
}
static void supervisor(void) { g_mt_tick = ticks++; }
#define log_line(...) scnprintf(last_log, sizeof(last_log), __VA_ARGS__)
#endif
#define MT_CELL_READ(id, name, dest) ((dest) = active_frame->input[id])
#define MT_CELL_PUBLISH(id, val) do { \
    active_frame->output[id] = (val); \
    active_frame->valid |= BIT(id); \
} while (0)
#include "compute.h"

struct task_def {
    const char *name;
    void (*run)(void);
    u8 reads, writes, prio;
    u32 read_end, write_min, write_end, budget;
};
struct timer_slot { u32 offset; u8 releases, commits; };
#include "schedule.h"
#define TASKS ARRAY_SIZE(defs)
#define SLOTS ARRAY_SIZE(slots)

enum phase { FREE, QUEUED, RUNNING, READY, EXPIRED };
struct mailbox {
    struct frame bank[2];
    unsigned int index;
    atomic_t phase;
    u32 runs, over;
#ifdef MT_TACLE_PROFILE
    u64 max_compute_ns;
#endif
};
static struct mailbox box[TASKS];
struct sample {
    u64 target, done;
    s64 values[NCELLS];
    u32 versions[NCELLS];
    u8 task, write, hard, ok;
};
static struct sample *samples;
static unsigned int nsamples, capacity, misses, dropped, windows, wrong_cpu;
static unsigned int late_ready;
static u64 max_ready_late_ns;
static unsigned int total, fired, processed;
static bool stopped, finished, aborted;
static struct task_struct *worker;
static struct hrtimer timer;
static struct dentry *dir;
static DECLARE_COMPLETION(started);
static u64 target_ns(unsigned int n)
{
    return epoch + ((u64)(n / SLOTS) * HYPER_US + slots[n % SLOTS].offset) * 1000;
}

/* Called only by the bus owner. Stamp before writing the trace itself. */
static void record(unsigned int j, bool write, u64 target, bool ok)
{
    u64 done = ktime_get_ns();
    const struct task_def *d = &defs[j];
    struct sample *s;
    unsigned int i;
    u64 release = write ? target - COMMIT_US * 1000ULL : target;

    if (unlikely(nsamples >= capacity)) {
        dropped++;
        return;
    }
    s = &samples[nsamples++];
    s->task = j;
    s->write = write;
    s->target = target;
    s->done = done;
    s->hard = !!in_hardirq();
    s->ok = ok;
    if (done > release + (u64)(write ? d->write_end : d->read_end) * 1000 ||
        (write && done < release + (u64)d->write_min * 1000))
        windows++;
    for (i = 0; i < NCELLS; i++) {
        s->versions[i] = bus[i].version;
        s->values[i] = bus[i].value;
    }
}

static void release_job(unsigned int j, u64 at)
{
    struct mailbox *m = &box[j];
    struct frame *f;
    unsigned int i;

    if (unlikely(atomic_read_acquire(&m->phase) != FREE)) {
        dropped++;
        return;
    }
    m->index ^= 1;
    f = &m->bank[m->index];
    f->release = at;
    f->valid = 0;
    if (defs[j].reads) {
        for (i = 0; i < NCELLS; i++)
            if (defs[j].reads & BIT(i))
                f->input[i] = bus[i].value;
        record(j, false, at, true);
    }
    atomic_set_release(&m->phase, QUEUED);
}

static void commit_job(unsigned int j, u64 at)
{
    struct mailbox *m = &box[j];
    struct frame *f = &m->bank[m->index];
    int phase = atomic_read_acquire(&m->phase);
    unsigned int i;
    bool ready = phase == READY && f->release + COMMIT_US * 1000ULL == at;
    bool late = ready && f->ready_at > at;
    bool ok = ready && !late && f->valid == defs[j].writes;

    /* The scheduled commit remains the deadline even when service is delayed. */
    if (late) {
        late_ready++;
        max_ready_late_ns = max(max_ready_late_ns, f->ready_at - at);
    }

    if (ok) {
        for (i = 0; i < NCELLS; i++)
            if (f->valid & BIT(i)) {
                bus[i].value = f->output[i];
                bus[i].version++;
            }
    } else {
        /* Never let a late worker publish into a newer generation. */
        misses++;
    }
    if (phase == RUNNING)
        atomic_set_release(&m->phase, EXPIRED);
    else if (phase != EXPIRED)
        atomic_set_release(&m->phase, FREE);
    record(j, true, at, ok);
}

static void service_slot(unsigned int n)
{
    const struct timer_slot *slot = &slots[n % SLOTS];
    u64 at = target_ns(n);
    unsigned int i;

    if (unlikely(raw_smp_processor_id() != cpu))
        wrong_cpu++;
    /* All commits at a shared timestamp precede that timestamp's snapshots. */
    for (i = 0; i < TASKS; i++)
        if (slot->commits & BIT(i))
            commit_job(i, at);
    for (i = 0; i < TASKS; i++)
        if (slot->releases & BIT(i))
            release_job(i, at);
}

static enum hrtimer_restart tick(struct hrtimer *t)
{
    unsigned int n = READ_ONCE(fired);
    if (READ_ONCE(stopped) || n >= total)
        return HRTIMER_NORESTART;
    /* No unbounded catch-up inside a hard interrupt. */
    if (unlikely(ktime_get_ns() > target_ns(n) + 1000000ULL ||
                 raw_smp_processor_id() != cpu)) {
        WRITE_ONCE(aborted, true);
        wake_up_process(worker);
        return HRTIMER_NORESTART;
    }
    if (irq_io)
        service_slot(n);
    smp_store_release(&fired, n + 1);
    if (!irq_io || slots[n % SLOTS].releases || n + 1 == total)
        wake_up_process(worker);
    if (n + 1 == total)
        return HRTIMER_NORESTART;
    hrtimer_set_expires(t, ns_to_ktime(target_ns(n + 1)));
    return HRTIMER_RESTART;
}

static int next_job(void)
{
    int best = -1;
    unsigned int j;
    for (j = 0; j < TASKS; j++)
        if (atomic_read_acquire(&box[j].phase) == QUEUED &&
            (best < 0 || defs[j].prio > defs[best].prio))
            best = j;
    return best;
}

static void compute(unsigned int j)
{
    struct mailbox *m = &box[j];
#ifdef MT_TACLE_PROFILE
    u64 start, elapsed;
#endif
    if (atomic_cmpxchg(&m->phase, QUEUED, RUNNING) != QUEUED)
        return;
    active_frame = &m->bank[m->index];
#ifdef MT_TACLE_PROFILE
    start = ktime_get_ns();
#endif
    defs[j].run();
    /* Published together with the output bytes by the transition to READY. */
    active_frame->ready_at = ktime_get_ns();
    m->runs++;
#ifdef MT_TACLE_PROFILE
    elapsed = active_frame->ready_at - start;
    m->max_compute_ns = max(m->max_compute_ns, elapsed);
#else
    if (defs[j].run != supervisor && defs[j].run != task_watchdog_poll)
        g_mt_task_runs++;
#endif
    if (active_frame->ready_at > active_frame->release + (u64)defs[j].budget * 1000)
        m->over++;
    if (!defs[j].writes || atomic_cmpxchg(&m->phase, RUNNING, READY) != RUNNING)
        atomic_set_release(&m->phase, FREE);
}

static int work(void *unused)
{
    unsigned int seen = 0;
    int j;
    sched_set_fifo(current);
    epoch = ktime_get_ns() + 50000000ULL;
    hrtimer_start(&timer, ns_to_ktime(target_ns(0)), HRTIMER_MODE_ABS_PINNED_HARD);
    complete(&started);
    while (!kthread_should_stop()) {
        if (READ_ONCE(aborted))
            break;
        seen = smp_load_acquire(&fired);
        if (!irq_io && processed < seen) {
            service_slot(processed++);
            continue;
        }
        j = next_job();
        if (j >= 0) {
            compute(j);
            continue;
        }
        if (seen == total)
            break;
        set_current_state(TASK_INTERRUPTIBLE);
        if (seen == READ_ONCE(fired) && !READ_ONCE(aborted) && !kthread_should_stop())
            schedule();
        __set_current_state(TASK_RUNNING);
    }
    smp_store_release(&finished, true);
    /* Stay alive until cancellation and kthread_stop have synchronized. */
    for (;;) {
        set_current_state(TASK_INTERRUPTIBLE);
        if (kthread_should_stop())
            break;
        schedule();
    }
    __set_current_state(TASK_RUNNING);
    return 0;
}

static int report_show(struct seq_file *out, void *unused)
{
    unsigned int i;
    if (!smp_load_acquire(&finished)) {
        seq_puts(out, "running\n");
        return 0;
    }
    seq_printf(out, "irq=%d cpu=%d slots=%u/%u samples=%u/%u misses=%u dropped=%u windows=%u wrong_cpu=%u aborted=%d late_ready=%u max_ready_late_ns=%llu\n",
               irq_io, cpu, fired, total, nsamples, capacity, misses, dropped,
               windows, wrong_cpu, aborted, late_ready, max_ready_late_ns);
    for (i = 0; i < TASKS; i++) {
#ifdef MT_TACLE_PROFILE
        seq_printf(out, "%u %s runs=%u over=%u selftest=%u compute_max_ns=%llu\n",
                   i, defs[i].name, box[i].runs, box[i].over,
                   bench_errors[i], box[i].max_compute_ns);
#else
        seq_printf(out, "%u %s runs=%u over=%u\n", i, defs[i].name, box[i].runs, box[i].over);
#endif
    }
#ifndef MT_TACLE_PROFILE
    seq_printf(out, "alarm_edges=%lu last=%s\n", g_alarm_edges, last_log);
#endif
    return 0;
}
DEFINE_SHOW_ATTRIBUTE(report);

static ssize_t trace_read(struct file *file, char __user *dest, size_t size, loff_t *pos)
{
    if (!smp_load_acquire(&finished))
        return -EAGAIN;
    return simple_read_from_buffer(dest, size, pos, samples, nsamples * sizeof(*samples));
}
static const struct file_operations trace_ops = {
    .owner = THIS_MODULE, .read = trace_read, .llseek = default_llseek,
};

static int __init mt_init(void)
{
    int err = -ENOMEM;
    if (cpu < 0 || cpu >= nr_cpu_ids || !cpu_online(cpu) ||
        !repeats || repeats > 120000000U / HYPER_US)
        return -EINVAL;
#ifdef MT_TACLE_PROFILE
    BUILD_BUG_ON(sizeof(struct sample) != 80);
#else
    BUILD_BUG_ON(sizeof(struct sample) != 56);
    bus[g_fused_temp].value = 48LL << 32;
#endif
    capacity = IO_PER_HYPER * repeats;
    total = SLOTS * repeats;
    samples = vzalloc(array_size(capacity, sizeof(*samples)));
    if (!samples)
        return -ENOMEM;
    dir = debugfs_create_dir("kf_mt_irq", NULL);
    if (IS_ERR_OR_NULL(dir))
        goto free_data;
    if (IS_ERR_OR_NULL(debugfs_create_file("report", 0400, dir, NULL, &report_fops)) ||
        IS_ERR_OR_NULL(debugfs_create_file("trace", 0400, dir, NULL, &trace_ops)))
        goto remove_dir;
    hrtimer_init(&timer, CLOCK_MONOTONIC, HRTIMER_MODE_ABS_PINNED_HARD);
    timer.function = tick;
    worker = kthread_create(work, NULL, "kf_mt_compute");
    if (IS_ERR(worker)) {
        err = PTR_ERR(worker);
        goto remove_dir;
    }
    kthread_bind(worker, cpu);
    wake_up_process(worker);
    wait_for_completion(&started);
    return 0;
remove_dir:
    debugfs_remove_recursive(dir);
free_data:
    vfree(samples);
    return err;
}

static void __exit mt_exit(void)
{
    WRITE_ONCE(stopped, true);
    hrtimer_cancel(&timer);
    kthread_stop(worker);
    debugfs_remove_recursive(dir);
    vfree(samples);
}
module_init(mt_init);
module_exit(mt_exit);
MODULE_LICENSE("GPL");
MODULE_DESCRIPTION("Periodic snapshots and commits with paired execution modes");

