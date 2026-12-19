# LET block code generation

Use the existing fusion_codegen --mt-irq-out path. Without a top-level block object, W5 generation is unchanged. From kfusion:

    D=$(mktemp -d)
    python3 scripts/fusion_codegen__*.py examples/let_block/mt_jobs.plan.json --mt-irq-out "$D"
    make -C /lib/modules/$(uname -r)/build M="$D" modules
    python3 backend/synthesis/test_block_irq.py

## Contract

- Linux CPU3, single FIFO 50 worker and a pinned hard timer. First group produces a block for the next boundary. A warm-up frame is prepared before the first boundary. Set block.bytes (64..262144, multiple of 16) and policy (irq_ref default, thread_copy or irq_copy). signal.h supplies the non-sleeping worker-side source and consumer callbacks for this experiment. The first consumer must update checked on every frame. The other consumers use slowchecks. The sensor data is synthetic.
- The remaining groups consume a periodic snapshot. release_phase_us is relative to tick zero, the first published frame is tick 1. All periods, phases and hold_us must be multiples of the source period. Each reader has at most one outstanding view. hold_us is strictly less than that reader's period. The first reader consumes every frame immediately. All LET lengths equal their periods. No arbitrary source-code inference or DMA ownership support.
- In this backend producer publication and due reader snapshots share a boundary. The scalar W5 commit offset does not apply. Workers retire references before preparing the next frame. The generated pool uses a conservative two slots plus one for each delayed reader. The trace reports the first delayed channel at reader index 1. The last outstanding snapshot is validated at shutdown. A worker that fails to complete before the next tick halts the run without reusing its slot. No release is silently skipped.
- The matrix runner requires a fresh directory on the matching test board, isolated CPU3, debugfs, rt-tests and sudo. It temporarily changes the shared CPU frequency governor, loads generated modules and applies same-core hackbench. Verify that no other experiment is using the board.

    Y=$(mktemp -d)
    bash scripts/build_block_matrix.sh "$Y" >"$Y/build.log" 2>&1
    bash scripts/run_block_matrix.sh "$Y" >"$Y/run.log" 2>&1
    python3 scripts/check_block_matrix.py "$Y"

The runner compares two reversed-order rounds of 200 releases each. The 60 us threshold is an experiment criterion. The write and read errors are completion offsets from the same target. Each trace line contains target, callback start, write done, read done, callback end (ns), hard-context flag, CPU, producer slot, retained slot. Probe latency uses microseconds. No external device I/O is measured.

