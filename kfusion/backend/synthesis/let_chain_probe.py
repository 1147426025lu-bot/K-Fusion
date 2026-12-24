"""Generate B/D measurements for a periodic task plan on the existing Linux LET host."""

import argparse
import hashlib
import json
from pathlib import Path
import random
import shutil

from .let_timing import hyperperiod_us
from .rosace_irq import CPU, HOST_ABI_VERSION, MAX_CYCLES, TRACE_TIMESTAMPS, emit_host_abi, emit_trace_abi


BATCH_US = 2000
ROOT = Path(__file__).resolve().parents[2]


def generate_tasks(count, seed):
    if not 2 <= count <= 64:
        raise ValueError("the probe supports 2–64 tasks")
    rng = random.Random(seed)
    scale = (2000, 4000, 10000, 20000, 50000, 100000)
    tasks, edges = [], []
    for i in range(count):
        name = f"job_{i}"
        period = rng.choice(scale) if i else BATCH_US
        tasks.append(dict(name=name, period_us=period, phase_us=0, let_us=period))
        parents = sorted(rng.sample(range(i), rng.randint(1, min(3, i)))) if i else []
        edges.extend(dict(producer=f"job_{parent}", consumer=name, label=f"value_{parent}", size_bits=32)
                     for parent in parents)
    return dict(kind="periodic_let_dag_probe", seed=seed, tasks=tasks, edges=edges,
                hyperperiod_us=hyperperiod_us(t["period_us"] for t in tasks))


