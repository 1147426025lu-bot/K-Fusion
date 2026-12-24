"""ROSACE adapter for the K-Fusion multi-task plan and IRQ emitter."""
import hashlib
import json
import re
import shutil
import sys
from pathlib import Path

if __package__:
    from .let_timing import hyperperiod_us
else:
    from let_timing import hyperperiod_us

TRACE_TIMESTAMPS = ("due", "irq", "begin", "pub", "cap", "finish")
CONTROL_SIGNALS = ("va", "az", "q", "vz", "h", "delta_thc", "delta_ec")
CPU = 3
MAX_CYCLES = 120_000
HOST_ABI_VERSION = 1
BUS_LAYOUT = """struct bus {
    __u64 slot[17][4], input[19], result[17];
    __u8 live[17], snapshot[19], pending[17];
    __u32 done;
    __u64 deadline, start, write_end, read_end, entered;
};
"""
MODE_LABELS = (
    "计算线程复制", "集中服务线程复制", "集中服务线程零拷贝",
    "硬中断复制", "硬中断零拷贝",
)


def measurement_contract(plan):
    batch_us = plan["meta"]["period_us"]
    labels = plan["rosace"]["labels"]
    return {
        "schema_version": 1,
        "workload": "rosace",
        "host_abi": {
            "version": HOST_ABI_VERSION,
            "plan_sha256": hashlib.sha256(
                json.dumps(plan, sort_keys=True, separators=(",", ":")).encode("utf-8")
            ).hexdigest(),
            "layout_sha256": hashlib.sha256(BUS_LAYOUT.encode("utf-8")).hexdigest(),
        },
        "target": {"cpu": CPU, "max_cycles": MAX_CYCLES, "batch_ns": batch_us * 1000,
                   "hyperperiod_cycles": hyperperiod_us(g["period_us"] for g in plan["groups"]) // batch_us},
        "trace": {
            "format": f"<{len(TRACE_TIMESTAMPS)}Q{len(labels)}d",
            "timestamps": list(TRACE_TIMESTAMPS),
            "signals": labels,
        },
        "tasks": [
            {"name": g["job"], "period_ns": g["period_us"] * 1000,
             "deadline_ns": g["let_us"] * 1000, "phase_ns": g["release_phase_us"] * 1000}
            for g in plan["groups"]
        ],
        "modes": [{"id": i, "group": chr(ord("A") + i), "label": name}
                  for i, name in enumerate(MODE_LABELS)],
        "control": {"signals": list(CONTROL_SIGNALS), "sample_cycles": 20_000 // batch_us},
    }


def emit_trace_abi(contract, target):
    trace = contract["trace"]
    timestamps = ", ".join(trace["timestamps"])
    nsignals = len(trace["signals"])
    size = 8 * (len(trace["timestamps"]) + nsignals)
    (target / "trace_abi.h").write_text(
        "#pragma once\n#include <linux/types.h>\n"
        # The runner copies raw payload words. Replay decodes the same bits as doubles.
        f"struct record {{ __u64 {timestamps}; __u64 values[{nsignals}]; }};\n"
        f"_Static_assert(sizeof(struct record) == {size}, \"ROSACE trace record size\");\n",
        encoding="utf-8",
    )


def emit_host_abi(contract, target):
    abi = contract["host_abi"]

    def initializer(key):
        return ", ".join(f"0x{b:02x}" for b in bytes.fromhex(abi[key]))

    declarations = """#pragma once
#include <linux/ioctl.h>
#include <linux/types.h>
#include "exchange.h"

struct kf_rosace_abi {
    __u32 version;
    __u32 bus_bytes;
    __u8 plan_sha256[32];
    __u8 layout_sha256[32];
};
struct kf_rosace_info {
    struct kf_rosace_abi abi;
    __u32 map_bytes;
    __u32 cpu;
    __u64 batch_ns;
    __u32 max_cycles;
    __u32 mode_count;
};
struct kf_rosace_start {
    struct kf_rosace_abi abi;
    __u32 mode;
    __u32 cycles;
};
_Static_assert(sizeof(struct kf_rosace_abi) == 72, "ROSACE ABI identity size");
_Static_assert(sizeof(struct kf_rosace_info) == 96, "ROSACE host descriptor size");
_Static_assert(sizeof(struct kf_rosace_start) == 80, "ROSACE start request size");

#define KF_ROSACE_GET_INFO _IOR('K', 0, struct kf_rosace_info)
#define KF_ROSACE_START _IOW('K', 1, struct kf_rosace_start)
"""
    definitions = f"""
static const struct kf_rosace_abi kf_rosace_local_abi = {{
    .version = {abi["version"]},
    .bus_bytes = sizeof(struct bus),
    .plan_sha256 = {{ {initializer("plan_sha256")} }},
    .layout_sha256 = {{ {initializer("layout_sha256")} }},
}};
"""
    (target / "host_abi.h").write_text(declarations + definitions, encoding="utf-8")


def parse(root):
    c=(root/'ROSACE_LET.c').read_text()
    labels=re.findall(r'xLetInitLabel\("[^"]+", sizeof\(double\), &(\w+)_label,  LET_COM_COPY',c)
    jobs=re.findall(r'xLetTaskCreate\( \w+, (\w+), "(\w+)", 500, 5, (\d+), (\d+), 0, CORE_\d, &(\w+)\)',c)
    edges=re.findall(r'xLetTaskRegister(Read|Write)\(&(\w+), &(\w+)_label, \(void\*\) &([\w.]+)\)',c)
    if len(labels)!=17 or len(jobs)!=11 or len(edges)!=34 or len(set(labels))!=17:
        raise ValueError("expected original ROSACE task graph")
    groups=[]
    for fn,name,t,d,handle in sorted(jobs,key=lambda row:int(row[2])):
        if name!=handle or t!=d or t not in ('5','10','20'):
            raise ValueError(name)
        groups.append(dict(job=name,task=fn,period_us=int(t)*1000,let_us=int(d)*1000,
                           release_phase_us=0,prio={5:3,10:2,20:1}[int(t)],prio_macro='MT_PRIO_'+name.upper()))
    plan=dict(version=1,meta=dict(kind='mt_jobs',platform='linux_kernel',period_us=5000),
              groups=groups,rosace=dict(labels=labels,edges=[list(e) for e in edges]))
    return c,plan

def application_header(root):
    return (root/'ROSACE_LET.h').read_text().replace('#include "let.h"','typedef unsigned UBaseType_t;')


def application_source(c, initial_bindings):
    """Keep the original math and initial conditions for either Linux emitter."""
    app=c[:c.index('#pragma')]+'''
#include <math.h>
#include <string.h>
#include "app.h"
typedef struct { void *pxData; unsigned uSize; } label_t;
'''
    app+=c[c.index('/** START USER CODE'):c.index('/* Task handles')]
    app+=c[c.index('/* Data buffers'):c.index('UBaseType_t xInitRosace_let')]
    app+='static void initial(struct bus *s){\n'
    for label, address in initial_bindings:
        app+=f'    {label}_label = (label_t){{ {address}, 8 }};\n'
    app+=c[c.index('/* Initialize global variables.'):c.index('/* Create the LET tasks.')]+'}\n'
    funcs=re.findall(r'^void v\w+_job\(void\) \{.*?^\}',c,re.M|re.S)
    if len(funcs)!=11: raise ValueError('job count')
    for f in funcs:
        if 'static double Time =' in f:
            f=f[:f.index('static double Time =')]+'}\n'
        app+=f+'\n'
    app+=re.search(r'^void InitOuputVZC\(void\) \{.*?^\}',c,re.M|re.S)[0]+'\n'
    return app


def emit_rosace(plan,root,jobs,target):
    c,expected=parse(root)
    if plan!=expected:
        raise ValueError('plan no longer matches input, regenerate')
    target.mkdir(parents=True,exist_ok=True)
    shutil.copy(jobs,target/'jobs.h')
    for name in ['kf_rosace.c','run.c','Makefile','test.sh','test_host_abi.c']:
        shutil.copy(root/name,target/name)
    contract = measurement_contract(plan)
    emit_trace_abi(contract, target)
    emit_host_abi(contract, target)
    (target / "measurement.json").write_text(
        json.dumps(contract, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
    )
    (target/'app.h').write_text(application_header(root))
    labels=plan['rosace']['labels']
    app=application_source(c, ((label, f'&s->slot[{i}][0]') for i,label in enumerate(labels)))
    hdr=f'''#pragma once
#include <linux/types.h>
#define PERIOD {contract["target"]["batch_ns"]}ULL
#define ROSACE_CPU {CPU}
#define ROSACE_MAX_CYCLES {MAX_CYCLES}
#define ROSACE_HYPERPERIOD_CYCLES {contract["target"]["hyperperiod_cycles"]}
#define ROSACE_MODE_COUNT {len(MODE_LABELS)}
''' + BUS_LAYOUT
    app+='static const struct task_timing task_timing[] = {\n'
    for g in plan['groups']:
        app+=f'    {{"{g["job"]}", {g["period_us"]//5000}, {g["let_us"]*1000}ULL}},\n'
    app+='};\n#define ROSACE_TASKS (sizeof(task_timing)/sizeof(task_timing[0]))\n'
    app+='static void compute(struct bus *s,unsigned n,int ref,__u64 *finished_at){\n'
    reads,writes,consumers={}, {}, {}
    for rw,j,l,field in plan['rosace']['edges']:
        i=labels.index(l)
        if rw=='Read':
            consumers.setdefault(i,[]).append(len(reads))
            reads[field]=(j,i,len(reads))
        else:
            if i in writes: raise ValueError('duplicate writer')
            writes[i]=(j,field)
    if len(reads)!=19 or len(writes)!=15 or max(map(len,consumers.values()))>2:
        raise ValueError('slot count')
    pub,cap=[],[]
    for job_index,g in enumerate(plan['groups']):
        j=g['job']
        check='if (!(n % '+str(g['period_us']//5000)+')) {'
        app+='    '+check+'\n'
        pub.append(check)
        cap.append(check)
        for f,(reader,i,k) in reads.items():
            if j!=reader: continue
            cap.append(f'    if (ref) s->snapshot[{k}]=s->live[{i}]; else s->input[{k}]=s->slot[{i}][0];')
            app+=f'        {f}=(double*)(ref ? &s->slot[{i}][s->snapshot[{k}]] : &s->input[{k}]);\n'
        for i,(writer,f) in writes.items():
            if j!=writer: continue
            pub.append(f'    if (ref) s->live[{i}]=s->pending[{i}]; else s->slot[{i}][0]=s->result[{i}];')
            busy=' | '.join([f'(1u<<s->live[{i}])']+[f'(1u<<s->snapshot[{k}])' for k in consumers.get(i,[])])
            app+=f'        if (ref) s->pending[{i}]=__builtin_ctz(15u & ~({busy}));\n'
            app+=f'        {f}=(double*)(ref ? &s->slot[{i}][s->pending[{i}]] : &s->result[{i}]);\n'
        app+=f'        {g["task"]}();\n'
        app+=f'        if (finished_at) finished_at[{job_index}]=stamp();\n    }}\n'
        pub.append('}')
        cap.append('}')
    for name,body in [('publish',pub),('capture',cap)]:
        hdr+=f'static inline void {name}(struct bus *s,unsigned n,int ref){{\n'+'\n'.join(body)+'\n}\n'
    (target/'exchange.h').write_text(hdr)
    (target/'jobs.c.inc').write_text(app+'}\n')
    (target/'plan.json').write_text(json.dumps(plan,indent=2))

if __name__=='__main__':
    root=Path(sys.argv[1])
    (root/'plan.json').write_text(json.dumps(parse(root)[1],indent=2)+'\n')

