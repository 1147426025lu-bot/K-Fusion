#!/usr/bin/env bash
# 同核干扰定位：5 档工作集（none/reg/l1/l2/dram）× C 臂 5 轮 + A 臂 3 轮
export REUSE_BUILD=/home/pi/kfusion_results/four_arms_load
export OUT=/home/pi/kfusion_results/sat_probe
export A_TIERS="none l1_32k"
export REPS_C=5
export REPS_A=3
export DURATION=60
export KF_WARMUP=10
export TIER_OVERHEAD=60
exec bash "/home/pi/K-Fusion/kfusion/scripts/run_sat_probe__同核干扰定位.sh"
