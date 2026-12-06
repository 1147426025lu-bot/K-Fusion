# W5 plc_multitask 测量汇总

- 批次(STAMP): mt_20261206_183903
- CSV 总行数: 12（本批 12，其它批次已排除）
- 计入统计: 12
- 排除烟测(duration_min=0): 0
- 统计量：报**中位数与极差**，不报均值——均值会被个别异常拍拉偏

## 主循环 1 ms 周期偏差 abs_max（µs）

| Baseline | Measure | n | 中位 | 极差(min–max) | cycles(中位) |
|----------|---------|---|------|----------------|--------------|
| fused | soak | 3 | 242.9 | 220.4–247.7 | 130007 |
| userspace | soak | 3 | 27.8 | 27.4–31.3 | 129998 |
| fused | stress | 3 | 245.2 | 244.4–247.7 | 130040 |
| userspace | stress | 3 | 40.3 | 38.7–55.3 | 129998 |

## 逐轮明细（abs_max，µs，按 run_idx 排序）

| Baseline | Measure | r1 | r2 | r3 |
|----------|---------|----|----|----|
| fused | soak | 220.4 | 242.9 | 247.7 |
| userspace | soak | 31.3 | 27.8 | 27.4 |
| fused | stress | 244.4 | 247.7 | 245.2 |
| userspace | stress | 55.3 | 38.7 | 40.3 |

## 说明

- **userspace**: gcc 原生二进制，同 CPU/优先级隔离（taskset + chrt FIFO99）
- **fused**: PLCFusion `.ko`，`MT_RUN_LOOPS=0` 由 duration 结束
- **soak/stress**: soak 走 L2（含断网），stress 走 L1 + hackbench(CPU0-2) 背景加压
- 构造效度：多 TU 控制负载，非 cyclictest micro-benchmark
