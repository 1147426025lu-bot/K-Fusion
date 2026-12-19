# ROSACE LevelChange

在 kfusion 目录执行以下命令，输出路径使用新的目录。

    python3 scripts/fusion_codegen__生成融合代码.py examples/rosace_let/plan.json --mt-irq-out /tmp/rosace-test
    make -C /tmp/rosace-test
    bash /tmp/rosace-test/test.sh run1 2000

本实验适用于已隔离 CPU3 的实验板，要求匹配的内核头文件、hackbench 和非交互 sudo。脚本会加载 kf_rosace 模块，切换 performance 调频，结束后卸载并恢复调频策略。每组 2000 个 5 ms 周期。0 至 4 分别为计算线程复制、集中线程复制、集中线程零拷贝、硬中断复制、硬中断零拷贝。控制方程在 FIFO 50 线程中计算。

源文件来自 https://github.com/ESRTS/FreeRTOS_LET/tree/main/examples/ROSACE_LET_Gen ，上游 MIT 许可保留。生成器针对当前 11 个任务、17 个标签的注册格式，按实际周期构造计划。修改上游输入后可从 kfusion 目录运行 python3 backend/synthesis/rosace_irq.py examples/rosace_let 重新提取计划。

