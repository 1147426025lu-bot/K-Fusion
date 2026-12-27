#define _GNU_SOURCE
#include <errno.h>
#include <sched.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/mman.h>
#include <time.h>

struct sample {
    uint64_t due_ns;
    uint64_t wake_ns;
#ifdef KF_RESPONSE_PROBE
    uint64_t finish_ns;
    uint64_t value;
#endif
};

static void fail(const char *message)
{
    perror(message);
    exit(1);
}

static uint64_t mono_ns(void)
{
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts))
        fail("clock_gettime");
    return (uint64_t)ts.tv_sec * 1000000000 + ts.tv_nsec;
}

int main(int argc, char **argv)
{
    if (argc != 7)
        return 2;
    int cpu = atoi(argv[1]);
    int priority = atoi(argv[2]);
    unsigned period_us = atoi(argv[3]);
    unsigned sample_count = atoi(argv[4]);
    if (cpu < 0 || cpu >= CPU_SETSIZE || priority < 1 || priority > 99 ||
        period_us < 100 || period_us > 1000000 || sample_count == 0 ||
        sample_count > 630000)
        return 2;
    struct sample *rows = calloc(sample_count, sizeof(*rows));
    if (!rows)
        fail("calloc");
    if (mlockall(MCL_CURRENT | MCL_FUTURE))
        fail("mlockall");
    for (unsigned i = 0; i < sample_count; i++)
        *(volatile uint64_t *)&rows[i].wake_ns = 0;

    /* Signal covering readiness before setting the affinity and FIFO policy. */
    FILE *ready = fopen(argv[6], "w");
    if (!ready || fclose(ready))
        fail("ready");
    cpu_set_t cpus;
    CPU_ZERO(&cpus);
    CPU_SET(cpu, &cpus);
    if (sched_setaffinity(0, sizeof(cpus), &cpus))
        fail("sched_setaffinity");
    struct sched_param param = { .sched_priority = priority };
    if (sched_setscheduler(0, SCHED_FIFO, &param))
        fail("sched_setscheduler");

    const uint64_t interval = 1000ULL * period_us;
    uint64_t due = mono_ns() + 20000000;
    for (unsigned i = 0; i < sample_count; i++, due += interval) {
        struct timespec target = { (time_t)(due / 1000000000), (long)(due % 1000000000) };
        int error;
        do {
            error = clock_nanosleep(CLOCK_MONOTONIC, TIMER_ABSTIME, &target, NULL);
        } while (error == EINTR);
        if (error) {
            errno = error;
            fail("clock_nanosleep");
        }
        rows[i].wake_ns = mono_ns();
        rows[i].due_ns = due;
#ifdef KF_RESPONSE_PROBE
        // Small deterministic, dependent arithmetic workload. Record both
        // dispatch delay and total response, including any preemption.
        uint64_t v = i + 1;
        for (int k = 0; k < 512; ++k) {
            v ^= v << 13;
            v ^= v >> 7;
            v ^= v << 17;
        }
        rows[i].value = v;
        __asm__ volatile("" ::: "memory");
        rows[i].finish_ns = mono_ns();
#endif
    }

    param.sched_priority = 0;
    if (sched_setscheduler(0, SCHED_OTHER, &param) || munlockall())
        fail("restore scheduling");
    FILE *out = fopen(argv[5], "wb");
    if (!out || fwrite(rows, sizeof(*rows), sample_count, out) != sample_count || fclose(out))
        fail("write trace");
    free(rows);
    return 0;
}
