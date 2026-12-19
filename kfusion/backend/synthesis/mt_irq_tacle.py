#!/usr/bin/env python3
"""Generate the TACLeBench workload for the shared kernel LET host."""
import argparse
import hashlib
import json
import math
from pathlib import Path
import shutil

HERE = Path(__file__).resolve().parent

# Use the periods, phase and priorities of the project's earlier TACLeBench
# experiment for the integer tasks. Each task consumes its predecessor's cell.
BENCHMARKS = (
    ("binarysearch", 1000, 0, 7, "c4087f5b01809c5f8e72abef4730ac56a38219cd"),
    ("cover", 5000, 0, 6, "051fa919793315cd2b9315430f876c42f1fb169e"),
    ("insertsort", 10000, 0, 5, "59d90a54e162465d34529557981d146bc48d98b2"),
    ("bitonic", 20000, 5000, 4, "09bb484b60bc6a20f3dde3c9141a009b6c161875"),
    ("bsort", 500000, 0, 2, "8a8b640e0b6ac82826a54b992d39d40dbd66a139"),
)
COMMIT_US = 50
READ_END_US = 60
WRITE_MIN_US = 5
WRITE_END_US = 60


def emit(sources, target):
    tasks = []
    files = {}
    for i, (name, period, phase, priority, expected) in enumerate(BENCHMARKS):
        source = name + ".c"
        contents = (sources / source).read_bytes()
        blob = f"blob {len(contents)}\0".encode() + contents
        actual = hashlib.sha1(blob).hexdigest()
        if actual != expected:
            raise ValueError(f"{source} Git blob {actual} differs from pinned {expected}")
        files[source] = contents
        subtree = "test" if name == "cover" else "kernel"
        tasks.append(dict(name=name, period_us=period, phase_us=phase, priority=priority,
                          input=(i - 1) % len(BENCHMARKS), output=i, git_blob=actual,
                          source=f"https://github.com/tacle/tacle-bench/blob/master/bench/{subtree}/{name}/{source}"))

    hyper = math.lcm(*(d["period_us"] for d in tasks))
    events = {}
    slots_per_hyper = sum(hyper // d["period_us"] for d in tasks)
    for j, d in enumerate(tasks):
        for at in range(d["phase_us"], hyper, d["period_us"]):
            events.setdefault(at, [0, 0])[0] |= 1 << j
            events.setdefault(at + COMMIT_US, [0, 0])[1] |= 1 << j
    cells = ", ".join(d["name"] + "_cell" for d in tasks)
    layout = [
        "#define MT_TACLE_PROFILE 1",
        f"#define HYPER_US {hyper}",
        f"#define IO_PER_HYPER {2 * slots_per_hyper}",
        f"#define COMMIT_US {COMMIT_US}",
        f"enum cell_id {{ {cells}, NCELLS }};",
    ]
    table = ["static const struct task_def defs[] = {"]
    for d in tasks:
        name = d["name"]
        table.append(f'    {{"{name}", run_{name}, {1<<d["input"]}, {1<<d["output"]}, '
                     f'{d["priority"]}, {READ_END_US}, {WRITE_MIN_US}, {WRITE_END_US}, {d["period_us"]}}},')
    table.extend(["};", "static const struct timer_slot slots[] = {"])
    table.extend(f"    {{{t}, {read}, {write}}}," for t, (read, write) in sorted(events.items()))
    table.append("};")

    target.mkdir(parents=True, exist_ok=True)
    for name, content in files.items():
        (target / name).write_bytes(content)
    (target / "layout.h").write_text("\n".join(layout) + "\n", encoding="utf8")
    (target / "schedule.h").write_text("\n".join(table) + "\n", encoding="utf8")
    (target / "Kbuild").write_text("obj-m := kf_mt_irq.o\n", encoding="utf8")
    manifest = dict(workload="TACLeBench integer kernels with LET data dependencies",
                    hyper_us=hyper, read_end_us=READ_END_US, write_min_us=WRITE_MIN_US,
                    write_end_us=WRITE_END_US, commit_us=COMMIT_US, slots=len(events),
                    samples=2 * slots_per_hyper, tasks=tasks)
    (target / "contract.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf8")
    shutil.copyfile(HERE / "mt_irq_host.c", target / "kf_mt_irq.c")
    shutil.copyfile(HERE / "mt_irq_tacle_compute.h", target / "compute.h")
    print(f"TACLeBench LET: {len(tasks)} tasks, {len(events)} slots and "
          f"{manifest['samples']} I/O batches per {hyper} us")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("sources", type=Path, help="directory containing the five pinned TACLeBench C files")
    ap.add_argument("output", type=Path, help="directory for generated Kbuild and C files")
    args = ap.parse_args()
    emit(args.sources, args.output)
