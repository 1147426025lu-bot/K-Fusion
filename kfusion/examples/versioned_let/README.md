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
