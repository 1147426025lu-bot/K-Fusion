# K-Fusion Toolchain

**LLVM-based kernelization and fusion compiler** — 本目录为 K-Fusion 主代码树。

将用户态 C 编译、变换并链入 Linux 内核模块（`.ko`），在 PREEMPT_RT 上运行周期控制逻辑。

| 索引 | 路径 |
|------|------|
| 脚本 | [`scripts/README.md`](scripts/README.md) |
| Manifest | [`manifests/README.md`](manifests/README.md) |
| Pass 能力 | [后端说明](backend/README.md) |
| LET 联合优化 | [数学模型与编译流程](../docs/LET_COMPILATION_METHOD.md) · [相位与多目标配置](examples/versioned_let/PHASE.md) |
| 示例 | [`examples/README.md`](examples/README.md) |
| ROSACE 实验入口 | [`scripts/kfusion.py`](scripts/kfusion.py) · [复现指南](examples/rosace_let/REPRODUCTION.md) |
| 编译器与宿主的目录分工 | [仓库目录](../REPO_LAYOUT.md#kfusion-工具链) |
| plc-cc 入口 | [`scripts/plc-cc__低抖动编译器`](scripts/plc-cc__低抖动编译器) |

## 快速开始

```bash
cmake -B build -G Ninja && ninja -C build
bash scripts/run_ci__CI门禁.sh
bash scripts/plc_kernelize__内核化.sh manifests/manifest_plc_cc_hello__入门.env
```

## 流水线

```
manifests/*.env → plc_kernelize (fuse → check → ko) → *_mod.ko
              └→ plc_fuse only → *_kernel.o
```

默认 **Q-only 定点**（`FUSE_FIXED_POINT=1`）：见 `include/plc_fixed__定点Q.h`。

## LLVM Pass

| Pass | 文件 |
|------|------|
| 内核化 | `backend/pass/PLCFusionPass__内核化Pass.cpp` |
| 定点 | `backend/pass/PLCFusionFixedPoint__定点Pass.cpp` |
| 低抖动 | `backend/pass/PLCLowJitterPass__低抖动Pass.cpp` |

（Pass 源文件名保留历史前缀；项目对外名称为 **K-Fusion**。）
