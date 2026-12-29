# 联合优化方法的树莓派复核

[方法与推导](../../../docs/LET_COMPILATION_METHOD.md) · [板端核对摘要](method-check.txt) · [完整测试输出](tests.txt) · [上次实板长测](../README.md)

## 复核范围

- 树莓派 4B，LLVM 19.1.7。独立目录检出原编译源并替换本次变动的 4 份源码和测试文件。与已运行长测的目录分离。所有编译、测试、数值复算和文件比较均在板端完成。
- 本次修订区分响应分析触及计算预算与确定超期，保留原优化目标、校准、配置及生成代码路径。没有加载新内核模块或新增长测。原有 600 秒记录对应 [f397dfa](../final/revision)，不重新标记为本次代码的性能数据。
- [110 项回归](tests.txt)通过。第一项新增测试让响应递推先达到 4096 次上限，再缩短期限，使同一负载在触及上限前确实超期，分别检查固定提前量和分相位路径。第二项在 6 和 6000 个相位下使用相同成本，核对独立的 400 万工作量上限。两项使用合成输入，仅用于验证求解器状态。
- 重放 6 组输入，各编译 `bounded` 与 `multi`。重建的 `choices.csv` 与[长测归档](../final/choices.csv)逐字节相同。10 个方案通过，CPU 单任务两个方案仍因历史响应峰值 411135 ns 超过 390000 ns 期限而拒绝。生成的 10 组编译记录和代码与板端 `j13` 对应文件全部一致，共 50 份。这 10 组是编译结果，最后一批独立长测只运行了其中的 CPU 四任务配对。
- 对四任务相位 2，按 3 个已通过筛选的提前量和 4 种小输出复制数量独立复算 12 个组合，得到模型下界 12212 ns。核对四任务的 6 次逻辑读、1 次额外采样和 16432 字节载荷，以及 WATERS 链的 60 次逻辑读、0 次额外采样和 16416 字节载荷。摘要末尾的 50、55、56 是以 2 ms 为单位的批次号，分别对应 100、110、112 ms。

## 板端复现

在本仓库根目录执行。下列操作只生成编译产物并重放标定输入。`j13` 的原始文件位于实测板上，最后一个比较步骤需要该目录。独立检出没有原始文件时仍可核对仓库内的决策表。

```bash
set -eu
repo="$PWD"
out=$(mktemp -d)
cd kfusion
export PYTHONPATH="$PWD" PYTHONDONTWRITEBYTECODE=1
export KF_LET_PLUGIN="$out/KFusionLETJointPass.so"
clang++ -std=c++17 -O2 -fPIC -shared backend/pass/KFusionLETJointPass.cpp \
  $(llvm-config --cxxflags --ldflags --libs core passes) -o "$KF_LET_PLUGIN"

python3 -B -m unittest -v \
  backend.synthesis.test_phase_joint backend.synthesis.test_let_phase \
  backend.synthesis.test_let_rt backend.synthesis.test_let_oracle \
  backend.synthesis.test_let_joint backend.synthesis.test_let_coloring \
  backend.synthesis.test_let_emitter backend.synthesis.test_version_equivalence \
  backend.synthesis.test_versioned_let backend.synthesis.test_let_ready_gate \
  scripts.test.test_versioned_peaks scripts.test.test_let_feedback

m="$repo/results/phase-multi"
python3 -B scripts/entry_study/phase_joint.py "$repo/results/phase-joint/inputs" "$out/replay" \
  --guard-limit-ns 61000 --multi-slack-ns 3000 0 2000 \
  --refine-from "$m/long" --shorter-from "$m/refined" --profiles "$m/refined/profiles"
cmp "$out/replay/choices.csv" "$m/final/choices.csv"
```

在保留历史现场的树莓派上可接着检查生成文件。

```bash
archive=/home/pi/kfusion_results/phase-pass-67e67b2/j13
cd "$out/replay"
n=0
for path in */build/*/*; do
  for file in run.c exchange.h kf_rosace.c jobs.c.inc versioned_contract.json; do
    cmp "$path/$file" "$archive/$path/$file"
    n=$((n+1))
  done
done
test "$n" -eq 50
```

[核对摘要](method-check.txt)记录本轮板端源码、插件、测试日志和决策表的 SHA-256。请使用 LF 换行核对源码和归档。重新运行时日志耗时、临时目录及本地编译器产生的插件二进制可有差异。
