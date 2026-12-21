# 仓库目录

| 类别 | 目录 | 内容 |
| --- | --- | --- |
| 项目核心 | [`kfusion/`](kfusion/) | 编译器、宿主运行时、任务配置、测试与示例 |
| 设计文档 | [`docs/`](docs/) · [`kfusion/docs/`](kfusion/docs/) | 项目架构、LET 方法、开发指南、专题设计与论文草稿 |
| 版本化实验结果 | [`kfusion/results/paper/`](kfusion/results/paper/README.md) · [`results/`](results/README.md) | 多任务论文证据与早期实验归档 |
| 参考与对照 | [`crtos/`](crtos/) · [`timedc/`](timedc/) | cRTOS、Jailhouse、Timed C 和 KTC |
| 本地实验输出 | [`compare/`](compare/README.md) | 本地基准记录、日志和输出目录约定 |
| 仓库维护 | [`.github/workflows/`](.github/workflows/) · [`scripts/`](scripts/) | GitHub 工作流和仓库管理脚本 |

## kfusion 工具链

| 阶段 | 路径 | 职责 |
| --- | --- | --- |
| 源码分析 | [`frontend/`](kfusion/frontend/) · [`analysis/`](kfusion/analysis/) | AST 阶段提取与副作用分析 |
| 任务契约与中间表示 | [`contracts/`](kfusion/contracts/) · [`ir/`](kfusion/ir/) · [`verify/`](kfusion/verify/) | 周期、LET、时间效果、数据依赖与计划校验 |
| 后端 | [`backend/pass/`](kfusion/backend/pass/) · [`backend/synthesis/`](kfusion/backend/synthesis/) | LLVM 变换、宿主代码生成与任务时序表生成 |
| 宿主接口与运行时 | [`include/`](kfusion/include/) · [`src/`](kfusion/src/) · [`runtime/`](kfusion/runtime/) | 运行时 ABI、LET 实现、Linux 定时器宿主、跨域共享内存 |
| 配置与工作负载 | [`manifests/`](kfusion/manifests/) · [`examples/`](kfusion/examples/README.md) | 应用清单、可替换任务集、ROSACE、TACLeBench 与 ECoS |
| 构建、部署与检查 | [`scripts/`](kfusion/scripts/README.md) · [`test/`](kfusion/test/README.md) · [`diagnostics/`](kfusion/diagnostics/) | 入口脚本、Kbuild、回归测试、实板测量与诊断 |

ROSACE 专用宿主模板与工作负载放在 [`kfusion/examples/rosace_let/`](kfusion/examples/rosace_let/)，由 [`rosace_irq.py`](kfusion/backend/synthesis/rosace_irq.py) 生成配套接口。根目录 `plc-cc` 是指向工具链入口的符号链接。

## 参考实现

- [`crtos/`](crtos/) 存放 cRTOS / Jailhouse 的移植与空间隔离对照。Pi 4 的 NuttX inmate 配置见 [移植目录](crtos/jailhouse_overlay_pi4/)，板上数据见 [cRTOS 实验结果](crtos/results/)。
- [`timedc/`](timedc/) 存放 Timed C / KTC 的时间语义对照、移植和测量材料。

文件命名与历史索引见 [文件索引](FILES.md)。平台与脚本约定见 [开发指南](docs/DEV__开发指南.md)。
