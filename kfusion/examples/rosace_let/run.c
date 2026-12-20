#define _GNU_SOURCE
#include <stdio.h>
#include <stdlib.h>
#include <stdint.h>
#include <fcntl.h>
#include <errno.h>
#include <limits.h>
#include <unistd.h>
#include <pthread.h>
#include <sched.h>
#include <semaphore.h>
#include <time.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/ioctl.h>
#include <sys/resource.h>
#include "host_abi.h"
#include "trace_abi.h"
static struct record *trace;
static struct bus *b;
static sem_t released;
static int fd,policy,offline;
static unsigned count;
static unsigned service_failed_at = UINT_MAX;
static int service_error;
static void check(int ok,const char *why) {
    if (!ok) {perror(why); exit(1);}
}
static __u64 stamp(void){
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC,&ts);
    return ts.tv_sec*1000000000ULL+ts.tv_nsec;
}
struct task_timing {
    const char *name;
    unsigned period_ticks;
    __u64 deadline_ns;
};
#include "jobs.c.inc"

struct task_trace { __u64 finished_at[ROSACE_TASKS]; };
struct task_counts {
    unsigned jobs, logical_misses, publication_unobserved;
    __u64 max_finish_delay_ns, max_lateness_ns;
};

/* Aggregate after leaving real-time execution, using nominal release times.
 * A missing publication boundary after a batch abort is reported separately. */
static void write_task_stats(const char *trace_path,const struct task_trace *times,
                             unsigned records){
    const char suffix[]=".tasks.csv";
    const size_t pathlen=strlen(trace_path)+sizeof(suffix);
    char *path=malloc(pathlen);
    check(path!=NULL,"task statistics path");
    snprintf(path,pathlen,"%s%s",trace_path,suffix);
    FILE *out=fopen(path,"w");
    check(out!=NULL,"task statistics output");
    fputs("task,period_ns,deadline_ns,jobs,logical_misses,publication_unobserved,max_finish_delay_ns,max_lateness_ns\n",out);
    for (unsigned j=0;j<ROSACE_TASKS;j++){
        const struct task_timing *timing=&task_timing[j];
        struct task_counts counts={0};
        for (unsigned n=0;n<records && n<count;n+=timing->period_ticks){
            __u64 delay=times[n].finished_at[j]-trace[n].due;
            counts.jobs++;
            if (n+timing->period_ticks>=records) counts.publication_unobserved++;
            if (delay>counts.max_finish_delay_ns) counts.max_finish_delay_ns=delay;
            if (delay>timing->deadline_ns){
                __u64 late=delay-timing->deadline_ns;
                counts.logical_misses++;
                if (late>counts.max_lateness_ns) counts.max_lateness_ns=late;
            }
        }
        int rc=fprintf(out,"%s,%llu,%llu,%u,%u,%u,%llu,%llu\n",
                       timing->name,timing->period_ticks*PERIOD,timing->deadline_ns,counts.jobs,
                       counts.logical_misses,counts.publication_unobserved,
                       counts.max_finish_delay_ns,counts.max_lateness_ns);
        check(rc>=0,"task statistics write");
    }
    check(!fclose(out),"task statistics close");
    free(path);
}

