"""Lower the W5 plan and versioned cell accesses to one pinned IRQ schedule."""
import json
import math
from pathlib import Path
import re
import runpy
import shutil

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
BODIES = {
    "mt_supervisor_job": "supervisor",
    "let_wrap_sensor": "task_sensor_fusion",
    "let_wrap_pid": "task_pid_control",
    "let_wrap_watchdog": "task_watchdog_poll",
    "let_wrap_alarm": "task_alarm_log",
    "let_wrap_stats": "task_stats_heap",
}


def lower_tasks(text):
    # Keep W5 arithmetic and logging in process context. Only the worker sees
    # the private frame that replaces the task's original mutex-protected I/O.
    body = text[text.index("static plc_fix32_t g_sensors"):]
    body = re.sub(r"#if MT_INJECT_[^\n]*\n.*?#endif", "", body, flags=re.S)
    body = re.sub(r"\s*pthread_mutex_(un)?lock\(&g_state_lock\);", "", body)
    body = body.replace("PLC_FIX32((double)((int)(g_mt_tick % 5) - 2))",
                        "tick_drift(g_mt_tick)")
    body = re.sub(r"PLC_FIX32\((\d+(?:\.\d+)?)\)",
                  lambda m: str(int(float(m[1]) * (1 << 32) + 0.5)) + "LL", body)
    if "PLC_FIX32(" in body or "double" in body or "pthread_" in body:
        raise ValueError("unhandled W5 expression")
    body = re.sub(r"^void (task_\w+)\(void\)", r"static void \1(void)", body, flags=re.M)
    body = body.replace("printf(\"mt:", "log_line(\"mt:")
    body = body.replace("malloc(128)", "kmalloc(128, GFP_KERNEL)").replace("free(buf)", "kfree(buf)")
    return body


def emit(plan, example, jobs_header, target, commit):
    groups = plan["groups"]
    wrappers = [g["task"] for g in groups]
    if len(groups) != 6 or set(wrappers) != set(BODIES):
        raise ValueError("this backend requires the six W5 callbacks")
    if len({g["job"] for g in groups}) != 6 or not all(
            re.fullmatch("[A-Za-z_][A-Za-z_0-9]*", g["job"]) for g in groups):
        raise ValueError("job names must be unique identifiers")
    def source(part):
        return next(example.glob("plc_multitask_" + part + "__*.c")).read_text(encoding="utf8")
    tasks = source("tasks")
    extract = runpy.run_path(str(next((ROOT / "ir").glob("mt_contract__*.py"))))
    kernel_table = jobs_header.read_text(encoding="utf8").replace("mt_let_jobs__kernel[", "mt_let_jobs[")
    contract = extract["build_contract"](source("scheduler") + "\n" + kernel_table, tasks, source("demo"))
    cells = sorted({e["var"] for e in contract["edges"]})
    if set(cells) != {"g_fused_temp", "g_pid_output", "g_alarm_active"}:
        raise ValueError("unexpected W5 cell set")
    period = math.lcm(*(g["period_us"] for g in groups))
    if period > 1000000 or period < 1000 or min(g["period_us"] for g in groups) < 1000:
        raise ValueError("W5 hyperperiod must fit 1 s and task periods must be >= 1 ms")
    events = {}
    def slot(at):
        return events.setdefault(at, [0, 0])
    jobs = []
    for i, g in enumerate(groups):
        name = g["job"]
        p, phase = g["period_us"], g["release_phase_us"]
        if not 0 <= phase < p or not 0 < g["let_us"] <= p:
            raise ValueError("invalid phase or budget for " + name)
        io = contract["io"][name]
        def mask(kind):
            return sum(1 << k for k, cell in enumerate(cells) if cell in io[kind])
        reads, writes = mask("reads"), mask("writes")
        def limit(k):
            value = g.get(k, 0)
            return value["linux_kernel"] if isinstance(value, dict) else value
        read_end = limit("let_read_us")
        lo, hi = limit("let_write_min_us"), limit("let_write_us")
        if bool(reads) != bool(read_end) or bool(writes) != bool(hi):
            raise ValueError("I/O and windows differ for " + name)
        if writes and not (0 < lo <= commit <= hi <= g["let_us"] and phase + commit < p):
            raise ValueError("commit outside W5 kernel window for " + name)
        jobs.append('    {"%s", %s, %d, %d, %d, %d, %d, %d, %d},' % (
            name, BODIES[g["task"]], reads, writes, g["prio"], read_end, lo, hi, g["let_us"]))
        for at in range(phase, period, p):
            slot(at)[0] |= 1 << i
            if writes:
                slot(at + commit)[1] |= 1 << i
    times = sorted(events)
    if min(b-a for a,b in zip(times, times[1:]+[times[0]+period])) < 20:
        raise ValueError("time slots closer than 20 us")
    count = sum((int(bool(contract["io"][g["job"]]["reads"])) +
                 int(bool(set(contract["io"][g["job"]]["writes"]) & set(cells)))) *
                (period // g["period_us"]) for g in groups)
    lines = [f"#define HYPER_US {period}", f"#define IO_PER_HYPER {count}",
             f"#define COMMIT_US {commit}", "enum cell_id { " + ", ".join(cells) + ", NCELLS };"]
    schedule = ["static const struct task_def defs[] = {", *jobs, "};",
                "static const struct timer_slot slots[] = {"]
    schedule.extend("    {%d, %d, %d}," % (t, *events[t]) for t in times)
    schedule.append("};")
    outputs = {"layout.h": "\n".join(lines), "schedule.h": "\n".join(schedule),
               "compute.h": lower_tasks(tasks), "Kbuild": "obj-m := kf_mt_irq.o",
               "contract.json": json.dumps(contract, ensure_ascii=False, indent=2)}
    target.mkdir(parents=True, exist_ok=True)
    for name, contents in outputs.items():
        (target / name).write_text(contents + "\n", encoding="utf8")
    shutil.copyfile(HERE / "mt_irq_host.c", target / "kf_mt_irq.c")
    print(f"W5: {len(groups)} jobs, {len(times)} slots/{period} us, {count} I/O batches, commit +{commit} us")

