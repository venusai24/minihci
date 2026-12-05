## Setup

- date: 2026-12-04
- guest memory (MiB): 1024
- guest vcpus: 1
- hosts: host1 (id 1), host2 (id 2)
- CPU mode: libvirt default
- storage: NFS share from the laptop, qcow2 overlays, CirrOS
- migrations attempted: 20
- failed or timed out: 0
- summary unit: ms; duration_ms table below, downtime summarised separately

## Summary

- median: 523.5
- p90: 556
- worst: 576

Downtime (ms): median 121, p90 146, worst 155

## Raw

| round | task_id | task_state | src_host_id | dst_host_id | duration_ms | downtime_ms |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | 139 | succeeded | 1 | 2 | 501 | 112 |
| 2 | 140 | succeeded | 2 | 1 | 526 | 145 |
| 3 | 141 | succeeded | 1 | 2 | 504 | 118 |
| 4 | 142 | succeeded | 2 | 1 | 541 | 146 |
| 5 | 143 | succeeded | 1 | 2 | 483 | 96 |
| 6 | 144 | succeeded | 2 | 1 | 576 | 109 |
| 7 | 145 | succeeded | 1 | 2 | 570 | 146 |
| 8 | 146 | succeeded | 2 | 1 | 480 | 155 |
| 9 | 147 | succeeded | 1 | 2 | 535 | 98 |
| 10 | 148 | succeeded | 2 | 1 | 521 | 132 |
| 11 | 149 | succeeded | 1 | 2 | 504 | 111 |
| 12 | 150 | succeeded | 2 | 1 | 556 | 115 |
| 13 | 151 | succeeded | 1 | 2 | 514 | 115 |
| 14 | 152 | succeeded | 2 | 1 | 528 | 144 |
| 15 | 153 | succeeded | 1 | 2 | 517 | 124 |
| 16 | 154 | succeeded | 2 | 1 | 554 | 98 |
| 17 | 155 | succeeded | 1 | 2 | 490 | 110 |
| 18 | 156 | succeeded | 2 | 1 | 546 | 127 |
| 19 | 157 | succeeded | 1 | 2 | 533 | 140 |
| 20 | 158 | succeeded | 2 | 1 | 505 | 129 |
