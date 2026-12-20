/* Checks that incompatible clients cannot arm the ROSACE timer. */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <sched.h>
#include <stdio.h>
#include <string.h>
#include <sys/ioctl.h>
#include <unistd.h>
#include "host_abi.h"

static int rejects(int fd, const char *name, struct kf_rosace_start request, int reason)
{
    __u32 boundary;
    if (ioctl(fd, KF_ROSACE_START, &request) != -1 || errno != reason) {
        fprintf(stderr, "%s: unexpected START result\n", name);
        return 1;
    }
    if (read(fd, &boundary, sizeof(boundary)) != -1 || errno != EPIPE) {
        fprintf(stderr, "%s: the timer should remain stopped\n", name);
        return 1;
    }
    printf("%s: rejected with errno %d, read returns EPIPE\n", name, reason);
    return 0;
}

int main(void)
{
    struct kf_rosace_info info;
    const struct kf_rosace_start valid = {
        .abi = kf_rosace_local_abi, .mode = 0, .cycles = ROSACE_HYPERPERIOD_CYCLES,
    };
    struct kf_rosace_start bad = valid;
    cpu_set_t cpus;
    int fd, failed = 0;
    CPU_ZERO(&cpus);
    CPU_SET(ROSACE_CPU, &cpus);
    if (sched_setaffinity(0, sizeof(cpus), &cpus)) {
        perror("sched_setaffinity");
        return 1;
    }
    fd = open("/dev/kf_rosace", O_RDWR);
    if (fd < 0) {
        perror("open");
        return 1;
    }
    if (ioctl(fd, KF_ROSACE_GET_INFO, &info) ||
        memcmp(&info.abi, &valid.abi, sizeof(info.abi))) {
        fputs("GET_INFO did not return the expected identity\n", stderr);
        close(fd);
        return 1;
    }

    bad.abi.version++;
    failed |= rejects(fd, "version", bad, EPROTO);
    bad = valid;
    bad.abi.bus_bytes++;
    failed |= rejects(fd, "shared block size", bad, EPROTO);
    bad = valid;
    bad.abi.layout_sha256[0] ^= 1;
    failed |= rejects(fd, "shared layout", bad, EPROTO);
    bad = valid;
    bad.abi.plan_sha256[0] ^= 1;
    failed |= rejects(fd, "task plan", bad, EPROTO);
    bad = valid;
    bad.cycles = 0;
    failed |= rejects(fd, "cycle count", bad, EINVAL);
    bad = valid;
    bad.mode = ROSACE_MODE_COUNT;
    failed |= rejects(fd, "mode", bad, EINVAL);
    close(fd);
    return failed;
}
