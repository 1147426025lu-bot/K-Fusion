# ROSACE build, experiment and replay

The ROSACE target uses one experiment file, experiment.toml, and its referenced task plan. The task plan defines job timing and communication. The experiment configuration defines run length, case order, same-core pressure, and the measurement window. Only the ROSACE target is exposed through this entry point.

Run the following commands from the kfusion directory with Python 3.11 or newer. The build and experiment require the matching PREEMPT_RT headers and GCC on the Pi. The experiment also requires CPU3 isolation, hackbench, sudo, and the ability to load the local module. For a local inspection of generated files, add --emit-only to build.

    python3 scripts/kfusion.py build examples/rosace_let/experiment.toml --out /tmp/rosace-build
    python3 scripts/kfusion.py experiment examples/rosace_let/experiment.toml --cycles 200 --rounds 1 --out /tmp/rosace-smoke

The experiment command performs the build, runs the configured modes, and analyzes the recorded data. The output directory must be new. In the output, build/rosace contains the generated C headers, build template, plan, and measurement.json. Its trace format is also emitted as a C header and checked by the compiler. The runs directory holds the original measurements. The results directory holds the trial, task, and control CSVs with the measured source and binary hashes.

The sample configuration defaults to five modes in each of three 600-second rounds. The 200-cycle override runs all five modes in one round and verifies the signal hash against the 200-cycle reference. The complete LevelChange simulation independently runs the official ONERA checker. Supply it with --checker FILE for a full run. The short run retains the output samples and omits the 600-second ONERA calculation.

The compiler generates host_abi.h and the corresponding entry in measurement.json. The runner uses GET_INFO to validate the host interface version, plan identity, shared layout and platform before mapping the buffer. START validates the caller's interface, experiment mode and cycle count in the kernel before arming the timer. The shared done word is reserved for completed cycle acknowledgments. The original timing trace can still be replayed without a live device; use paired binaries for a live experiment.

To replay an existing three-round evidence package, point --data to the extracted board directory. Passing --expect compares all previously reported fields in the four CSVs and fails on any disagreement. Replay checks the archived plan and build digests and preserves the original measured Git commit.

    curl -fL https://svn.onera.fr/schedmcore/branches/ROSACE_CaseStudy/checker/check_result.py -o /tmp/check_result.py
    python3 scripts/kfusion.py replay examples/rosace_let/experiment.toml --data /path/to/board --checker /tmp/check_result.py --expect /path/to/results --out /tmp/rosace-replayed

The tools check the downloaded ONERA checker's SHA-256. A read or write over-window is a completion delay above the configured window. A task logical miss is a computed result ready later than its nominal release plus LET. The batch fail-stop and unobserved publication counts remain distinct. The binary trace stays compatible with the historical 184-byte little-endian record. The earlier scripts still accept their original arguments.

