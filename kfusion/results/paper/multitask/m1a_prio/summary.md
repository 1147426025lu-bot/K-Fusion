# M1a dispatch 顺序重排前后对照（late/exec，µs）

两臂唯一差异：`-DMT_LEGACY_PRIO`（旧顺序 watchdog< sensor）。
late = dispatch−release；exec = finish−dispatch。

## legacy（3 轮）

| job | late p50 | late p99 | late p99.9 | late max | exec p50 | exec p99 | exec max |
|---|---|---|---|---|---|---|---|
| supervisor | 11.08 | 13.80 | 34.82 | 62.14 | 0.13 | 0.18 | 1.93 |
| watchdog | 11.62 | 18.02 | 35.13 | 62.41 | 0.17 | 0.30 | 3.26 |
| sensor_fusion | 11.37 | 17.57 | 34.10 | 60.55 | 0.26 | 0.70 | 2.78 |
| pid_control | 11.28 | 16.69 | 32.85 | 45.17 | 0.33 | 0.80 | 2.83 |
| alarm_log | 11.87 | 18.93 | 37.22 | 42.72 | 1.35 | 13.39 | 122.52 |
| stats_heap | 13.52 | 33.56 | 135.56 | 135.56 | 0.91 | 3.35 | 84.94 |

## rm（3 轮）

| job | late p50 | late p99 | late p99.9 | late max | exec p50 | exec p99 | exec max |
|---|---|---|---|---|---|---|---|
| supervisor | 11.16 | 12.50 | 28.86 | 56.78 | 0.13 | 0.17 | 1.65 |
| watchdog | 11.39 | 16.47 | 28.52 | 57.50 | 0.24 | 0.39 | 3.28 |
| sensor_fusion | 12.38 | 17.70 | 31.49 | 59.31 | 0.22 | 0.33 | 0.93 |
| pid_control | 11.59 | 16.98 | 25.57 | 39.82 | 0.26 | 0.57 | 1.30 |
| alarm_log | 12.69 | 17.95 | 22.20 | 32.82 | 1.37 | 8.67 | 110.00 |
| stats_heap | 14.15 | 19.96 | 113.35 | 113.35 | 0.78 | 2.67 | 86.15 |

## RM 臂 exec max vs let_ns（提交期限）

| job | exec max | let_ns | 余量 |
|---|---|---|---|
| supervisor | 1.6 | 800 | 485.4× |
| watchdog | 3.3 | 2000 | 610.1× |
| sensor_fusion | 0.9 | 3000 | 3239.7× |
| pid_control | 1.3 | 5000 | 3858.0× |
| alarm_log | 110.0 | 15000 | 136.4× |
| stats_heap | 86.1 | 30000 | 348.2× |
