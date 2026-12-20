// SPDX-License-Identifier: GPL-2.0
#include <linux/module.h>
#include <linux/hrtimer.h>
#include <linux/miscdevice.h>
#include <linux/mm.h>
#include <linux/fs.h>
#include <linux/interrupt.h>
#include <linux/mutex.h>
#include <linux/sched.h>
#include <linux/wait.h>
#include "host_abi.h"
static struct page *page;
static struct bus *s;
static struct hrtimer timer;
static DECLARE_WAIT_QUEUE_HEAD(waitq);
static DEFINE_MUTEX(start_lock);
static atomic_t owned=ATOMIC_INIT(0), reader=ATOMIC_INIT(0);
static unsigned step, ready, taken, limit, mode;
static bool started;
static int failed;
static u64 due;
static enum hrtimer_restart tick(struct hrtimer *t)
{
    u64 now=ktime_get_ns();
    int error = 0;
    if (unlikely(!in_hardirq() || smp_processor_id()!=ROSACE_CPU))
        error = -EXDEV;
    else if (unlikely(smp_load_acquire(&s->done)!=step))
        error = -ETIME;
    else if (unlikely(now>=due+PERIOD))
        error = -ETIMEDOUT;
    if (error) {
        WRITE_ONCE(failed,error);
        wake_up_interruptible(&waitq);
        return HRTIMER_NORESTART;
    }
    s->deadline=due;
    s->entered=now;
    if (mode>=3) {
        s->start=ktime_get_ns();
        if (step) publish(s,step,mode==4);
        barrier();
        s->write_end=ktime_get_ns();
        capture(s,step,mode==4);
        barrier();
        s->read_end=ktime_get_ns();
    }
    ++step;
    smp_store_release(&ready,step);
    wake_up_interruptible(&waitq);
    if (step==limit) return HRTIMER_NORESTART;
    due+=PERIOD;
    hrtimer_set_expires(t,ns_to_ktime(due));
    return HRTIMER_RESTART;
}
static int begin(struct inode *i,struct file *f)
{
    if (atomic_cmpxchg(&owned,0,1)) return -EBUSY;
    memset(s,0,sizeof(*s));
    ready=step=taken=failed=limit=0;
    WRITE_ONCE(started,false);
    return 0;
}
static int finish(struct inode *i,struct file *f)
{
    hrtimer_cancel(&timer);
    atomic_set_release(&owned,0);
    return 0;
}
static int map_bus(struct file *f,struct vm_area_struct *v)
{
    if (v->vm_end-v->vm_start!=PAGE_SIZE || v->vm_pgoff || !(v->vm_flags&VM_SHARED)) return -EINVAL;
    v->vm_flags|=VM_DONTDUMP|VM_DONTEXPAND|VM_DONTCOPY;
    return vm_insert_page(v,v->vm_start,page);
}
static long control(struct file *f, unsigned int cmd, unsigned long arg)
{
    void __user *data = (void __user *)arg;
    struct kf_rosace_start request;
    int err;

    if (cmd == KF_ROSACE_GET_INFO) {
        const struct kf_rosace_info info = {
            .abi = kf_rosace_local_abi, .map_bytes = PAGE_SIZE, .cpu = ROSACE_CPU,
            .batch_ns = PERIOD, .max_cycles = ROSACE_MAX_CYCLES,
            .mode_count = ROSACE_MODE_COUNT,
        };
        return copy_to_user(data, &info, sizeof(info)) ? -EFAULT : 0;
    }
    if (cmd != KF_ROSACE_START)
        return -ENOTTY;
    if (copy_from_user(&request, data, sizeof(request)))
        return -EFAULT;
    if (memcmp(&request.abi, &kf_rosace_local_abi, sizeof(request.abi)))
        return -EPROTO;
    if (request.mode >= ROSACE_MODE_COUNT || !request.cycles ||
        request.cycles > ROSACE_MAX_CYCLES ||
        request.cycles % ROSACE_HYPERPERIOD_CYCLES)
        return -EINVAL;

    err = mutex_lock_interruptible(&start_lock);
    if (err)
        return err;
    if (READ_ONCE(started)) {
        err = -EBUSY;
        goto out_unlock;
    }
    migrate_disable();
    if (smp_processor_id() != ROSACE_CPU) {
        err = -EXDEV;
    } else {
        mode = request.mode;
        limit = request.cycles + 1; /* Include the final publication boundary. */
        WRITE_ONCE(s->done, 0);
        due = ktime_get_ns() + 50000000ULL;
        hrtimer_start(&timer, ns_to_ktime(due), HRTIMER_MODE_ABS_PINNED_HARD);
        smp_store_release(&started, true);
    }
    migrate_enable();
out_unlock:
    mutex_unlock(&start_lock);
    return err;
}

static ssize_t next_step(struct file *f,char __user *p,size_t len,loff_t *o)
{
    int err;
    if (!smp_load_acquire(&started)) return -EPIPE;
    if (len!=sizeof(taken) || atomic_cmpxchg(&reader,0,1)) return -EINVAL;
    if (taken==limit) {err=0; goto out;}
    err=wait_event_interruptible(waitq,READ_ONCE(failed) || smp_load_acquire(&ready)>taken);
    if (!err) {
        err=READ_ONCE(failed);
        if (!err) {
            if (copy_to_user(p,&taken,4)) err=-EFAULT;
            else {taken++; err=4;}
        }
    }
out:
    atomic_set(&reader,0);
    return err;
}
static const struct file_operations ops={
 .owner=THIS_MODULE,.open=begin,.release=finish,.mmap=map_bus,.read=next_step,
 .unlocked_ioctl=control,.llseek=no_llseek
};
static struct miscdevice device={.minor=MISC_DYNAMIC_MINOR,.name="kf_rosace",.fops=&ops,.mode=0600};
static int __init boot(void)
{
    int r;
    BUILD_BUG_ON(sizeof(*s)>PAGE_SIZE);
    page=alloc_page(GFP_KERNEL|__GFP_ZERO);
    if (!page) return -ENOMEM;
    s=page_address(page);
    hrtimer_init(&timer,CLOCK_MONOTONIC,HRTIMER_MODE_ABS_PINNED_HARD);
    timer.function=tick;
    r=misc_register(&device);
    if (r) __free_page(page);
    return r;
}
static void __exit shutdown_rosace(void)
{
    misc_deregister(&device);
    hrtimer_cancel(&timer);
    __free_page(page);
}
module_init(boot);
module_exit(shutdown_rosace);
MODULE_LICENSE("GPL");