def generate_source(plan, target):
    tasks = plan["tasks"]
    names = [task["name"] for task in tasks]
    if not 2 <= len(names) <= 64 or len(names) != len(set(names)) or any(
            not name.isidentifier() or not name.isascii() for name in names):
        raise ValueError("expected 2–64 unique ASCII task identifiers")
    periods = [task["period_us"] for task in tasks]
    if any(task["phase_us"] != 0 or task["let_us"] != task["period_us"] or
           task["period_us"] % BATCH_US for task in tasks):
        raise ValueError("the probe requires 2 ms alignment, zero phase and LET equal to the period")
    hyperperiod = hyperperiod_us(periods)
    if plan["hyperperiod_us"] != hyperperiod:
        raise ValueError("plan hyperperiod differs from its task periods")

    incoming = [[] for _ in names]
    links = []
    for edge in plan["edges"]:
        src, dst = names.index(edge["producer"]), names.index(edge["consumer"])
        if edge["size_bits"] != 32 or src >= dst or any(source == src for _, source in incoming[dst]):
            raise ValueError("expected a feed-forward graph with unique 32-bit edges")
        incoming[dst].append((len(links), src))
        links.append(src)
    if not links:
        raise ValueError("data edges are required")

    size = len(names)
    layout = f"""struct bus {{
    __u64 visible[{size}], pending[{size}], snapshot[{len(links)}];
    __u32 done;
    __u64 deadline, start, write_end, read_end, entered;
}};"""
    if 8 * (size * 2 + len(links) + 6) > 4096:
        raise ValueError("the generated exchange layout does not fit the host shared page")
    descriptor = dict(
        schema_version=1, workload=plan["kind"], boundary_order="publish_then_capture",
        host_abi=dict(version=HOST_ABI_VERSION,
                      plan_sha256=hashlib.sha256(json.dumps(plan, sort_keys=True).encode()).hexdigest(),
                      layout_sha256=hashlib.sha256(layout.encode()).hexdigest()),
        target=dict(cpu=CPU, max_cycles=MAX_CYCLES, batch_ns=BATCH_US * 1000,
                    hyperperiod_cycles=hyperperiod // BATCH_US),
        trace=dict(format=f"<{len(TRACE_TIMESTAMPS) + size}Q", timestamps=TRACE_TIMESTAMPS, signals=names),
        jobs=tasks, edges=plan["edges"], cycles_supported=[1, 3],
        compute="synthetic uint32_t arithmetic with one 32-bit lineage identifier per value")
    target.mkdir(parents=True, exist_ok=False)
    emit_host_abi(descriptor, target)
    emit_trace_abi(descriptor, target)

    publish = ["static inline void publish(struct bus *s, unsigned n, int ref) {", "    (void)ref;"]
    capture = ["static inline void capture(struct bus *s, unsigned n, int ref) {", "    (void)ref;"]
    compute = ["static void compute(struct bus *s, unsigned n, int ref, __u64 *finish) {", "    (void)ref;"]
    declarations = ["static const struct task_timing task_timing[] = {"]
    for i, p in enumerate(periods):
        ticks = p // BATCH_US
        declarations.append(f'    {{"{names[i]}", {ticks}, {p * 1000}ULL}},')
        publish.append(f"    if (!(n % {ticks})) s->visible[{i}] = s->pending[{i}];")
        if incoming[i]:
            capture.append(f"    if (!(n % {ticks})) {{")
            capture.extend(f"        s->snapshot[{e}] = s->visible[{src}];" for e, src in incoming[i])
            capture.append("    }")
        compute.append(f"    if (!(n % {ticks})) {{")
        compute.append(f"        uint32_t value = n + {i + 1}U;")
        compute.extend(f"        value ^= (uint32_t)s->snapshot[{e}];" for e, _ in incoming[i])
        lineage = f"(s->snapshot[{incoming[i][0][0]}] >> 32)" if incoming[i] else "(n + 1ULL)"
        effort = 32 + (i * 13 % 32)
        compute.extend([f"        for (uint32_t k = 0; k < {effort}; k++)",
                        "            value = (value ^ k) * 1664525U + 1013904223U;",
                        f"        s->pending[{i}] = (({lineage}) << 32) | value;",
                        f"        if (finish) finish[{i}] = stamp();", "    }"])

    target.joinpath("exchange.h").write_text(
        f"#pragma once\n#include <linux/types.h>\n#define PERIOD {BATCH_US * 1000}ULL\n"
        f"#define ROSACE_CPU {CPU}\n#define ROSACE_MAX_CYCLES {MAX_CYCLES}\n"
        f"#define ROSACE_HYPERPERIOD_CYCLES {hyperperiod // BATCH_US}\n#define ROSACE_MODE_COUNT 5\n"
        + layout + "\n" + "\n".join(publish + ["}"] + capture + ["}"]) + "\n")
    target.joinpath("jobs.c.inc").write_text("\n".join(
        declarations + ["};", f"#define ROSACE_TASKS {size}",
                        "static void initial(struct bus *s) { (void)s; }"] + compute + ["}"]) + "\n")
    source = ROOT / "examples/rosace_let"
    shutil.copyfile(source / "kf_rosace.c", target / "kf_rosace.c")
    makefile = (source / "Makefile").read_text().replace(" jobs.c.inc app.h ", " jobs.c.inc ")
    (target / "Makefile").write_text(makefile)
    runner = (source / "run.c").read_text()
    changes = {
        "r->values[j]=b->slot[j][b->live[j]];": "r->values[j]=b->visible[j];",
        "for (int j=0;j<17;j++)": "for (int j=0;j<ROSACE_TASKS;j++)",
        "policy<0 || policy>=ROSACE_MODE_COUNT": "(policy!=1 && policy!=3)",
    }
    for before, after in changes.items():
        if runner.count(before) != 1:
            raise ValueError("the probe requires the reviewed Linux runner template")
        runner = runner.replace(before, after)
    (target / "run.c").write_text(runner)
    (target / "measurement.json").write_text(json.dumps(descriptor, indent=2) + "\n")
    (target / "plan.json").write_text(json.dumps(plan, indent=2) + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", type=Path)
    kind = parser.add_mutually_exclusive_group(required=True)
    kind.add_argument("--plan", type=Path)
    kind.add_argument("--tasks", type=int)
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()
    plan = json.loads(args.plan.read_text()) if args.plan else generate_tasks(args.tasks, args.seed)
    generate_source(plan, args.target)
