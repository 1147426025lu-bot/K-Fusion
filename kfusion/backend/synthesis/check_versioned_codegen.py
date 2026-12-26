"""Compare generated C executions including late producer jobs and startup."""
from pathlib import Path
import argparse
import json
import subprocess
import sys
import tempfile


def exercise(root, cc):
    sys.path.insert(0, str(root))
    from backend.synthesis.versioned_irq import emit_versioned
    from backend.synthesis.versioned_let import ARMS, Budget, MAX_POOL_BYTES
    plans = root / "examples/versioned_let"
    mixed = dict(batch_us=1000, tasks=[
        dict(name="A", period_us=5000, phase_us=4000, let_us=3000),
        dict(name="B", period_us=1000, let_us=1000),
        dict(name="C", period_us=2000, phase_us=1000, let_us=2000),
        dict(name="D", period_us=7000, phase_us=1000, let_us=1000),
    ], channels=[
        dict(name="from_A", producer="A", readers=["B", "C", "D"], bytes=8192),
        dict(name="from_B", producer="B", readers=["B", "C"], bytes=8),
        dict(name="from_C", producer="C", readers=["D"], bytes=8, reuse=False),
        dict(name="from_D", producer="D", readers=["C"], bytes=256),
        dict(name="constant", producer=None, readers=["B", "D"], bytes=8),
    ])
    graphs = {p.stem: json.loads(p.read_text()) for p in plans.glob("*.json")}
    graphs["mixed"] = mixed
    graphs["staggered"] = dict(batch_us=1000, tasks=[
        dict(name="A", period_us=2000, let_us=2000),
        dict(name="B", period_us=4000, let_us=3000),
        dict(name="C", period_us=4000, phase_us=2000, let_us=1000),
        dict(name="D", period_us=4000, let_us=3000),
    ], channels=[
        dict(name="a", producer="A", readers=["B", "C", "D"], bytes=16),
        dict(name="b", producer="B", readers=[], bytes=8),
        dict(name="c", producer="C", readers=[], bytes=8),
        dict(name="d", producer="D", readers=[], bytes=8),
    ])
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        (base / "linux").mkdir()
        (base / "linux/types.h").write_text(
            "#include <stdint.h>\ntypedef uint64_t __u64; typedef uint32_t __u32; typedef uint8_t __u8;\n")
        for name, plan in graphs.items():
            for arm in ARMS:
                results = []
                for index, flags in enumerate(({}, dict(reuse_only=True), dict(optimize=True))):
                    target = base / f"{name}-{arm}-{index}"
                    emit_versioned(plan, target, arm, Budget(20000), MAX_POOL_BYTES, None, **flags)
                    source = (target / "run.c").read_text()
                    # Use the generated observation expressions plus the job outputs on every tick.
                    trace = [line for line in source.splitlines() if "r->values[" in line]
                    assert len(trace) == 2 * len(plan["channels"]) + sum(len(c["readers"]) for c in plan["channels"]) + 1
                    code = HARNESS.replace("TRACE_STATEMENTS", "\n".join(trace)).replace("TRACE_WORDS",str(len(trace)))
                    (target / "test.c").write_text(code)
                    exe = target / "test.exe"
                    subprocess.run([cc, "-I", str(base), str(target / "test.c"), "-o", str(exe)], check=True)
                    results.append(subprocess.check_output([str(exe)]))
                if len(set(results)) != 1:
                    raise AssertionError((name, arm))
                print(name, arm, "300 batches equal", flush=True)


HARNESS = r"""
#include <stdio.h>
#include <stdlib.h>
#include "exchange.h"
static __u64 now;
static __u64 stamp(void) { return now; }
struct task_timing {const char *name; unsigned period,phase,let; __u64 deadline;};
#include "jobs.c.inc"
struct trace { __u64 values[TRACE_WORDS]; };
int main(void) {
    struct bus *b=calloc(1,sizeof(*b));
    struct trace storage, *r=&storage;
    unsigned n;
    if (!b) return 1;
    initial(b);
    for(n=0;n<300;n++) {
        b->deadline=(n+1)*PERIOD;
        if (n) publish(b,n,0);
        capture(b,n,0);
        TRACE_STATEMENTS
        if(b->corrupt) return 2;
        if(fwrite(r,sizeof(*r),1,stdout)!=1) return 3;
        now=b->deadline+100;
        compute(b,n,0,NULL);
        if(n==4 || n==19 || n==24 || n==50 || n==69 || n==100)
            b->ready_ns[0]=now+100*PERIOD;
    }
    free(b);
    return 0;
}
"""


if __name__ == "__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("cc", nargs="?", default="cc")
    args=parser.parse_args()
    exercise(Path(__file__).resolve().parents[2], args.cc)
