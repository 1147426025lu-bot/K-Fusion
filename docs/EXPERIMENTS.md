# 当前实板实验

| 工作负载 | 使用场景 | 复现入口 |
| --- | --- | --- |
| ROSACE | 多速率闭环控制，比较计算线程、集中服务线程与硬中断读写，核对 ONERA 闭环结果 | [实验配置](../kfusion/examples/rosace_let/experiment.toml) · [生成、运行和复算](../kfusion/examples/rosace_let/REPRODUCTION.md) |
| TACLeBench | 五个整数计算任务，比较实时线程与硬中断执行读写 | [构建、加压和校验](../kfusion/examples/taclebench_mt_irq/README.md) |
| LET 块 | 连续 LET 块及读写边界行为 | [示例与验证](../kfusion/examples/let_block/README.md) |
| 版本化 LET 编译 | 单任务、WATERS 三任务链和 ROSACE 原版的五组消融，比较最大读写抖动、回调时长和独立实时线程唤醒延迟 | [方法与实测](experiments/versioned-let.md) · [构建与复算](../kfusion/examples/versioned_let/README.md) · [实验数据](../results/versioned-let/) |
| 版本化 LET 600 秒长测 | 五种策略各三轮，共 45 次正式运行。另有跨核唤醒追踪和两次探针覆盖补跑 | [长测附录](experiments/versioned-let-600s.md) · [论文初稿](experiments/let-paper-draft.md) · [复算数据与证据清单](../results/versioned-let-600s/) |

ROSACE 的实验输出包括原始轨迹、逐轮与跨轮统计、逐任务漏交、闭环检查及构建来源。超窗按配置中的观测窗统计，逐任务漏交按各自的逻辑截止点统计。工作负载、计时口径及原始文件格式见各自复现指南。

早期结果、旧对照脚本和论文草稿见 [历史归档](ARCHIVE.md)。
