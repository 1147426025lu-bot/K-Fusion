"""Lower the periodic version/storage plan through the existing Linux LET host."""

import hashlib
import json
from pathlib import Path

from .rosace_irq import (
    CPU, HOST_ABI_VERSION, MAX_CYCLES, TRACE_TIMESTAMPS, application_header,
    application_source, emit_host_abi, emit_trace_abi, parse as parse_rosace,
)
from .versioned_let import compile_plan


ROOT = Path(__file__).resolve().parents[2]
HOST = ROOT / "examples/rosace_let"


def replace_template(source, replacements):
    for old, new in replacements.items():
        if source.count(old) != 1:
            raise ValueError(f"the Linux LET host template changed around {old!r}")
        source = source.replace(old, new)
    return source


def kernel_source():
    return replace_template((HOST / "kf_rosace.c").read_text(encoding="utf-8"), {
        "#include <linux/wait.h>": "#include <linux/wait.h>\n#include <linux/vmalloc.h>",
        "static struct page *page;": "#define MAP_BYTES PAGE_ALIGN(sizeof(struct bus))",
        "        return HRTIMER_NORESTART;": "        s->callback_ns=ktime_get_ns()-now;\n        return HRTIMER_NORESTART;",
        "    if (step==limit) return HRTIMER_NORESTART;": """    if (step==limit) {
        s->callback_ns=ktime_get_ns()-now;
        return HRTIMER_NORESTART;
    }""",
        "    return HRTIMER_RESTART;": "    s->callback_ns=ktime_get_ns()-now;\n    return HRTIMER_RESTART;",
        "!=PAGE_SIZE || v->vm_pgoff": "!=MAP_BYTES || v->vm_pgoff",
        "return vm_insert_page(v,v->vm_start,page);": "return remap_vmalloc_range(v,s,0);",
        ".map_bytes = PAGE_SIZE": ".map_bytes = MAP_BYTES",
        "request.mode >= ROSACE_MODE_COUNT": "request.mode != KF_STUDY_MODE",
        """    BUILD_BUG_ON(sizeof(*s)>PAGE_SIZE);
    page=alloc_page(GFP_KERNEL|__GFP_ZERO);
    if (!page) return -ENOMEM;
    s=page_address(page);""": """    s=vmalloc_user(MAP_BYTES);
    if (!s) return -ENOMEM;""",
        "if (r) __free_page(page);": "if (r) vfree(s);",
        "    __free_page(page);": "    vfree(s);",
    })


def runner_source(trace_values, guard=None):
    source = replace_template((HOST / "run.c").read_text(encoding="utf-8"), {
        "    unsigned period_ticks;": "    unsigned period_ticks, phase_ticks, let_ticks;",
        "for (unsigned n=0;n<records && n<count;n+=timing->period_ticks)":
            "for (unsigned n=timing->phase_ticks;n<records && n<count;n+=timing->period_ticks)",
        "n+timing->period_ticks>=records": "n+timing->let_ticks>=records",
        "if (policy<0 || policy>=ROSACE_MODE_COUNT": "if (policy!=KF_STUDY_MODE",
        "info.map_bytes!=(size_t)page_size": "info.map_bytes%(size_t)page_size!=0",
        "for (int j=0;j<17;j++) r->values[j]=b->slot[j][b->live[j]];":
            "r->callback_ns=b->callback_ns;\n        " + "\n        ".join(trace_values),
    })
    if not guard:
        return source
    # The worker is preemptible throughout. Never touch a data buffer or
    # change the timer deadline. The normal blocking read is still mandatory.
    done = "        __atomic_store_n(&b->done,n+1,__ATOMIC_RELEASE);"
    table=guard.get("phase_lead_ns")
    if table is not None and (not table or max(table)!=guard["lead_ns"] or
                              any(type(x) is not int or x<0 for x in table)):
        raise ValueError("invalid phase lead table")
    result = replace_template(source, {
        "struct task_timing {": f"""#define KF_GUARD_NS {guard['lead_ns']}ULL
_Static_assert(KF_GUARD_NS > 0 && KF_GUARD_NS <= PERIOD/20, "invalid guard");
static unsigned guard_late, guard_skipped;
static void guard_next_boundary(__u64 due) {{
    const __u64 start = due - KF_GUARD_NS;
    __u64 now = stamp();
    if (now >= due) {{ ++guard_skipped; return; }}
    if (now < start) {{
        struct timespec wake = {{start/1000000000ULL, start%1000000000ULL}};
        int rc = clock_nanosleep(CLOCK_MONOTONIC,TIMER_ABSTIME,&wake,NULL);
        if (rc) {{ ++guard_skipped; return; }}
        now = stamp();
        if (now < start) {{ ++guard_skipped; return; }}
    }}
    if (now >= due) {{ ++guard_late; return; }}
    while (stamp() < due) __asm__ volatile("" ::: "memory");
}}
struct task_timing {{""",
        done: done + "\n        if (!offline && n<count) guard_next_boundary(r->due+PERIOD);",
        "    return status;": '    fprintf(stderr,"guard_late=%u guard_skipped=%u\\n",guard_late,guard_skipped);\n    return status;',
    })
    if table is None or guard.get("uniform"):
        if table and any(x!=guard["lead_ns"] for x in table):
            raise ValueError("nonuniform guard marked as constant")
        return result
    values=", ".join(f"{v}ULL" for v in table)
    return replace_template(result,{
        "static void guard_next_boundary(__u64 due) {":f"""static const __u64 phase_lead[] = {{{values}}};
static void guard_next_boundary(__u64 due, unsigned next_tick) {{
    const __u64 ahead = phase_lead[next_tick % {len(table)}U];
    if (!ahead) return;""",
        "due - KF_GUARD_NS;":"due - ahead;",
        "guard_next_boundary(r->due+PERIOD);":"guard_next_boundary(r->due+PERIOD,n+1);",
    })


