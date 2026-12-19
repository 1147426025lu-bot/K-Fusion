# TACLeBench 整数任务的 LET 读写实验

将五个 [TACLeBench](https://github.com/tacle/tacle-bench) 计算任务接入 K-Fusion 的多任务 LET 宿主。上游 C 文件保持原样，文件头保留各自的出处和许可。binarysearch 和 insertsort 源自 Sung-Soo Lim 的 SNU-RT Benchmark Suite。bitonic 源自 Chris Leger 的 MiBench 程序。生成器校验各文件的 Git blob 指纹。

| 任务 | 周期 / ms | 相位 / ms | 读取的上游数据 |
|---|---:|---:|---|
| binarysearch | 1 | 0 | bsort |
| cover | 5 | 0 | binarysearch |
| insertsort | 10 | 0 | cover |
| bitonic | 20 | 5 | insertsort |
| bsort | 500 | 0 | bitonic |

包装层在工作线程中用读到的上游数据选择查询、分支计数初值或排序数组的交换位置，执行上游算法，并核对结果。每拍发布由计算结果、输入和逻辑拍号生成的摘要。成功提交只修改该任务对应的共享单元。漏交保留旧值及版本号。算法运行与输出自检均在线程里执行。此前用户态实验也运行了浮点 fir2dim，本实验选取五个整数计算任务。

## 构建与测量

在 kfusion 目录下运行。脚本使用隔离的 CPU3 和性能调频策略，结束后恢复原策略。需要匹配运行内核的构建树、debugfs、sudo 加载模块权限，以及加压用的 rt-tests hackbench。请使用新的实验目录。

~~~bash
E=examples/taclebench_mt_irq
D=$(mktemp -d)
python3 backend/synthesis/mt_irq_tacle.py "$E/sources" "$D/build"
make -C "/lib/modules/$(uname -r)/build" M="$D/build" -j3 modules
bash scripts/run_mt_irq_tacle.sh "$D/build" "$D/measurement" >"$D/measurement.log" 2>&1
python3 scripts/check_mt_irq_tacle.py "$D/measurement"
~~~

## 指标及对照

同一模块用 irq_io=0 在实时线程读写，或用 irq_io=1 在硬中断直接读写。两组采用同一绝对时隙表、数据依赖、FIFO 50 工作线程和计算代码。每个场景按交替顺序运行六轮，每组每轮 10 秒。加压负载固定在同一核。

每批最大偏差按 |实际取样时刻 − 计划时刻| 计算。读目标为释放点，截止于 60 µs。写目标为释放后 50 µs，窗口为 5–60 µs。最大写偏差统计已成功提交的批次。写超窗按模块的时间窗计数，包含已过截止点且遭遇漏交的提交检查时隙。漏交单列。check_mt_irq_tacle.py 会逐拍校验时隙、执行上下文、摘要、每个共享值的版本，以及漏交时的保留行为。

每条二进制轨迹是小端 <QQ5q5I4B 格式，依次记录计划时刻、完成时刻、五个共享值、五个版本号、任务编号、写标志、硬中断标志和提交状态。六轮合计每场景每组有 81,120 批读和 81,120 个提交时隙。
