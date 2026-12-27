"""Check complete versioned ROSACE traces with the archived ONERA tool."""
import argparse
import csv
import gzip
import hashlib
import json
import struct
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from analyze_rosace_600 import CHECKER_SHA, REFERENCE_SHA, LEGACY_SPEC, require


def validate(root, checker, out, arm):
    b = root / "build" / "rosace" / arm
    meta = json.loads((b/"measurement.json").read_text())
    plan = json.loads((b/"plan.json").read_text())
    require(meta["workload"] == "rosace" and meta["target"]["batch_ns"] == LEGACY_SPEC.period_ns,
            "expected 5 ms ROSACE")
    require([c["name"] for c in plan["channels"]] ==
            "h az vz q va hf azf vzf qf vaf vz_c h_c va_c delta_thc delta_ec t delta_e".split(),
            "wrong signal order")
    trace = struct.Struct(meta["trace"]["format"])
    raw = gzip.decompress((root/"formal"/"r1"/"rosace"/arm/"trace.bin.gz").read_bytes())
    require(len(raw) == trace.size*(LEGACY_SPEC.cycles+1), "partial ROSACE trace")
    digest = hashlib.sha256()
    published = []
    pack = struct.Struct("<17Q")
    for n, rec in enumerate(trace.iter_unpack(raw)):
        signal_bytes = pack.pack(*rec[7:41:2])
        digest.update(signal_bytes)
        if n and (n-1)%4 == 0:
            values = LEGACY_SPEC.signals.unpack(signal_bytes)
            published.append([(n-1)/200, *[values[i] for i in LEGACY_SPEC.control_indices]])
    require(len(published)==30000,"bad 50 Hz sample count")
    samples = out/(arm+".csv")
    with samples.open("w", newline="", encoding="ascii") as f:
        f.write("# t_s,Va,az,q,Vz,h,delta_thc,delta_ec\n")
        csv.writer(f).writerows(published)
    output = subprocess.check_output([sys.executable,str(checker),"--check-flight-mode","LevelChange",str(samples)],
                                     text=True,encoding="utf-8")
    (out/(arm+".txt")).write_text(output,encoding="utf-8")
    h = [p[5] for p in published]
    last_out = max((i for i,x in enumerate(h) if abs(x-11000)>50),default=-1)
    p2 = (max(h)-h[-1])/10
    p4 = abs(11000-h[-1])/10
    return dict(arm=arm,signal_sha256=digest.hexdigest(),reference_match=digest.hexdigest()==REFERENCE_SHA,
                onera_pass=output.count("True")==2 and p2<10 and p4<5,
                P2_pct=p2,P4_pct=p4,altitude_peak_m=max(h),altitude_final_m=h[-1],
                settle_50m_s=(last_out+1)/50 if last_out<len(h)-1 else None,
                max_airspeed_error_mps=max(abs(p[1]-230) for p in published))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("root",type=Path)
    ap.add_argument("checker",type=Path)
    ap.add_argument("out",type=Path)
    args = ap.parse_args()
    require(hashlib.sha256(args.checker.read_bytes()).hexdigest()==CHECKER_SHA,"unknown checker")
    args.out.mkdir(parents=True,exist_ok=False)
    rows = [validate(args.root,args.checker,args.out,a) for a in ("baseline","guard80","auto")]
    with (args.out/"control.csv").open("w",newline="") as f:
        writer = csv.DictWriter(f,fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    require(all(r["onera_pass"] and r["reference_match"] for r in rows),"inspect control.csv")
