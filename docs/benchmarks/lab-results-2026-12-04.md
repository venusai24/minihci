# Lab benchmark results (2026-12-04, preliminary)

Three-host lab (host1–host3, KVM guests on the laptop), shared NFS datastore from the laptop,
qcow2 overlays, CirrOS guests. Each result below is one run unless noted. No statistical weight.

## Live migration

Source: `scripts/bench_migration.py --image /var/lib/minihci/images/cirros.img`, VM `bench-mig`
(1 vCPU, 1024 MiB), 10 round trips host1 ↔ host2 (20 migrations), 0 failed.
Full table: [migration-2026-12-04.md](migration-2026-12-04.md).

- duration, median 524 ms, p90 556 ms, worst 576 ms
- downtime, median 121 ms, worst 155 ms

## HA failover

Source: `scripts/bench_ha.py --host host1 --auto-kill`, n=1. `virsh destroy host1` ran on the
laptop; the clock started just before that call. Full table: [ha-2026-12-04.md](ha-2026-12-04.md).

- 2 VMs on host1 (`dr-test5`, `bench-mig`), both running on other hosts after 53.2 s
- within the 60 s HA target

Note: the `summary unit` line in `ha-2026-12-04.md` says "from pressing Enter". That text is
written for the manual path. With `--auto-kill` the start point is the kill command.

## Site-loss acceptance (acceptance_m5)

Source: `scripts/acceptance_m5.py --vm 5 --hosts host1,host2,host3 --interval 60`, n=1. VM 5
(CirrOS, protected, 60 s interval) was on host2; host1-3 were destroyed, the VM failed over to the
laptop (DR site). Result: PASS.

- guest marker check, `data_lost_s` 24.8 s (limit: interval + 30 = 90 s)
- API `data_loss_s` 24.08 s (lower bound), `failover_ms` 1706 ms (task 186)
- failover wall time seen by the script, 5.3 s

An earlier attempt the same day failed at the failover (task 174): the laptop's image pool path
`/var/lib/minihci/images` did not exist. Fixed by the symlink `/var/lib/minihci -> /srv/minihci/primary`
on the laptop.

## Achieved RPO (bench_dr)

Source: `scripts/bench_dr.py --vm 6 --rounds 10 --write-mib 8`, n=1 run. VM 6 (`bench-mig`, CirrOS)
on host1, protection interval 60 s, 8 MiB written in the guest per round, no other disruption.
11 replicas (1 full, 10 incremental), so 10 gaps. Definition (D-036): per consecutive pair,
`finished_at` of a replica minus `snapshot_time` of the one before; the worst gap is the achieved RPO.

- achieved RPO, median 65.5 s, p90 65.9 s, worst 65.9 s, against the 90 s target (interval 60 s + 30 s slack)
- backups took about 0.6 s each (median 571.5 ms), so the gap is the 60 s interval plus the 5 s
  scheduler tick, not copy time

The scripted run above is steady state only. The API's own `achieved_rpo_s` (24 h window) can
read higher after the site-loss runs, because replication stops while the primary is down.

## Not measured

- VM creation time: no script yet.
- Scripted benchmarks were run once each. Repeat runs are needed before quoting any tail value.