def dispatch(contract, operation, blocks):
    """Lower the very same physical actions that were admitted by the planner."""
    program = contract["exchange_program"]
    publish = operation == "publish"
    members = "channels" if publish else "samples"
    groups = program[operation]
    lines = []
    cases = program.get(operation + "_cases")
    if cases:
        lines.append(f"    switch (n % {contract['hyperperiod_batches']}) {{")
        for case in cases:
            lines.extend(f"    case {t}:" for t in case["phases"])
            for index in case["actions"]:
                lines.extend("        " + line for line in blocks[index])
            lines.append("        break;")
        return lines + ["    default: break;", "    }"]
    for group in groups:
        if publish:
            cond = f"n >= {group['first']} && (n - {group['first']}) % {group['period']} == 0"
        else:
            cond = f"n % {group['period']} == {group['phase']}"
            if "refresh_period" in group:
                cond += f" && (n + {group['offset']}) % {group['refresh_period']} < {group['period']}"
        lines.append(f"    if ({cond}) {{")
        for index in group[members]:
            lines.extend("        " + line for line in blocks[index])
        lines.append("    }")
    return lines


def channel_code(tasks, channels, contract):
    bank, signals, versions = [], {}, {}
    writes, reads = {}, {}
    program = contract["exchange_program"]
    write_when = {i: g for g in program["publish"] for i in g["channels"]}
    metadata = max(1, program["metadata_entries"])
    inputs = [[] for _ in tasks]
    outputs = [[] for _ in tasks]
    channel_count = len(channels)
    layout = contract.get("label_layout")
    for index, buf in enumerate(contract.get("snapshot_allocation", {}).get("shared_buffers", [])):
        bank.append(f"    __u64 shared_{index}[{buf['bytes'] // 8}];")
    next_reader = 0
    for i, (channel, storage) in enumerate(zip(channels, contract["channels"])):
        words = channel.size // 8
        members = layout[i] if layout else [dict(logical=i, offset=0, bytes=channel.size)]
        ref = storage["storage"] == "ref"
        slots = storage["slots"]
        buffers = slots if ref else 2 + storage["snapshot_copies"]
        bank.append(f"    __u64 data_{i}[{buffers}][{words}];")
        visible = f"s->live[{i}]" if ref else "0"
        pending = f"s->next[{i}]" if ref else "1"
        for member in members:
            logical, offset = member["logical"], member["offset"] // 8
            signals[2*logical] = f"b->data_{i}[{visible.replace('s->', 'b->')}][{offset}]"
            signals[2*logical+1] = f"b->visible_generation[{i}]"
        if channel.producer is not None:
            first, period = write_when[i]["first"], write_when[i]["period"]
            guard = f"n >= {first} && " if "publish_cases" in program else ""
            block = [f"if ({guard}s->pending_generation[{i}] == (n - {first}) / {period} + 1 &&",
                     f"    (!s->deadline || s->ready_ns[{i}] <= s->deadline)) {{"]
            setup = []
            if ref:
                block.append(f"    s->live[{i}]=s->next[{i}];")
                setup.append(f"        s->next[{i}]=(s->live[{i}] + 1) % {slots};")
            else:
                block.append(f"    memcpy(s->data_{i}[0], s->data_{i}[1], {channel.size});")
            writes[i] = block + [f"    s->visible_generation[{i}]=s->pending_generation[{i}];", "}"]
            for j, member in enumerate(members):
                start = member["offset"] // 8
                dst = f"s->data_{i}[{pending}]" + (f" + {start}" if start else "")
                outputs[channel.producer].append((i, setup if j == 0 else [], dst, member["bytes"] // 8))
        for local, reader in enumerate(channel.readers):
            edge = next_reader
            next_reader += 1
            rule = contract["read_versions"][edge]
            if rule["input_access"] == "visible":
                pointer = f"s->data_{i}[{visible}]"
                generation = f"visible_generation[{i}]"
            else:
                owner = rule["sample_owner"]
                sample = contract["read_versions"][owner]
                index = sample["metadata_index"]
                generation = f"input_generation[{index}]"
                if ref:
                    where = f"s->snapshot[{index}]"
                    load = f"{where}=s->live[{i}];"
                    pointer = f"s->data_{i}[{where}]"
                else:
                    pointer = (f"s->shared_{sample['shared_buffer']}" if "shared_buffer" in sample
                               else f"s->data_{i}[{sample['private_buffer']}]")
                    load = f"memcpy({pointer}, s->data_{i}[0], {channel.size});"
                if owner == edge:
                    reads[owner] = [load, f"s->{generation}=s->visible_generation[{i}];"]
            for member in members:
                logical, offset = member["logical"], member["offset"] // 8
                view = pointer + (f" + {offset}" if offset else "")
                inputs[reader].append((logical, view, member["bytes"] // 8, generation))
                versions[logical, local] = f"b->{generation}"
    # Restore original argument order even if packed labels were not adjacent.
    for args in inputs:
        args.sort(key=lambda item: item[0])
    for job in program.get("job_guards", ()):
        # The worker writes a common generation and ready time for all
        # outputs of a job. Only the pass may identify such publications.
        leader = job[0]
        body = [line for i in job for line in writes[i][2:-1]]
        writes[leader] = writes[leader][:2] + body + ["}"]
        for i in job[1:]:
            writes[i] = []
    pub = dispatch(contract, "publish", writes)
    cap = dispatch(contract, "capture", reads)
    meta = [f"    __u32 visible_generation[{channel_count}], pending_generation[{channel_count}];",
                     f"    __u32 input_generation[{metadata}];",
                     f"    __u8 live[{channel_count}], next[{channel_count}], snapshot[{metadata}];",
                     f"    __u64 ready_ns[{channel_count}];"]
    timing = ["    __u32 done, corrupt;",
              "    __u64 deadline, start, write_end, read_end, entered, callback_ns;"]
    fields = timing + meta + bank if program.get("metadata_first") else bank + meta + timing
    layout = "struct bus {\n" + "\n".join(fields) + "\n};\n"
    exchange = ["#include <linux/types.h>", "#ifdef __KERNEL__", "#include <linux/string.h>",
                "#else", "#include <string.h>", "#endif", layout,
                "static inline void publish(struct bus *s, unsigned n, int ref) {", "    (void)ref;", *pub, "}",
                "static inline void capture(struct bus *s, unsigned n, int ref) {", "    (void)ref; (void)s; (void)n;", *cap, "}"]
    values = [signals[k] for k in sorted(signals)] + [versions[k] for k in sorted(versions)] + ["b->corrupt"]
    trace = [f"r->values[{k}]={expr};" for k, expr in enumerate(values)]
    return layout, exchange, trace, inputs, outputs


def task_table(tasks, batch):
    code = ["static const struct task_timing task_timing[] = {"]
    for task in tasks:
        code.append(f'    {{"{task.name}", {task.period}, {task.phase}, {task.let}, {task.let * batch * 1000}ULL}},')
    return code + ["};", f"#define ROSACE_TASKS {len(tasks)}"]


def prepared_lines(outputs, task, index):
    code = ["        __u64 prepared=stamp();"]
    for channel in dict.fromkeys(item[0] for item in outputs):
        code.extend((f"        s->ready_ns[{channel}]=prepared;",
                     f"        s->pending_generation[{channel}]=(n - {task.phase}) / {task.period} + 1;"))
    return code + [f"        if (finish) finish[{index}]=prepared;", "    }"]


def job_source(tasks, inputs, outputs, batch):
    code = task_table(tasks, batch)
    code.extend(("static void initial(struct bus *s) { (void)s; }", """
static void fill_payload(__u64 *data, unsigned words, __u64 packed)
{
    for (unsigned i=0;i<words;i++)
        data[i]=packed ^ (i * 0x9e3779b97f4a7c15ULL);
}

static __u64 read_payload(struct bus *s, const __u64 *data, unsigned words, unsigned generation)
{
    __u64 packed=data[0];
    for (unsigned i=0;i<words;i++) {
        __u64 want=generation ? packed ^ (i * 0x9e3779b97f4a7c15ULL) : 0;
        if (data[i]!=want) {
            s->corrupt++;
            break;
        }
    }
    return packed;
}

static void compute(struct bus *s, unsigned n, int ref, __u64 *finish)
{
    (void)ref;"""))
    for i, task in enumerate(tasks):
        code.append(f"    if (n % {task.period} == {task.phase}) {{")
        for k, (_, data, words, generation) in enumerate(inputs[i]):
            code.append(f"        __u64 input_{k}=read_payload(s, {data}, {words}, s->{generation});")
        if task.operation == "scan":
            code.append(f"        uint32_t value=(n-{task.phase})/{task.period}+1;")
            code.extend(f"        (void)input_{k};" for k in range(len(inputs[i])))
            origin = "(n + 1ULL)"
        else:
            code.append(f"        uint32_t value=n + {i+1}U;")
            code.extend(f"        value ^= (uint32_t)input_{k};" for k in range(len(inputs[i])))
            code.extend((f"        for (uint32_t k=0;k<{32 + (i*13)%32};k++)",
                         "            value=(value ^ k)*1664525U + 1013904223U;"))
            origin = "(input_0 >> 32)" if inputs[i] else "(n + 1ULL)"
        code.append(f"        __u64 packed=({origin} << 32) | value;")
        for _, setup, pointer, words in outputs[i]:
            code.extend(setup)
            code.append(f"        fill_payload({pointer}, {words}, packed);")
        code.extend(prepared_lines(outputs[i], task, i))
    return "\n".join(code + ["}", ""])


def rosace_graph(plan, source_root):
    c, expected = parse_rosace(source_root)
    if plan != expected:
        raise ValueError("ROSACE task plan does not match the application")
    labels = plan["rosace"]["labels"]
    groups = plan["groups"]
    read_fields, write_fields, writers = {}, {}, {}
    for operation, task, label, field in plan["rosace"]["edges"]:
        if operation == "Write":
            if label in writers:
                raise ValueError(f"ROSACE: duplicate writer for {label}")
            writers[label] = task
            write_fields[label] = field
        else:
            if (label, task) in read_fields:
                raise ValueError(f"ROSACE: duplicate input for {task}/{label}")
            read_fields[label, task] = field
    normalized = dict(adapter="rosace", batch_us=plan["meta"]["period_us"],
                      tasks=[dict(name=g["job"], period_us=g["period_us"], phase_us=g["release_phase_us"],
                                  let_us=g["let_us"]) for g in groups],
                      channels=[dict(name=label, producer=writers.get(label), bytes=8,
                                     readers=[g["job"] for g in groups if (label, g["job"]) in read_fields])
                                for label in labels])

    def render(tasks, inputs, outputs, batch):
        prologue = application_source(c, ((label, f"&s->data_{i}[0][0]") for i, label in enumerate(labels)))
        code = task_table(tasks, batch) + ["static void compute(struct bus *s, unsigned n, int ref, __u64 *finish) {",
                                           "    (void)ref;"]
        for i, (task, group) in enumerate(zip(tasks, groups)):
            code.append(f"    if (n % {task.period} == {task.phase}) {{")
            for channel, pointer, _, _ in inputs[i]:
                field = read_fields[labels[channel], group["job"]]
                code.append(f"        {field}=(double*){pointer};")
            for channel, setup, pointer, _ in outputs[i]:
                code.extend(setup)
                code.append(f"        {write_fields[labels[channel]]}=(double*){pointer};")
            code.append(f'        {group["task"]}();')
            code.extend(prepared_lines(outputs[i], task, i))
        return prologue + "\n".join(code + ["}", ""])

    return normalized, render


def emit_versioned(plan, target, arm, budget, pool_limit, source_root, *, optimize=False, reuse_only=False,
                   feedback=None, guard_budget_ns=0, max_cycles=None, rt_model=None):
    if max_cycles is None:
        max_cycles = MAX_CYCLES
    if type(max_cycles) is not int or not 1 <= max_cycles <= 1000000:
        raise ValueError("max_cycles must be 1..1000000")
    rosace = "rosace" in plan
    render_jobs = job_source
    if rosace:
        plan, render_jobs = rosace_graph(plan, source_root)
    if rosace and optimize and arm == "irq-budget" and not reuse_only:
        # rosace_graph validated the complete plan against the source above.
        # Preserve adapter observability, no eliminated reads or label packing.
        from .let_joint_pass import LETJointPass
        from .versioned_let import LETGraph
        tasks, channels, contract = LETJointPass(
            arm, budget, pool_limit, feedback, guard_budget_ns=guard_budget_ns, rt_model=rt_model
        ).run(LETGraph.parse(plan))
        if (contract["version_reuse"]["eliminated_captures"] or
                any(r["input_access"] != "capture" for r in contract["read_versions"])):
            raise ValueError("ROSACE adapter must sample every application input")
    else:
        tasks, channels, contract = compile_plan(plan, arm, budget, pool_limit,
                                                 optimize=optimize, reuse_only=reuse_only, feedback=feedback,
                                                 guard_budget_ns=guard_budget_ns, rt_model=rt_model)
    _, exchange, trace, inputs, outputs = channel_code(tasks, channels, contract)
    mode = 1 if arm == "thread-copy" else 3
    batch = contract["batch_us"]
    header = f"""#pragma once
#define PERIOD {batch * 1000}ULL
#define ROSACE_CPU {CPU}
#define ROSACE_MAX_CYCLES {max_cycles}
#define ROSACE_HYPERPERIOD_CYCLES {contract['hyperperiod_batches']}
#define ROSACE_MODE_COUNT 5
#define KF_STUDY_MODE {mode}
"""
    exchange_text = header + "\n".join(exchange) + "\n"
    plan_text = json.dumps(plan, sort_keys=True, separators=(",", ":"))
    descriptor = dict(
        schema_version=1, workload="rosace" if rosace else "versioned_let", mode=mode,
        optimization=dict(policy=contract["policy"], contract_sha256=hashlib.sha256(
            json.dumps(contract, sort_keys=True, separators=(",", ":")).encode()).hexdigest()),
        host_abi=dict(version=HOST_ABI_VERSION,
                      plan_sha256=hashlib.sha256(plan_text.encode()).hexdigest(),
                      layout_sha256=hashlib.sha256(exchange_text.encode()).hexdigest()),
        target=dict(cpu=CPU, max_cycles=max_cycles, batch_ns=batch * 1000,
                    hyperperiod_cycles=contract["hyperperiod_batches"]),
        trace=dict(format=f"<{len(TRACE_TIMESTAMPS)+1+len(trace)}Q",
                   timestamps=[*TRACE_TIMESTAMPS, "callback_ns"], signals=list(range(len(trace)))),
    )
    # Check all template assumptions before creating any output.
    kernel = kernel_source()
    runner = runner_source(trace, contract.get("entry_guard"))
    makefile = (HOST / "Makefile").read_text(encoding="utf-8")
    if not rosace:
        makefile = replace_template(makefile, {" jobs.c.inc app.h ": " jobs.c.inc "})
    jobs = render_jobs(tasks, inputs, outputs, batch)
    target.mkdir(parents=True, exist_ok=False)
    emit_host_abi(descriptor, target)
    emit_trace_abi(descriptor, target)
    (target / "exchange.h").write_text(exchange_text, encoding="utf-8")
    (target / "jobs.c.inc").write_text(jobs, encoding="utf-8")
    if "phase_search" in contract.get("rt_analysis",{}):
        search=contract["rt_analysis"]["phase_search"]
        request=dict(kind="guard_calibration_request_v1",plan_sha256=feedback["plan_sha256"],
                     contract_sha256=feedback["contract_sha256"],
                     model_sha256=contract["rt_analysis"]["model_sha256"],
                     opportunities=feedback["opportunities"],**search)
        (target/"guard_search.json").write_text(json.dumps(request,indent=2)+"\n",encoding="utf-8")
    if rosace:
        (target / "app.h").write_text(application_header(source_root), encoding="utf-8")
    for name, source in (("kf_rosace.c", kernel), ("run.c", runner), ("Makefile", makefile)):
        (target / name).write_text(source, encoding="utf-8")
    for name, value in (("plan.json", plan), ("measurement.json", descriptor), ("versioned_contract.json", contract)):
        (target / name).write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")
    return contract
