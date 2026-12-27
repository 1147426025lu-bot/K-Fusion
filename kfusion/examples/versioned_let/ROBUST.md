# 面向 LET 时间偏差的鲁棒联合优化与响应时间分析

## 编译器入口

在 kfusion 目录运行下列命令。反馈来自独立校准的 replay-joint 结果，需有零提前量及至少一个非零提前量的 worker_guard_v4 样本。每组要用相同任务计划、计算和内核交换程序。模型使用纳秒和百万分比。示例成本仅用于研究和测试，部署时需用目标系统验证过的执行时间与干扰上界替换。

```sh
python3 scripts/kfusion.py compile-let examples/versioned_let/waters_chain.json \
  --optimize --guard-budget-ns 80000 --max-cycles 300000 \
  --feedback "$CALIBRATION/waters_chain.guard.json" \
  --rt-model examples/versioned_let/models/waters_rt_model.json --out "$NEW_BUILD"
```

驱动按任务名称检查模型、将整数和任务图编码进 IR。[LLVM New Pass Manager 插件](../../backend/pass/KFusionLETJointPass.cpp) 执行选择、计算响应时间并拒绝不可行候选。关闭 --rt-model 保留旧路径。该功能适用于 irq-budget 和单个 FIFO 50 工作线程。禁止同优先级、跨核迁移、任意截止期及未声明的任务时间。应用必须遵守现有单写者、读者只读、批次末归还的约定。

## 1. 时间偏差目标

给定程序布局 x，提前量 g，超周期时刻 p，方向 d，名义代价为 E(g,p) + C(x,p,d)。E 是规定时刻到交换开始的校准峰值。C 是编译器对开始交换到读或写结束的估计，包含相应的条件判断和操作。最小化所有 p、d 中最大的鲁棒代价。读写完成偏差是优化目标。另行统计同任务峰峰抖动作为评价指标。

按 [Bertsimas 和 Sim 的预算不确定性模型](https://www.mit.edu/~dbertsim/papers/melvyn/The-Price-Of-Robustness-OR52.pdf) 构造三个非负偏差分量。每一分量内部假设相关，共同消耗不确定性预算。

|分量|从候选代码推导|
|---|---|
|入口等待|这一提前量在各相位的 E 最大值减去当前相位 E，再加 entry_delta_ns，模拟最慢入口移到本批次|
|引用操作|该方向打点前的引用次数乘以 ref_delta_ns|
|数据复制|该方向打点前每次复制按 16 字节向上取整的单元数之和乘以 copy_delta_per_16_ns|

设三项从大到小为 u1、u2、u3，Γ = gamma_milli / 1000，取值 0 至 3。额外代价为最大的 ⌊Γ⌋ 项之和，再加下一项乘以小数部分，最终向上取整到 1 ns。Γ=1.5 表示最大分量全额计入，第二大计一半。每项约束分别评估。回调时间从入口开始，排除入口偏移，取预算修正后的静态耗时与同一提前量已测回调最大值中较大者，并单独执行硬中断预算检查。遗漏的系统干扰仍需体现在成本配置中。

搜索内将写阶段和读阶段暴露的操作数分别随分支增减。部分方案用未修正的最小操作代价作为下界，只有完整赋值才检查鲁棒代价和响应时间，避免用未定通道的开销误剪枝。对可行方案先比较鲁棒峰值，再按既有次级指标排序。search_complete 为假时只报告已找到的可行解。

## 2. 同核固定优先级响应时间

模型基于[固定优先级响应时间分析](https://www-users.york.ac.uk/~rd17/papers/ResponseTimeUpperBound3.0.pdf)与[单处理器可抢占忙窗口分析](https://github.com/brandenburg/response-time-analysis-rs/blob/master/src/fixed_priority/fully_preemptive.rs)的请求上界思想。这里只支持独立的固定优先级线程，截止期 D 不超过周期 T，计时从标称释放点开始。阻塞时间 B 由配置给出。工作线程内部是串行批次，不把每个 LET 函数误当成独立 FIFO 线程。

```text
w0 = Ci + Bi
w_next = Ci + Bi + sum_h ceil((w + Jh)/Th) Ch + I_LET(i,w)
Ri = Ji + w
```

h 只取更高优先级的外部线程。迭代到不动点，若已超过 D 或 4096 次内未收敛则拒绝。以相同的方法检查工作线程。工作线程自己的释放中断已经计入批次头部。较高优先级的外部线程只受 LET 硬中断和提前唤醒定时器服务影响，较低优先级线程还受工作线程计算与可抢占等待影响。

- 每个相位的头部成本为该相位鲁棒回调成本、worker_overhead_ns 和本批释放的函数的 task_wcet_ns 之和。调用方应覆盖观测、系统调用和线程切换成本。头部的响应时间必须在下一次预定提前唤醒前结束，即不超过批次周期减 g。所有逻辑截止点都按批次对齐。
- 对回调序列与头部序列分别构造循环请求上界。若窗口中可能有 n 次到达，分成完整超周期和余段。完整部分用真实总和，余段在所有起始相位上取最大连续和，允许绕回超周期起点。这样可保留版本复用与布局变化带来的相位差异。到达数用包含配置抖动的向上取整计算。
- 非零提前量额外计入一次周期性定时器服务 guard_irq_ns。低优先级线程还要承受每周期最多 g 的等待。额外处理器时间的准入约束为 (g + guard_irq_ns) / T ≤ extra_cpu_ppm / 10⁶。若启用提前唤醒还有其他增量开销，应一并计入服务预留量。零提前量不计额外定时器和等待。

## 3. 结果解释与边界

versioned_contract.json 的 guard_choice 保留校准筛查及名义偏差，rt_analysis 单列鲁棒读写估计、回调预算、批次响应、被保护线程响应和余量。rejected_evaluations 为候选求值次数，搜索可能多次访问同一决策。对于不满足约束的计划，编译器拒绝出码。原有内核绝对时刻、先发布再采样、代次及迟交检查没有变化。

参数是模型输入，单机实验无法证明 Linux 的真实最坏执行时间。分析假设 CPU 时间可用、受保护线程可抢占、无额外自挂起，定时器释放延迟及阻塞有界。必须额外覆盖未建模的内核区间、软中断、IRQ 嵌套、节流、其他实时任务和共享缓存干扰。Wilson 筛查只用于候选准入。响应时间从标称释放到计算结束，包含唤醒延迟，不能用一次唤醒测量代替整个响应时间。超过模型估计需复查假设，即使没有实际漏期。

## 4. 独立求解检查

[HiGHS](https://github.com/ERGO-Code/HiGHS) 通过 [SciPy milp](https://docs.scipy.org/doc/scipy/reference/generated/scipy.optimize.milp.html) 仅用于离线验证。[导出测试实例](../../scripts/entry_study/rt_cases.py) 与[独立整数规划](../../scripts/entry_study/verify_milp.py) 分开运行。32 例覆盖 1 至 8 个显式自反馈通道、不同相位以及 Γ=0、1、1.5、3。整数规划展开预算集合的极点，比较最优主目标并检查 LLVM 输出是否可行。这组小实例中每个干扰源在响应窗口最多到达一次。长窗口回绕和多次高优先级到达另由单元测试覆盖。完整程序的最优性仍受候选空间、工作量上限和成本模型限制。
