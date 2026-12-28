# PREEMPT_RT 上的版本化 LET 编译

参见[相位感知响应时间分析与自适应提前量搜索](PHASE.md)。该选项默认关闭，候选程序只作校准。

使用实测反馈时，可加入 [鲁棒优化与同核响应时间分析](ROBUST.md)。通过 `--rt-model` 给出执行时间、优先级、期限及额外 CPU 预算，由 LLVM 在生成读写方案时一起检查。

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

不加选项时保留原策略。加 `--reuse-only` 只做版本分析和重复取样消除，对应提交 `6093250` 的 `--optimize`。当前的 `--optimize` 还会分配可共用的输入缓冲区，并在 `irq-budget` 下按整个任务图选择读写方式。

```bash
python3 kfusion/scripts/kfusion.py compile-let kfusion/examples/versioned_let/waters_chain.json \
  --arm irq-budget --optimize --out build/waters-reuse --emit-only
```

编译器逐个分析生产者和读者。若每个可能的发布点都恰好是该读者的释放点，计算函数可以直接读取当前可见缓冲区，省去单独的输入副本和版本号写入。若发布与释放错开，编译器只在两次读取之间可能出现发布时更新输入。首次发布前使用初始值，迟到时保留上一次成功发布的值。每个任务的计算、发布时刻和就绪检查均保留。

优化适用于现有单计算线程、批次内归还、只读内部输入的算术与扫描任务。外部适配器沿用原有逻辑。通道可设置 `"reuse": false` 来保留逐次取样，标记 `external`、`volatile` 或 `side_effects` 的通道也保留逐次取样。具有硬件副作用的设备访问须由其专用后端处理。

`versioned_contract.json` 的 `read_versions[].input_access` 标出直接读已发布版本（`visible`）、有可能更新时取样（`on_change`）或逐次取样（`capture`）。`version_reuse` 汇总一个超周期的逻辑读取次数和独立取样操作次数。该统计只计算边界交换，任务计算仍会读取数据。

## 缓冲区何时可以共用

生产者始终保留已发布数据和正在准备的数据，避免下一次写入破坏上一次有效结果。需要跨批次保存的输入也有自己的空间。只有每次释放都重新复制、在本批次内读完的内部输入才参与共享。

编译器按读者周期从短到长处理等长输入，用贪心图着色分配缓冲区。如果两个读者的相位差能被周期的最大公约数整除，它们就可能在同一批次读取，必须分开存放。例如周期均为 4 ms、相位分别为 0 和 2 ms 的两个读者永远错开，两个 16 字节的输入可以共用 16 字节，版本号仍分别记录。最终分配和节省的字节数写入 `snapshot_allocation`。该算法保证同时使用的输入互不覆盖，不保证内存占用全局最小。

## 按最大预计中断耗时选择读写方式

编译器统计一个超周期内每个时刻的发布和取样次数，计算整个回调的预计耗时。当前模型为每次交换计入相同的基本开销，复制还按长度计费。在此模型下，全部传递引用可以达到预计峰值的下界。随后用分支定界搜索，在不增大这个峰值、不突破内存和单次中断复制上限的前提下，尽量保留直接复制的通道。数量相同时优先选择占用空间较少的方案。搜索设有工作量上限，`selection.tie_break_complete` 为假时，次级目标可能还有改进空间。

在默认配置下，WATERS 三任务链的读者可以直接读已发布版本，无需额外共享输入副本。仅复用版本时，三个通道分别采用复制、引用、复制。完整优化改为三个通道都传引用，模型预计的最大耗时从 12.688 µs 变为 12.624 µs。该模型没有单独计入间接访问的缓存代价。实际回调耗时、最大读写抖动和其他线程唤醒延迟须在目标机上测量。

可运行 `python3 kfusion/backend/synthesis/check_versioned_codegen.py gcc`，逐批比较三种编译设置生成的 C 代码，覆盖五种读写模式、启动、迟到和错相释放。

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
