from pathlib import Path
import csv,re
import hashlib,json,sys
root=Path(sys.argv[1]).resolve()
log=(root/'run.log').read_text()
assert 'complete' in log
times=[float(l.split()[1]) for l in log.splitlines() if re.match(r'^data/[12]-\d+-\d \d+\.',l)]
hack=(root/'hack.log').read_text().splitlines()
starts=[float(l) for l in hack if re.fullmatch(r'\d{10}\.\d+',l)]
cases=[]
for b in (64,1024,4096,16384,65536,262144):
 for m in range(3):
  marker=root/f'{b}-{m}.skipped'
  if marker.exists():
   assert m==1 and 'IRQ copy budget exceeded:' in marker.read_text()
  else:
   cases.append((b,m))
assert len(times)==2*len(cases) and starts[0]<times[0] and starts[-1]>times[-1]+2.05
assert len(starts)==sum(l.startswith('Time:') for l in hack)
print("hackbench batches",len(starts),"max start gap",max(y-x for x,y in zip(starts,starts[1:])))
for b,m in cases:
  path=root/f'{b}-{m}'
  c=json.loads((path/'contract.json').read_text())
  assert c['mode']==m and c['plan']['block']['bytes']==b and c['slots']==3
  generated=(path/'block_io.h').read_text()
  assert (('memcpy' in generated) or ('copy_with_budget' in generated))==(m!=2)
  assert hashlib.sha256((path/'kf_wave.ko').read_bytes()).hexdigest() in log

rows=[]
hdr='round bytes mode frames write_ns read_ns callback_ns service_ns probe_us write_out read_out slow_frames peaks'.split()
for r in (1,2):
 for b,m in cases:
   f=root/'data'/f'{r}-{b}-{m}'
   if f.with_suffix('.budget').exists():
    budget=dict(x.split('=') for x in f.with_suffix('.budget').read_text().split())
    assert budget['over']=='0' and budget['delivered']=='200', f
   lines=f.with_suffix('.txt').read_text().splitlines()
   assert len(lines)==201 and lines[0]==f'mode={m} bytes={b} n=200 slow=40 bad=0 peaks=6 halt=0',f
   ct=f.with_suffix('.ct').read_text()
   assert re.search(r'P:95 I:997 C:\s+1800 ',ct),ct
   probe=int(re.search(r'Max:\s+(\d+)',ct)[1])
   ms=[]; hold=prev=-1
   for t,line in enumerate(lines[1:],1):
    at,start,w,rd,end,hard,cpu,slot,lock=map(int,line.split())
    if t==1:epoch=at
    assert at==epoch+(t-1)*10000000 and hard==int(m!=0) and cpu==3
    assert at<=start<=w<=rd and start<=end
    assert (rd<=end if m else end<=w)
    assert slot in (0,1,2) and slot not in (prev,hold)
    if t%5==0:hold=slot
    assert lock==hold
    if t%5==4:hold=-1
    prev=slot
    ms.append([w-at,rd-at,end-start,rd-start])
   rows.append([r,b,m,200,*map(max,zip(*ms)),probe,sum(p[0]>60000 for p in ms),sum(p[1]>60000 for p in ms),40,6])
def emit(name,data):
 with (root/name).open('w',newline='') as fp:
  w=csv.writer(fp);w.writerow(hdr);w.writerows(data)
emit('rounds.csv',rows)
combined=[]
for a,b in zip(rows[:len(cases)],rows[len(cases):]):
 assert a[1:3]==b[1:3]
 row=['all',*a[1:3]]+[(max if 4<=i<=8 else sum)((a[i],b[i])) for i in range(3,len(hdr))]
 combined.append(row)
 print(*row)
emit('summary.csv',combined)

