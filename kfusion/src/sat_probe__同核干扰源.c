// sat_probe__同核干扰源.c — 可调 D-cache 工作集的 cpu 忙循环
//
// 为什么需要它：saturate 档证明"同核 CFS 满载会让四臂一致慢 20–30%"，
// 但两个候选机制没分开：
//   ① 同核 L1/L2 **私有**缓存被污染（Cortex-A72：L1D 32K / L2 1M，每核独占）
//   ② 同核 tick 中断 / IPI / 流水线与执行端口共享
// stress-ng --cpu 同时具备两者（工作集会扫、也产生 tick），无法区分。
//
// 本探针把"工作集大小"做成唯一自变量，其余保持一致（同样 100% 占用 cpu3、
// 同样是 CFS nice 0、同样不睡眠）：
//   kb=0   纯寄存器循环，不碰 D-cache（但仍有 tick 中断、仍占流水线）
//   kb=32  L1D 满载（32 KiB，逐 64B 行读改写）
//   kb=512 L2 内（512 KiB）
//   kb=8192 超出 L2（8 MiB，必然走 DRAM）
//
// 判读：
//   reg 档就劣化        → 中断/流水线共享是主因，缓存不是
//   reg 不动、32K 才劣化 → L1D 污染是主因
//   只有 8M 才劣化      → 需要走 DRAM 才伤，与被测路径的本地缓存无关
//
// 用法：taskset -c 3 ./sat_probe <workset_kb> <seconds>
#include <stdio.h>
#include <stdlib.h>
#include <stdint.h>
#include <time.h>

static inline uint64_t now_ns(void)
{
	struct timespec t;
	clock_gettime(CLOCK_MONOTONIC, &t);
	return (uint64_t)t.tv_sec * 1000000000ull + (uint64_t)t.tv_nsec;
}

int main(int argc, char **argv)
{
	size_t kb = argc > 1 ? (size_t)strtoul(argv[1], NULL, 10) : 0;
	double sec = argc > 2 ? atof(argv[2]) : 60.0;
	uint64_t stop = now_ns() + (uint64_t)(sec * 1e9);
	volatile uint64_t acc = 0;

	if (kb == 0) {
		/* 纯寄存器：串行依赖的 64 位乘加链，工作集只有几个寄存器。
		 * 每 4096 次迭代看一次时钟（vDSO），开销 < 0.5%。 */
		uint64_t a = 1, b = 2, c = 3;
		while (now_ns() < stop) {
			for (int i = 0; i < 4096; i++) {
				a = a * 6364136223846793005ull + 1442695040888963407ull;
				b ^= a >> 17;
				c += b ^ (a << 7);
			}
			acc += a ^ b ^ c;
		}
	} else {
		size_t bytes = kb * 1024;
		size_t n = bytes / sizeof(uint64_t);
		uint64_t *buf = aligned_alloc(64, (n * sizeof(uint64_t) + 63) & ~(size_t)63);
		if (!buf) {
			perror("aligned_alloc");
			return 1;
		}
		for (size_t i = 0; i < n; i++)
			buf[i] = i;

		/* stride 8 个 uint64 = 64B，每次踩一个新 cache line；
		 * 读-改-写使该行从 Shared/Invalid 变成 Modified（写回压力）。 */
		size_t stride = 8, idx = 0;
		uint64_t s = 0;
		while (now_ns() < stop) {
			for (int k = 0; k < 1024; k++) {
				idx += stride;
				if (idx >= n)
					idx -= n;
				buf[idx] = buf[idx] + 1;
				s += buf[idx];
			}
			acc += s;
		}
		free(buf);
	}
	return (int)(acc & 1);
}
