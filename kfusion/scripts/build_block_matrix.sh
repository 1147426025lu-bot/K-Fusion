#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/.."
y=$(realpath "$1")
c=$(echo scripts/fusion_codegen*py)
python3 - "$y" <<'PY'
import sys,json,shutil
from pathlib import Path
p=Path('examples/let_block')
out=Path(sys.argv[1])
d=json.loads((p/'mt_jobs.plan.json').read_text())
shutil.copyfile(p/'signal.h',out/'signal.h')
for b in (64,1024,4096,16384,65536,262144):
 for m,policy in enumerate(('thread_copy','irq_copy','irq_ref')):
  d['block'].update(bytes=b,policy=policy)
  (out/f'{b}-{m}.json').write_text(json.dumps(d,indent=2))
PY
for p in "$y"/[0-9]*-?.json; do
 d=${p%.json}
 if ! python3 "$c" "$p" --mt-irq-out "$d" >"$d.codegen.log" 2>&1; then
  cat "$d.codegen.log"
  if grep -q '^ValueError: IRQ copy budget exceeded:' "$d.codegen.log"; then
   cp "$d.codegen.log" "$d.skipped"
   continue
  fi
  exit 1
 fi
 cat "$d.codegen.log"
 rm -f "$d.skipped"
 make -s -C /lib/modules/$(uname -r)/build M="$d" modules
 sha256sum "$d/kf_wave.ko"
done
