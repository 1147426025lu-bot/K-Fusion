#!/usr/bin/env python3
"""逐档记录各核利用率，作为「负载确实压上了」的取证。

背景：负载只压非隔离核 0-2，测量核 CPU3 由 isolcpus 隔离。
    若只看时延数字，读者无法判断"梯度平坦"是隔离有效，还是负载根本没起来。
    这个采样器每 10 s 读一次 /proc/stat，同时记录当前档位与 stress-ng worker 数，
    跑完矩阵后可以直接对账：25% 档 cpu0-2 是否≈25%，100% 档是否≈100%，cpu3 是否≈空载。
"""
import os
import re
import subprocess
import time

OUT = "/home/pi/kfusion_results/four_arms_load/utilization_samples.csv"
LOG = "/home/pi/load4_matrix.log"


def snap():
    d = {}
    with open("/proc/stat") as fh:
        for line in fh:
            f = line.split()
            if not f or not f[0].startswith("cpu") or f[0] == "cpu":
                continue
            v = [int(x) for x in f[1:]]
            # idle + iowait 计为空闲
            d[int(f[0][3:])] = (v[3] + (v[4] if len(v) > 4 else 0), sum(v))
    return d


def tier():
    try:
        with open(LOG, errors="ignore") as fh:
            txt = fh.read()
        m = re.findall(r"负载 (\d+)%", txt)
        return int(m[-1]) if m else -1
    except OSError:
        return -1


def workers():
    try:
        out = subprocess.run(["pgrep", "-c", "stress-ng"], capture_output=True, text=True)
        return int(out.stdout.strip() or 0)
    except Exception:
        return -1


def alive():
    return subprocess.run(["pgrep", "-f", "run_let_four_arms_load"],
                          capture_output=True).returncode == 0


prev = snap()
with open(OUT, "w") as fh:
    fh.write("ts,tier_pct,stress_workers,cpu0_busy,cpu1_busy,cpu2_busy,cpu3_busy\n")

while True:
    time.sleep(10)
    cur = snap()
    row = [time.strftime("%H:%M:%S"), tier(), workers()]
    for c in range(4):
        dt = cur.get(c, (0, 0))[1] - prev.get(c, (0, 0))[1]
        di = cur.get(c, (0, 0))[0] - prev.get(c, (0, 0))[0]
        row.append(round(100.0 * (1 - di / dt), 1) if dt > 0 else "")
    prev = cur
    with open(OUT, "a") as fh:
        fh.write(",".join(str(x) for x in row) + "\n")
    if not alive():
        break
