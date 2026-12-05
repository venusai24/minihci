# Failback probe, 2026-12-05

Source: `scripts/probe_failback.py`, owner-run on the lab. Replica dir: `/srv/minihci/replicas`.

| Q | Question | Result | Detail |
| --- | --- | --- | --- |
| P3 | laptop opens a host-written file under the replica dir | FAIL | open(/srv/minihci/replicas/mhci-fb-probe-261205025132-full.qcow2) failed after 40 s: [Errno 13] Permission denied: '/srv/minihci/replicas/mhci-fb-probe-261205025132-full.qcow2' |
| P1 | backupBegin (incremental, push) on a paused domain | PASS | {"job_none": true, "checkpoints": ["fb1", "fb2"], "incr_alloc_over_empty_bytes": 1048576, "completed_keys": ["disk_processed", "disk_remaining", "disk_total", "operation", "success", "time_elapsed", "type"], "domain_state": 3} |
| P3 | laptop opens a host-written file under the replica dir | FAIL | open(/srv/minihci/replicas/mhci-fb-probe-261205025132-inc1.qcow2) failed after 40 s: [Errno 13] Permission denied: '/srv/minihci/replicas/mhci-fb-probe-261205025132-inc1.qcow2' |
| P2 | a synced guest marker written just before the pause is in the incremental | PASS | {"marker": "4e401c7c48f840f8bc4d58243c8e0a31", "found_in_booted_chain": true, "qemu_img_rc": 0, "qemu_img_out": "Images are identical.", "qemu_img_identical": true} |
