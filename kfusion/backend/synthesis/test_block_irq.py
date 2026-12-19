"""Check code generation via the real command line."""
from pathlib import Path
import subprocess, json, tempfile, sys
root=Path(__file__).resolve().parents[2]
cli=next((root/'scripts').glob('fusion_codegen__*.py'))
def build(d,plan,reason=None):
    (d/'plan.json').write_text(json.dumps(plan))
    out=d/'out'
    p=subprocess.run([sys.executable,str(cli),str(d/'plan.json'),'--mt-irq-out',str(out)],text=True,capture_output=True)
    if reason:
        assert p.returncode and reason in p.stderr,p.stderr
        return
    assert p.returncode==0,p.stderr
    return json.loads((out/'contract.json').read_text())['slots']
with tempfile.TemporaryDirectory() as td:
    d=Path(td)
    example=root/'examples/let_block'
    (d/'signal.h').write_bytes((example/'signal.h').read_bytes())
    plan=json.loads((example/'mt_jobs.plan.json').read_text())
    assert build(d,plan)==3
    assert 'memcpy' not in (d/'out/block_io.h').read_text()
    plan['block']['slots']=2
    build(d,plan,'incompatible pool size')
    del plan['block']['slots']
    reader=plan['groups'][-1]
    reader['hold_us']=50000
    build(d,plan,'overlapping reader')
    reader['hold_us']=0
    assert build(d,plan)==2
    reader['hold_us']=40000
    plan['groups'].append(dict(reader,job='aux',prio_macro='MT_PRIO_AUX',prio=4))
    assert build(d,plan)==4
    plan['block']['policy']='irq_copy'
    assert build(d,plan)==4
    assert 'copy_with_budget' in (d/'out/block_io.h').read_text()
    assert 'memcpy' not in (d/'out/block_io.h').read_text()
    budget=json.loads((d/'out/contract.json').read_text())['irq_copy']
    assert budget['max_copy_bytes']==4*4096 and budget['budget_ns']==60_000
    # Separate the two slow readers' phases. At most two readers can coincide.
    plan['groups'][-1]['release_phase_us']=10_000
    assert build(d,plan)==4
    budget=json.loads((d/'out/contract.json').read_text())['irq_copy']
    assert budget['max_copy_bytes']==3*4096
    plan['block']['bytes']=11_440
    assert build(d,plan)==4
    plan['block']['bytes']=11_456
    build(d,plan,'IRQ copy budget exceeded')
    plan['block']['bytes']=65
    build(d,plan,'aligned to 16')
    print('pool 2/3/4, reference/copy dispatch, lifetime, size, undersized pool checks passed')
