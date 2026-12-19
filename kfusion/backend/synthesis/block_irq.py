"""Single-producer block exchange with a budget for optional hard IRQ copies."""
from itertools import combinations
from math import gcd
import json
import re
import shutil
from pathlib import Path

POLICIES = ('thread_copy', 'irq_copy', 'irq_ref')
COPY_CHUNK_BYTES = 512
DEFAULT_COPY_BUDGET_US = 60


def irq_copy_contract(size, rates, offsets, budget_us):
    # Generalized Chinese remainder theorem. A subset of readers can coincide
    # exactly when each pair's offsets agree modulo the gcd of their periods.
    readers = tuple(zip(rates, offsets))
    for count in range(len(readers), 0, -1):
        if any(all((a-b) % gcd(p,q) == 0
                   for (p,a),(q,b) in combinations(subset, 2))
               for subset in combinations(readers, count)):
            break
    copies = 1 + count  # producer to bus, then bus to each due reader
    # Admission estimate for Pi 4B. Include software overhead and clock checks.
    # The callback also checks elapsed time since entry between fixed-size copies.
    estimated_ns = 8000 + copies * (size + 256 * ((size+COPY_CHUNK_BYTES-1)//COPY_CHUNK_BYTES))
    if estimated_ns > budget_us*1000:
        raise ValueError(f'IRQ copy budget exceeded: {copies} copies / {size*copies} bytes '
                         f'estimated at {estimated_ns} ns, budget {budget_us*1000} ns; '
                         'select irq_ref or thread_copy')
    return dict(budget_ns=budget_us*1000, estimated_ns=estimated_ns,
                max_copies=copies, max_copy_bytes=size*copies, chunk_bytes=COPY_CHUNK_BYTES)

def emit_block(plan, example, jobs, target):
    cfg = plan['block']
    groups = plan['groups']
    source, *readers = groups
    size = cfg['bytes']
    mode = POLICIES.index(cfg.get('policy','irq_ref'))
    tick = source['period_us']
    if type(size) != int or not 64 <= size <= 262144 or size % 16:
        raise ValueError('block bytes must be 64..262144, aligned to 16')
    if not 1 <= len(readers) <= 8 or type(tick)!=int or not 1000 <= tick <= 1000000:
        raise ValueError('require 1..8 readers and 1..1000 ms source')
    if cfg['signal']!='signal.h' or source.get('hold_us',0):
        raise ValueError('expected signal.h and one unheld producer')
    rates, offsets, holds = [], [], []
    for g in groups:
        p, ph, h = g['period_us'], g.get('release_phase_us',0), g.get('hold_us',0)
        if not re.fullmatch('[A-Za-z_][A-Za-z0-9_]*',g['task']):
            raise ValueError('invalid callback')
        if any(type(x)!=int or x%tick for x in (p,ph,h)) or not 0<=h<p or not 0<=ph<p or p//tick>1000000:
            raise ValueError('unaligned period, phase or overlapping reader lifetime')
        if g['let_us']!=p or g.get('flags','strict')!='strict' or (g is source and ph):
            raise ValueError('synchronous producer and full-period strict LET required')
        if g is not source:
            rates.append(p//tick)
            offsets.append(ph//tick)
            holds.append(h//tick)
    if rates[0]!=1 or holds[0]!=0:
        raise ValueError('first reader must check each publication immediately')
    copy_contract = None
    if mode == 1:
        budget = cfg.get('irq_copy_budget_us', DEFAULT_COPY_BUDGET_US)
        if type(budget) != int or not 0 < budget < tick:
            raise ValueError('irq_copy_budget_us must be a positive integer below the source period')
        copy_contract = irq_copy_contract(size, rates, offsets, budget)
    elif 'irq_copy_budget_us' in cfg:
        raise ValueError('irq_copy_budget_us applies only to irq_copy')
    # At preparation time exclude the live slot plus one per outstanding reader.
    pool = 2 + sum(h>0 for h in holds)
    if cfg.get('slots',pool)!=pool:
        raise ValueError('incompatible pool size, need %d'%pool)
    target.mkdir(parents=True,exist_ok=True)
    (target/'layout.h').write_text(f"""#define PERIOD {tick*1000}ULL
#define POOL {pool}
#define READERS {len(readers)}
#define COPY_CHUNK_BYTES {COPY_CHUNK_BYTES}
#define IRQ_COPY_BUDGET_NS {copy_contract['budget_ns'] if copy_contract else 0}ULL
#define ALLOC_BLOCKS {pool if mode==2 else pool+1+len(readers)}
static const unsigned int bytes={size}, mode={mode};
""")
    code = ['''static bool prepare(unsigned int t)
{
 int i,j;
 for(i=0;i<POOL;i++){
  if(i==live)continue;
  for(j=0;j<READERS;j++)if(owner[j]==i)break;
  if(j==READERS)break;
 }
 if(i==POOL){bad++;return false;}
 next=i;''',f' for(i=0;i<bytes/2;i++) bank[next][i]={source["task"]}(t,i);',
 ''' return true;
}
static bool exchange(unsigned int t)
{
 struct row *r=&rows[t-1];
 r->hard=!!in_hardirq();r->cpu=raw_smp_processor_id();''']
    if mode != 1:
        code.append(' live=next;')
    if mode==2:
        code.append(' smp_store_release(&bus,bank[live]);')
    elif mode==1:
        code.append(' bus=mem+POOL*(bytes/2);')
        code.append(' if (!copy_with_budget(bus,bank[next],r->start)) return false;')
    else:
        code.append(' bus=mem+POOL*(bytes/2); memcpy(bus,bank[live],bytes);')
    code.append(' r->write=ktime_get_ns();')
    if mode==1:
        for i,(rate,off) in enumerate(zip(rates,offsets)):
            code.append(f' if(t%{rate}=={off} && !copy_with_budget(mem+(POOL+{i+1})*(bytes/2),bus,r->start)) return false;')
        code.append(' if (ktime_get_ns()-r->start > IRQ_COPY_BUDGET_NS) return false;')
        code.append(' live=next;')
    for i,(rate,off) in enumerate(zip(rates,offsets)):
        code.append(f' if(t%{rate}=={off}){{')
        code.append(f'  owner[{i}]=live; version[{i}]=t;')
        if mode==2:
            code.append(f'  view[{i}]=smp_load_acquire(&bus);')
        else:
            code.append(f'  view[{i}]=mem+(POOL+{i+1})*(bytes/2);')
            if mode==0:
                code.append(f'  memcpy(view[{i}],bus,bytes);')
        code.append(' }')
    code.append(' r->read=ktime_get_ns(); r->slot=live;')
    code.append(' r->hold=owner[1];' if len(readers)>1 else ' r->hold=-1;')
    code.append(' return true;\n}\nstatic void consume(unsigned int t,bool last)\n{')
    for i,g in enumerate(readers):
        code.append(f""" if(owner[{i}]>=0 && (last || t-version[{i}]>={holds[i]})){{
  {g['task']}(view[{i}],version[{i}]);
  owner[{i}]=-1;
 }}""")
    code.append('}')
    (target/'block_io.h').write_text('\n'.join(code)+'\n')
    shutil.copyfile(example/'signal.h',target/'signal.h')
    shutil.copyfile(jobs,target/'jobs.h')
    shutil.copyfile(Path(__file__).with_name('block_host.c.in'),target/'kf_wave.c')
    (target/'Kbuild').write_text('obj-m := kf_wave.o\n')
    (target/'contract.json').write_text(json.dumps(dict(plan=plan,slots=pool,mode=mode,hold_ticks=holds,irq_copy=copy_contract),indent=2))

