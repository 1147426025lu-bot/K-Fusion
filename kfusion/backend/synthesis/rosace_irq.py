"""ROSACE adapter for the K-Fusion multi-task plan and IRQ emitter."""
import json, math, re, shutil, sys
from pathlib import Path

TRACE_TIMESTAMPS = ("due", "irq", "begin", "pub", "cap", "finish")
CONTROL_SIGNALS = ("va", "az", "q", "vz", "h", "delta_thc", "delta_ec")
CPU = 3
MAX_CYCLES = 120_000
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
        "target": {"cpu": CPU, "max_cycles": MAX_CYCLES, "batch_ns": batch_us * 1000,
                   "hyperperiod_cycles": math.lcm(*(g["period_us"] // batch_us for g in plan["groups"]))},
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

def emit_rosace(plan,root,jobs,target):
    c,expected=parse(root)
    if plan!=expected:
        raise ValueError('plan no longer matches input, regenerate')
    target.mkdir(parents=True,exist_ok=True)
    shutil.copy(jobs,target/'jobs.h')
    for name in ['kf_rosace.c','run.c','Makefile','test.sh']:
        shutil.copy(root/name,target/name)
    contract = measurement_contract(plan)
    emit_trace_abi(contract, target)
    (target / "measurement.json").write_text(
        json.dumps(contract, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
    )
    h=(root/'ROSACE_LET.h').read_text().replace('#include "let.h"','typedef unsigned UBaseType_t;')
    (target/'app.h').write_text(h)
    # Keep original init and math. Platform startup, serial output and LED end condition are replaced.
    app=c[:c.index('#pragma')]+'''
#include <math.h>
#include <string.h>
#include "app.h"
typedef struct { void *pxData; unsigned uSize; } label_t;
'''
    app+=c[c.index('/** START USER CODE'):c.index('/* Task handles')]
    app+=c[c.index('/* Data buffers'):c.index('UBaseType_t xInitRosace_let')]
    app+='static void initial(struct bus *s){\n'
    labels=plan['rosace']['labels']
    for i,l in enumerate(labels):
        app+=f'    {l}_label = (label_t){{ &s->slot[{i}][0], 8 }};\n'
    app+=c[c.index('/* Initialize global variables.'):c.index('/* Create the LET tasks.')]+'}\n'
    funcs=re.findall(r'^void v\w+_job\(void\) \{.*?^\}',c,re.M|re.S)
    if len(funcs)!=11: raise ValueError('job count')
    for f in funcs:
        if 'static double Time =' in f:
            f=f[:f.index('static double Time =')]+'}\n'
        app+=f+'\n'
    app+=re.search(r'^void InitOuputVZC\(void\) \{.*?^\}',c,re.M|re.S)[0]+'\n'
    hdr=f'''#include <linux/types.h>
#define PERIOD {contract["target"]["batch_ns"]}ULL
#define ROSACE_CPU {CPU}
#define ROSACE_MAX_CYCLES {MAX_CYCLES}
''' + '''struct bus {
    __u64 slot[17][4], input[19], result[17];
    __u8 live[17], snapshot[19], pending[17];
    __u32 done, mode;
    __u64 deadline, start, write_end, read_end, entered;
};
'''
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

