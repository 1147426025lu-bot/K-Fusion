# 版本化 LET 编译消融数据

每种负载使用五种交换策略和三轮交替组序。单任务与 WATERS 每轮 20 秒，ROSACE 每轮 10 秒。所有表使用相同的负载名和策略名。

| 文件 | 内容 |
| --- | --- |
| [per-trial.csv](per-trial.csv) | 45 次运行的最大值、超窗、漏交、压力覆盖率、探针峰值及回调重叠 |
| [across-rounds.csv](across-rounds.csv) | 各负载与策略的跨轮最大值和累计次数 |
| [by-task.csv](by-task.csv) | 各次运行每个任务的完成数、漏交数和最大完成偏差 |

[实验口径与结论](../../docs/experiments/versioned-let.md) · [生成、运行与复算](../../kfusion/examples/versioned_let/README.md)
