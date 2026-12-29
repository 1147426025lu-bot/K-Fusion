# K-Fusion

K-Fusion 是面向逻辑执行时间（LET）任务的编译工具链。项目研究如何降低多任务共享数据的读写抖动。编译器生成任务时序、数据交互和宿主代码。ROSACE 和 TACLeBench 的实板实验对照实时线程与定时器硬中断中的读写，任务计算由用户态实时线程执行。

## 按用途查找

| 用途 | 入口 |
| --- | --- |
| 理解当前 LET 联合优化方法 | [研究目标、约束、算法推导与四任务算例](docs/LET_COMPILATION_METHOD.md) · [树莓派复核记录](results/phase-multi/method-check/README.md) |
| 阅读编译器与宿主源码 | [工具链](kfusion/README.md) · [目录结构](REPO_LAYOUT.md#kfusion-工具链) |
| 构建示例并复现实验 | [示例索引](kfusion/examples/README.md) · [ROSACE 构建、实验与复算](kfusion/examples/rosace_let/REPRODUCTION.md) · [TACLeBench 实板对照](kfusion/examples/taclebench_mt_irq/README.md) |
| 查看测量方法与证据入口 | [当前实验](docs/EXPERIMENTS.md) |
| 了解编译与调度设计 | [统一流水线架构](docs/architecture_unify__统一架构方案.md) · [多任务 LET 方案](docs/MULTITASK_LET__多任务LET转换方案.md) |
| 查找旧项目、历史实验与论文稿 | [历史归档](docs/ARCHIVE.md) |
| 开发与维护 | [开发指南](docs/DEV__开发指南.md) · [运行脚本](kfusion/scripts/README.md) · [应用清单](kfusion/manifests/README.md) |

## 快速开始

```bash
git clone --branch kfbranch https://github.com/1147426025lu-bot/K-Fusion.git
cd K-Fusion/kfusion
python3 scripts/kfusion.py build examples/rosace_let/experiment.toml \
  --cycles 200 --rounds 1 --out /tmp/kfusion-rosace-generated --emit-only
```

此命令使用 Python 3.11 或更新版本生成 ROSACE 的代码、构建文件和测量清单。请使用尚未创建的输出目录。在树莓派上构建或跑测时，准备匹配的 PREEMPT_RT 内核头文件和 GCC。完整运行另外需要隔离的 CPU3、`hackbench` 和模块加载权限。命令和 ONERA 校验器获取方式见 [ROSACE 复现指南](kfusion/examples/rosace_let/REPRODUCTION.md)。

使用 LLVM 融合流程时，从 `kfusion/` 运行以下命令。Pass 构建和测试见 [工具链说明](kfusion/README.md)。

```bash
FORCE_CHOSEN=D@linux_kernel \
  bash scripts/kf_unify__统一流水线.sh examples/ecos/four_stage_chain__四阶段示例.c
```

## 实板环境

ROSACE 与 TACLeBench 实验使用 Raspberry Pi 4 Model B 和 Linux 5.15.49-rt47 PREEMPT_RT。板上已有检出通常位于 `/home/pi/K-Fusion`。跨内核版本或硬件平台比较时，请对照报告中的平台、负载和计时口径。

许可证见各子目录和源文件头。Jailhouse、KTC 和基准程序遵循各自的上游许可证。
