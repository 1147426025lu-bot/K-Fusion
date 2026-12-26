# PREEMPT_RT 上的版本化 LET 编译

`kfusion.py compile-let` 接受周期任务和单写者数据标签。编译器输出 `versioned_contract.json`、用户任务代码、内核定时回调、宿主 ABI 和测量描述。通过 `--emit-only` 可在没有目标板内核头的主机上检查生成产物。

```bash
python3 kfusion/scripts/kfusion.py compile-let \
  kfusion/examples/versioned_let/waters_chain.json \
  --arm irq-budget --budget-ns 20000 --out build/versioned-waters --emit-only
python3 kfusion/scripts/kfusion.py compile-let \
  kfusion/examples/rosace_let/plan.json \
  --arm irq-budget --budget-ns 20000 --out build/versioned-rosace --emit-only
```

当前 Linux 宿主把任务绑定到同一核的单计算线程。每个消费者在确认该批次完成前释放输入槽，固定 4 槽对照和 2 槽版本分配均依赖这一约束。ROSACE 保留原始应用初始化和作业函数。单任务和任务链文件中的合成计算用于隔离读写机制。

比较模式为 `thread-copy`、`irq-copy`、`irq-ref-fixed`、`irq-ref-live`、`irq-budget`。在 `irq-budget` 模式，20 µs 是基于部署配置的编译准入估计，有独立的结构工作量和现场回调耗时记录。硬中断复制对照采用固定复制路径，以便观测超过准入估计的负载。统计的 60 µs 读写观测窗与估计预算分别记录。

## 复用同一版本的输入

在 `compile-let` 后加 `--optimize` 可启用跨任务输入复用。例如：

```bash
python3 kfusion/scripts/kfusion.py compile-let kfusion/examples/versioned_let/waters_chain.json \
  --arm irq-budget --optimize --out build/waters-reuse --emit-only
```

编译器逐个分析生产者和读者。若每个可能的发布点都恰好是该读者的释放点，计算函数可以直接读取当前可见缓冲区，省去单独的输入副本和版本号写入。若发布与释放错开，编译器只在两次读取之间可能出现发布时更新输入。首次发布前使用初始值，迟到时保留上一次成功发布的值。每个任务的计算、发布时刻和就绪检查均保留。

优化适用于现有单计算线程、批次内归还、只读内部输入的算术与扫描任务。外部适配器沿用原有逻辑。通道可设置 `"reuse": false` 来保留逐次取样，标记 `external`、`volatile` 或 `side_effects` 的通道也保留逐次取样。具有硬件副作用的设备访问须由其专用后端处理。

`versioned_contract.json` 的 `read_versions[].input_access` 标出直接读已发布版本（`visible`）、有可能更新时取样（`on_change`）或逐次取样（`capture`）。`version_reuse` 汇总一个超周期的逻辑读取次数和独立取样操作次数。该统计只计算边界交换，任务计算仍会读取数据。

在已设置 CPU3 隔离、内核头和 `sudo -n` 的树莓派上，可编译并运行配对实验。每个目录需在首次运行前创建。

```bash
mkdir -p build/ablation
taskset -c 0 bash kfusion/scripts/run_versioned_ablation.sh build build/ablation
taskset -c 0 bash kfusion/scripts/run_versioned_ablation.sh pilot build/ablation
taskset -c 0 bash kfusion/scripts/run_versioned_ablation.sh formal build/ablation
python3 kfusion/scripts/analyze_versioned_ablation.py build/ablation formal build/ablation/results

mkdir -p build/versioned-rosace-study
taskset -c 0 bash kfusion/scripts/run_versioned_ablation.sh build build/versioned-rosace-study rosace
taskset -c 0 bash kfusion/scripts/run_versioned_ablation.sh validation build/versioned-rosace-study rosace
python3 kfusion/scripts/analyze_versioned_ablation.py \
  build/versioned-rosace-study validation build/versioned-rosace-study/results
```
