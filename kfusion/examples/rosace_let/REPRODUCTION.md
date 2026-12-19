# Raspberry Pi clean-build and ROSACE validation

From the kfusion directory in a clean checkout of this commit, run the following with the matching PREEMPT_RT kernel headers, make, GCC, Python 3, debugfs, hackbench and sudo access.

    bash scripts/build_rt_release.sh /home/pi/kfusion-build
    taskset -c 0 bash scripts/run_rosace_600.sh /home/pi/kfusion-build /home/pi/rosace-600

Each test directory is created by its script. Leave CPU3 isolated and available. The stress script loads only the just-built ROSACE module, verifies the copied runner and module digests, and logs the corresponding source commit. It runs the same 600 s duration and load for each mode in the fixed order B, E, A, D, C. It restores the prior governor and unloads the module at the end. Each run records the published control signals, read/write times, and task-level deadline results. A failed group retains its completed records and exit status.

Use the original ONERA checker over the recorded trajectories. The analysis script verifies the expected checker SHA-256 and can also read the saved prefixes of failed runs.

    curl -fL https://svn.onera.fr/schedmcore/branches/ROSACE_CaseStudy/checker/check_result.py -o /tmp/check_result.py
    python3 scripts/analyze_rosace_600.py /home/pi/rosace-600 /tmp/check_result.py --output /home/pi/rosace-analysis

A read or write over-window is a completion delay strictly above 60 µs. A task logical miss is a computed result ready later than that task's nominal release plus LET. The 5 ms batch guard remains separate. Publication boundaries missing from an incomplete trace are reported separately in the task tables. The closed-loop measures use the ROSACE LevelChange software plant.

