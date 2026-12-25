# 版本化 LET 600 秒长测

实板源码为 [`7e12c66`](https://github.com/1147426025lu-bot/K-Fusion/commit/7e12c669059f0eef33f100f679be0bace4ba49a8)，构建来自树莓派上的干净检出。正式矩阵涵盖单任务、WATERS 和 ROSACE 的五种策略，每种策略连续测量 600 秒，共三轮。

| 文件 | 内容 |
| --- | --- |
| [per-trial.csv](per-trial.csv) | 45 次逐轮统计及每次探针覆盖范围 |
| [across-rounds.csv](across-rounds.csv) | 15 个负载与策略组合的跨轮最大值和累计次数 |
| [by-task.csv](by-task.csv) | 逐任务实例、漏交及完成偏差 |
| [wakeup-trace.json](wakeup-trace.json) | 单任务预算组的跨核追踪事件、阶段耗时和回调重叠 |
| [verification.json](verification.json) | 源码提交、复算核验、原始探针的两个覆盖缺口和两次补充验证 |
| [board-summary.sha256](board-summary.sha256) | 树莓派复算产物的五份文本摘要，统一使用 UTF-8 和 LF |
| [raw-artifacts.sha256](raw-artifacts.sha256) | 正式轨迹、补跑轨迹、追踪文件与构建清单的实板 SHA-256，路径相对于板上的实验目录 |

正式 45 次的 LET 统计沿用原始记录。两次 ROSACE 探针补跑的数据单独归档于 `verification.json`。唤醒诊断使用独立运行。

[长测方法与峰值分析](../../docs/experiments/versioned-let-600s.md) · [论文初稿](../../docs/experiments/let-paper-draft.md)
