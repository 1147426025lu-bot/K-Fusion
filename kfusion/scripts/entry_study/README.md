# LET 对照实验的执行与验收

比较对象为同一优化编译器生成的三个策略。baseline 已启用版本分析和硬中断读写，guard80 固定提前 80 µs 唤醒，auto 采用基于短测的 LLVM 联合求解。相同程序仍单独运行，并记录可执行文件与内核模块的摘要。相同二进制之间的差异用于观察重复运行的波动。

## 实验设计

- 固定计算代码、逻辑时间、CPU 3、FIFO 50、性能模式、20 µs 中断预算、60 µs 观测窗。FIFO 95 的独立探测线程每 997 µs 唤醒。
- single 为 2 ms 单任务扫描。waters_chain 为 100/10/2 ms 三任务。shared4 为 shared_feedback 等比例放大四倍的派生任务图，批次 4 ms，周期 24/8/12/24 ms，后三个任务相位与 LET 均为 4 ms。这样 80 µs 在全部配置下都满足等待不超过周期 5% 的限制。四任务具有空闲批次，另行报告只包含有效逻辑读写事件的统计。
- ipc 同核运行 hackbench 线程通信，cpu 同核运行 stress-ng 定量整数计算。每个任务图在两个环境中分别校准 0、32、56、80 µs 各 24 秒。自动策略只看本条件校准结果。等待上限 80 µs。
- 每种条件每种策略各运行一次 600 秒，六种排列各用一次，消除整个矩阵中位置次数的差异。不能消除单个条件内随机波动。针对决定是否部署的异常情况另做换序复测。实验失败保留现场。长测不能作为自身的校准输入。
- 复算每批最晚读写时间偏差及同任务同方向峰峰值，分开报告入口延迟、回调、超窗、逐任务漏交、数据摘要、探测线程延迟与运行成本。进程 CPU 为运行阶段 getrusage 统计的用户态加内核态时间除以配置运行时长，按单核计。回调耗时另计，避免重复相加。压力任务完成次数只在同一环境内比较。

## 筛查标准

以下为实验筛查条件，无行业标准或硬实时保证的含义。优先保留完整数据和反例。相对原方案检查自动组。

1. 不接受错误版本、漏交、遗漏提交或探测线程漏期。新增超窗及回调超预算必须单列调查。热降频导致该轮不能用于校准。
2. CPU 增幅以提前量除以批次周期再加 0.5 个百分点为筛查线。压力完成次数减少超过 5%，或探测线程最大延迟同时增加超过 10% 和 10 µs 时，触发换序复核。若额外消耗没有伴随时间改善，则倾向于停用或缩小提前量。
3. 同时看读写各自峰值和同一任务峰峰抖动，对照组相同程序出现的波动只反映重复运行差异。跨任务图不得以一次极端值代表所有条件。单次变差不能直接证明不可控。
4. 保留独立真实应用验证。若有可接受的改善，采用 ROSACE 600 秒 LevelChange 场景，复核 17 路输出和 ONERA 判据。不同平台只比较相同定义的数据，文献中的平均通信开销不作为最大抖动的对照。

## 运行文件

pilot.sh 和 long.sh 是本次树莓派工作区使用的编排记录。将实验脚本复制到隔离的空临时目录，目录内 guard-phase 为干净的 432d01c 检出，phase-cmake 为对应的 LLVM 插件构建目录，victim 为同版 scripts/versioned_victim.c 构建的探测程序，let_feedback.py 用本次带三组校验的版本。执行 bash pilot.sh 后执行 bash long.sh。准备板上 CPU 3 隔离、对应内核头、sudo、hackbench、stress-ng、vcgencmd 和用户目录下的 kfusion_results 锁目录。实验会临时设置 performance 和加载 kf_rosace，退出时恢复。

用当前的 scripts/kfusion.py replay-joint --data 目录 --out 新目录 可单独复算每一个 train-* 或 test-* 目录。训练目录生成反馈，带 auto 的验证目录只输出结果。

## 新版响应时间分析的独立验证

编译方法及限制见[算法说明](../../examples/versioned_let/ROBUST.md)。rt-build.sh、rt-live.sh 为树莓派专项验证的编排记录，要求原队列已成功结束、CPU 3 空闲、临时目录中已有旧代码、本次 Git 包、校准反馈和仪器源码。两项验证均在隔离目录内进行。复算无需加载模块。

在 kfusion 目录中，将 D 设为原始数据包内的 rt-版本号 目录，OUT 设为新的输出目录。HiGHS 校验使用带 milp 的 SciPy。其余复算只依赖 Python 标准库。

```sh
mkdir -p "$OUT"
python3 scripts/entry_study/verify_milp.py "$D/rt_cases.json" > "$OUT/highs.json"
python3 scripts/kfusion.py replay-joint --data "$D/study" --out "$OUT/replay"
python3 scripts/entry_study/monitor.py "$D/study" > "$OUT/monitor.csv"
```

monitor.py 读取板端 replay 表。独立复算后应核对 replay 中的 per_trial、by_task、event_timing、peak_breakdown、across_rounds 五张表及 raw.sha256 与板端一致。低优先级探针另外核验压缩包摘要、全部时间戳、覆盖区间，每千次抽核一次算术结果。数据仅统计标称释放点在第一批次和最终发布之间的样本。低优先级最长响应区间分别与计划等待、实测内核回调、回调结束至计算完成三个区间取交集。时间重叠只给出定位线索，不能直接推断占核或阻塞时长。