static int realtime(int priority){
    struct sched_param param={.sched_priority=priority};
    return sched_setscheduler(0,SCHED_FIFO,&param);
}
static int io(unsigned n) {
    unsigned id;
    if (!offline) {
        ssize_t rc;
        do {
            rc=read(fd,&id,sizeof(id));
        } while (rc<0 && errno==EINTR);
        if (rc<0) return errno;
        if (rc!=sizeof(id) || id!=n) return EPROTO;
        if (policy>=3) return 0;
    }
    int ref=policy==2 || policy==4;
    b->start=stamp();
    if (n) publish(b,n,ref);
    __asm__ volatile("" ::: "memory");
    b->write_end=stamp();
    capture(b,n,ref);
    __asm__ volatile("" ::: "memory");
    b->read_end=stamp();
    return 0;
}
static void *service(void *arg){
    int error=realtime(90) ? errno : 0;
    for (unsigned n=0;n<=count;n++) {
        if (!error) error=io(n);
        if (error) {
            service_error=error;
            __atomic_store_n(&service_failed_at,n,__ATOMIC_RELEASE);
        }
        check(!sem_post(&released),"post");
        if (error) break;
    }
    return NULL;
}
static int wait_for_service(unsigned n){
    int rc;
    do {
        rc=sem_wait(&released);
    } while (rc<0 && errno==EINTR);
    if (rc<0) return errno;
    /* A failure at n+1 must not invalidate a queued success at n. */
    if (__atomic_load_n(&service_failed_at,__ATOMIC_ACQUIRE)==n)
        return service_error;
    return 0;
}
static const char *boundary_failure(int error){
    switch (error) {
    case ETIME: return "prior_batch_unfinished";
    case ETIMEDOUT: return "timer_late";
    case EXDEV: return "unexpected_irq_context";
    case EPROTO: return "unexpected_boundary";
    default: return "boundary_error";
    }
}
int main(int argc,char **argv){
    if (argc!=5) return 1;
    policy=atoi(argv[1]); count=atoi(argv[2]); offline=atoi(argv[3]);
    if (policy<0 || policy>=ROSACE_MODE_COUNT || !count || count>ROSACE_MAX_CYCLES ||
        count%ROSACE_HYPERPERIOD_CYCLES) return 1;
    int separate=!offline && (policy==1 || policy==2);
    pthread_t svc;
    cpu_set_t mask;
    CPU_ZERO(&mask);CPU_SET(ROSACE_CPU,&mask);
    check(!sched_setaffinity(0,sizeof(mask),&mask),"affinity");
    trace=malloc((count+1)*sizeof(*trace));
    check(trace!=NULL,"alloc");
    memset(trace,0,(count+1)*sizeof(*trace));
    struct task_trace *task_trace=NULL;
    if (!offline) {
        task_trace=calloc(count,sizeof(*task_trace));
        check(task_trace!=NULL,"task trace alloc");
        /* Touch each page before entering FIFO, just like the batch trace. */
        for (unsigned n=0;n<count;n++)
            *(volatile __u64 *)&task_trace[n].finished_at[0]=0;
    }
    size_t map_bytes=0;
    if (offline) {
        b=calloc(1,sizeof(*b));
        check(b!=NULL,"offline bus allocation");
    }
    else {
        struct kf_rosace_info info;
        long page_size=sysconf(_SC_PAGESIZE);
        fd=open("/dev/kf_rosace",O_RDWR);
        check(fd>=0,"device");
        check(ioctl(fd,KF_ROSACE_GET_INFO,&info)==0,"ROSACE GET_INFO");
        if (memcmp(&info.abi,&kf_rosace_local_abi,sizeof(info.abi)) ||
            page_size<=0 || info.map_bytes!=(size_t)page_size || info.map_bytes<sizeof(*b) ||
            info.cpu!=ROSACE_CPU || info.batch_ns!=PERIOD ||
            info.max_cycles!=ROSACE_MAX_CYCLES || info.mode_count!=ROSACE_MODE_COUNT) {
            fprintf(stderr,"ROSACE host ABI, plan, layout or platform mismatch\n");
            close(fd);
            return 1;
        }
        map_bytes=info.map_bytes;
        b=mmap(NULL,map_bytes,PROT_READ|PROT_WRITE,MAP_SHARED,fd,0);
        check(b!=MAP_FAILED,"mmap");
    }
    initial(b);
    check(!sem_init(&released,0,0),"sem_init");
    if (!offline) {
        struct kf_rosace_start request={.abi=kf_rosace_local_abi,.mode=policy,.cycles=count};
        check(!mlockall(MCL_CURRENT|MCL_FUTURE),"mlockall");
        check(!realtime(50),"FIFO");
        check(ioctl(fd,KF_ROSACE_START,&request)==0,"ROSACE START");
    }
    struct rusage before,after;
    getrusage(RUSAGE_SELF,&before);
    if (separate) check(!pthread_create(&svc,NULL,service,NULL),"thread");
    unsigned records=0, failure_boundary=0;
    int status=0, error=0;
    const char *reason=NULL;
    for (unsigned n=0;n<=count;n++){
        error=separate ? wait_for_service(n) : io(n);
        if (error) {
            reason=boundary_failure(error);
            status=2;
            failure_boundary=n;
            break;
        }
        struct record *r=trace+n;
        r->due=b->deadline;r->irq=b->entered;r->begin=b->start;
        r->pub=b->write_end;r->cap=b->read_end;
        for (int j=0;j<17;j++) r->values[j]=b->slot[j][b->live[j]];
        if (n<count)
            compute(b,n,policy==2 || policy==4,task_trace ? task_trace[n].finished_at : NULL);
        r->finish=stamp();
        records++;
        if (!offline && n<count && r->finish>=r->due+PERIOD){
            reason="batch_late";
            status=3;
            failure_boundary=n;
            break;
        }
        __atomic_store_n(&b->done,n+1,__ATOMIC_RELEASE);
    }
    if (!offline){
        struct sched_param zero={0};
        sched_setscheduler(0,SCHED_OTHER,&zero);
        if (separate) {
            if (status) pthread_cancel(svc);
            pthread_join(svc,NULL);
        }
        munmap(b,map_bytes);close(fd);
    }
    getrusage(RUSAGE_SELF,&after);
    /* Write only after stopping real-time execution. Include the failed batch
     * when its timestamps were collected, and never pad the unwritten suffix. */
    FILE *out=fopen(argv[4],"wb");
    check(out!=NULL,"output");
    check(fwrite(trace,sizeof(*trace),records,out)==records,"write");
    check(!fclose(out),"close");
    if (status)
        fprintf(stderr,"run_status=failed reason=%s boundary=%u records=%u errno=%d\n",
                reason,failure_boundary,records,error);
    if (task_trace) {
        write_task_stats(argv[4],task_trace,records);
        free(task_trace);
    }
    long cpu=(after.ru_utime.tv_sec-before.ru_utime.tv_sec+after.ru_stime.tv_sec-before.ru_stime.tv_sec)*1000000L
        +after.ru_utime.tv_usec-before.ru_utime.tv_usec+after.ru_stime.tv_usec-before.ru_stime.tv_usec;
    fprintf(stderr,"%s ticks=%u cpu_us=%ld rss_kb=%ld bus_bytes=%zu record_bytes=%zu\n",
            argv[4],count,cpu,after.ru_maxrss,sizeof(*b),sizeof(*trace));
    return status;
}

