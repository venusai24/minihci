# MiniHCI reference

MiniHCI is a small hyperconverged-infrastructure control plane. It manages KVM virtual machines
on a handful of hosts that share one NFS datastore: placement, power operations, live migration,
automatic restart of VMs from a dead host, and a CPU-based rebalancer. Everything is driven
through a REST API and a thin CLI.

Status: the API, the task engine, the worker, the libvirt driver, HA and the CLI are built. The
web dashboard (`ui/`) is not built yet. The disaster-recovery milestone is not started.

Spec: [PRD](PRD.md). Decisions: [docs/decisions.md](decisions.md).

## Architecture

```
CLI / REST client
      |
   FastAPI  ----  writes a task row, returns 202 + task_id
      |
 PostgreSQL  (tasks, step log, vms, hosts, host_metrics, ...)
      |
   worker    (claims tasks with FOR UPDATE SKIP LOCKED, per-target pg_advisory_xact_lock,
      |       heartbeats, reconciler, metrics collector, rebalancer)
 HostDriver  (FakeDriver for tests, LibvirtDriver for real hosts)
      |
   hosts  --  shared NFS datastore (disk images)
```

- The API never calls libvirt. Every mutating endpoint writes a task and returns 202.
- All host access goes through the `HostDriver` interface. Tests use `FakeDriver`.
- Every task step checks actual state before acting, and steps are recorded in the database
  before and after they run, so a restarted worker resumes or rolls back.
- Hosts are libvirt hosts reached over `qemu+ssh://`. VM disks are qcow2 overlays on NFS, so a
  VM can be started or migrated on any host that mounts the share.

## Run it on another machine

```
git clone <your-repo-url> minihci && cd minihci
uv sync
bash scripts/dev-db.sh        # starts PostgreSQL in a podman container
uv run alembic upgrade head
uv run pytest -q -m "not real_hosts"
```

See the quick start below to start the API and worker.

## Quick start (FakeDriver, no real hosts)

Needs Python 3.12, [uv](https://docs.astral.sh/uv/) and podman (for PostgreSQL).

```
uv sync
bash scripts/dev-db.sh                       # PostgreSQL 17 on :5433 (podman)
uv run alembic upgrade head                  # create the schema
MINIHCI_FAKE_STATE_FILE=/tmp/minihci-fake.json uv run python -m minihci.worker_main &
MINIHCI_FAKE_STATE_FILE=/tmp/minihci-fake.json uv run python -c \
  "import uvicorn; from minihci.app import create_app; from minihci.config import Settings; \
   uvicorn.run(create_app(Settings()), port=8000)" &
uv run minihci hosts add host1 qemu+ssh://host1/system --wait
```

Settings are read from `MINIHCI_*` environment variables (see `src/minihci/config.py`). The
default driver is `fake`: an in-memory fake host, nothing real is touched. The state file lets
separate processes share one fake world.

## Real-host setup

[scripts/setup-hosts.sh](../scripts/setup-hosts.sh) builds the reference lab: NFS exports on the
control-plane machine, three KVM host VMs, and on each host the packages, NFS mount, SELinux
boolean, libvirtd and firewall ports for live migration. It refuses to run unless
`MINIHCI_REAL_HOSTS` is set, checks state before every step, and is meant to be read by the
owner before it is run.

Then install the libvirt extra and select the driver:

```
uv sync --extra libvirt
export MINIHCI_DRIVER=libvirt
```

Disk operations (create, check, delete an overlay) try `MINIHCI_LIBVIRT_STORAGE_URIS` in order and fall
back to the next URI after any storage error or timeout (`MINIHCI_LIBVIRT_STORAGE_TIMEOUT_S`, default 30).
The default is `["qemu:///system"]`, the NFS server machine itself; add the hosts as fallbacks (D-026):

```
export MINIHCI_LIBVIRT_STORAGE_URIS='["qemu:///system","qemu+ssh://root@host1/system","qemu+ssh://root@host2/system"]'
```

The code defaults put images under `/srv/minihci/base` and VM disks under `/srv/minihci/images`. The reference
lab keeps them under `/var/lib/minihci` instead (on the laptop that path is a symlink to `/srv/minihci/primary`),
so the worker and API need these too, or disk operations fail with `pool minihci-images targets ..., expected ...`
(a pool whose path differs is never redefined, D-026):

```
export MINIHCI_STORAGE_ROOT=/var/lib/minihci/vms MINIHCI_IMAGE_ROOT=/var/lib/minihci/images
```

Do not export these `MINIHCI_*` variables in the shell where you run `scripts/check.sh`: the default settings
are asserted by two tests. Run `unset $(env | grep -o '^MINIHCI_[A-Z_]*')` first.

Run the worker and the API from the same checkout, and restart both after you change the code: a worker
started from an old checkout keeps running the old code (an old `host.reclaim` is how the lab's host VMs were
once undefined).

### Set the NFS lease to 15 seconds

On the NFS server, set `lease-time=15` and `grace-time=15` (for example in
`/etc/nfs.conf.d/minihci.conf`). The default lease is 90 s.

This lease is the HA disk fence for hosts without a power endpoint. When a host dies, its QEMU
processes hold an image lock on the shared disk, and the NFS server only releases that lock when
the dead host's lease expires. Until then a second copy of the VM cannot start on another host.
So the restart time is bounded below by the lease, and a shorter lease means faster recovery. See
[decision D-028](decisions.md) for the limits of this approach.

### Power fencing

A host registered with a power endpoint is fenced before MiniHCI restarts its VMs elsewhere:

```
uv run minihci hosts add host1 qemu+ssh://host1/system --power-uri qemu:///system --power-id host1 --wait
uv run minihci hosts power HOST_ID --uri qemu:///system --id host1   # or add one to an existing host
```

When such a host is dead, the worker powers it off through the endpoint, confirms it is off, and
only then restarts its VMs (HA) or fails them over (DR). This fails closed: if the power endpoint
cannot be reached or does not confirm OFF, the VMs are not restarted, and they show the reason
`fence_pending` or `fence_failed`. After checking by hand that the host is really off, run
`minihci hosts fence-confirm HOST_ID --wait` to record a manual fence and let the restart go ahead.

## API

All mutating calls return `202` with a `task_id`; poll `GET /tasks/{id}`. Send an
`Idempotency-Key` header to make a retry safe.

| Method | Path | What it does |
|---|---|---|
| GET | `/healthz` | liveness |
| GET | `/metrics` | Prometheus metrics, computed from the database |
| POST | `/hosts` | register a host (task) |
| GET | `/hosts` | list hosts |
| GET | `/hosts/{host_id}/health` | heartbeat state of one host |
| DELETE | `/hosts/{host_id}` | remove a host (task; 409 if it still has VMs) |
| PUT | `/hosts/{host_id}/power` | set or change the host's power endpoint (task) |
| POST | `/hosts/{host_id}/fence/confirm` | record a manual fence after checking the host is off (task) |
| POST | `/vms` | create a VM, placed automatically or on a given host (task) |
| GET | `/vms` | list VMs |
| GET | `/vms/{vm_id}` | one VM |
| GET | `/vms/{vm_id}/migrations` | migration history of a VM |
| POST | `/vms/{vm_id}/start` | start (task) |
| POST | `/vms/{vm_id}/stop` | stop (task) |
| POST | `/vms/{vm_id}/reboot` | reboot (task) |
| POST | `/vms/{vm_id}/migrate` | live-migrate to another host (task) |
| DELETE | `/vms/{vm_id}` | delete the VM and its disk (task) |
| PUT / GET | `/vms/{vm_id}/protection` | set or read the replication policy (task on PUT; reverse direction at the DR site) |
| GET | `/vms/{vm_id}/replicas` | replicas of a VM, with `dest_site` (`dr` forward, `primary` reverse) |
| GET | `/replication` | replication status of all protected VMs |
| POST | `/vms/{vm_id}/failover` | DR failover to the DR site (task) |
| GET | `/vms/{vm_id}/failovers` | failover history |
| POST | `/vms/{vm_id}/failback` | planned failback to a primary host (task; 409 with a reason if a precondition fails) |
| GET | `/vms/{vm_id}/failbacks` | failback history (`failback_ms`, `final_sync_bytes`, `data_loss_s`) |
| GET | `/tasks` | list tasks, optional `?state=` filter |
| GET | `/tasks/{task_id}` | one task with its step log |
| GET | `/scheduler/config` | placement and rebalancer settings |
| PUT | `/scheduler/config` | change them (task) |

## CLI

The `minihci` command talks to the REST API (default `http://localhost:8000`, override with
`--api` or `MINIHCI_API`). Add `--json` for machine-readable output. Mutating commands print a
`task_id`; add `--wait` to block until the task finishes, or run `minihci tasks wait ID`
(exit 0 succeeded, 2 failed, 4 timeout). `--idempotency-key KEY` makes retries safe.

```
minihci hosts add host1 qemu+ssh://host1/system --wait
minihci vms create web1 --vcpus 2 --mem-mb 1024 --image /srv/minihci/base/alpine.qcow2 --wait
minihci vms list
minihci vms migrate 1 --to 2
minihci scheduler set --cpu-headroom-pct 20
```

## Tests

```
bash scripts/dev-db.sh
uv run pytest -q                              # everything against FakeDriver
CHECK_FAST=1 bash scripts/check.sh            # lint + fast tests (skips tests marked slow)
bash scripts/check.sh                         # full gate
```

Crash tests ([tests/test_crash.py](../tests/test_crash.py)) start a real worker process, kill it at
a chosen step with SIGKILL, restart it, and assert that the task completes or rolls back with
no orphaned resources. They are marked `slow`. `CRASH_ITERS` sets the number of random-kill
iterations (the full gate uses 20; the fast gate uses 5).

```
CRASH_ITERS=50 uv run pytest -q tests/test_crash.py
```

The driver contract suite ([tests/contract/](../tests/contract/)) runs one set of tests against
every `HostDriver`. It is skipped unless real hosts are named, so it never runs by accident:

```
MINIHCI_REAL_HOSTS=host1,host2 uv run pytest -q tests/contract -m real_hosts
```

Only run that against hosts you own, with the libvirt extra installed.

## Design trade-offs and known limitations

The full reasoning is in [docs/decisions.md](decisions.md). The ones that matter most:

- Power fencing is optional, per host. Hosts without a power endpoint rely on NFS locking plus
  QEMU image locking and the 15 s lease above; a partitioned but alive host, or a mount with
  locking disabled, can defeat that and run two copies of a VM (D-028, D-040). Hosts with a power
  endpoint are fenced first and fail closed.
- One worker process (with threads) is enforced by a singleton lock (D-004). The API can scale;
  the worker cannot yet.
- Live migration is client-driven (managed), not peer-to-peer, and the disk is shared, so no
  storage is copied (D-024, D-026).
- A VM deleted outside MiniHCI is marked `missing`, not re-created (D-020).
- Removed hosts are soft-deleted (D-015).
- Authentication is one optional shared bearer token (`MINIHCI_API_TOKEN`, D-032); there is no TLS and no multi-tenancy. Without the token the API is open, so keep it on a trusted network.
- The dashboard (`ui/`) is not built yet.
- Disaster recovery is covered in the next section (M5), with its own limitations.

## M5 DR replication

**Topology.** The laptop is the control plane, the libvirtd at `qemu:///system`, and the NFS server
(`/srv/minihci/primary`, `/srv/minihci/dr`). Hosts host1-3 are the primary site and mount primary at
`/var/lib/minihci`. Everyone, including the hosts, mounts the DR share at the same path,
`/srv/minihci/dr` (D-033), which `scripts/setup-hosts.sh` does idempotently. The laptop is registered as
the DR host with `minihci hosts add laptop qemu:///system --site dr`; placement, migration, the
rebalancer and HA never use a DR host.

**Method.** Each protected VM gets a libvirt push backup (checkpoint plus `REUSE_EXTERNAL`) of its disk
into a qcow2 chain on the DR share every `interval_s`: a full copy first, then increments, a new chain
every `retention` replicas (D-034, D-035). Lag and achieved RPO are defined in D-036; the target is
`interval_s + 30 s`.

**Protect and fail over.**

```
minihci vms protect 1 --interval 60 --retention 3 --wait
minihci vms protection 1
minihci vms replicas 1
minihci replication
minihci vms failover 1 --wait          # needs the VM's host to be dead; --force overrides (D-037)
minihci vms failovers 1                # data_loss_s (a lower bound) and failover_ms per failover
```

`GET /vms/{id}/failovers` (newest first) returns each failover's replica, DR host, `forced`,
`primary_failed_at`, `running_at`, `failover_ms` and `data_loss_s`. A failover of a VM the user
stopped is refused (409): start it first, or recover it with `host.reclaim`.

Owner scripts (they refuse to run without `MINIHCI_REAL_HOSTS`; read them first):
`scripts/bench_dr.py` (sync size and time per round, `--api --vm --rounds --write-mib`) and
`scripts/acceptance_m5.py` (destroys host1-3, fails over, measures lost writes; once it has started
destroying hosts, it always ends, on success and on every failure path, by printing the
`virsh -c qemu:///system start hostN` lines for the hosts it touched). Guests are CirrOS, reached over
`virsh console` through pexpect (`scripts/guestlib.py`).

**Reverse replication and failback (M8B, D-041).** Once a VM runs on a DR host, `minihci vms protect 1
--interval 60 --retention 3 --wait` replicates it the other way, into the primary replica mount
`/srv/minihci/replicas` on the primary hosts (`scripts/setup-hosts.sh`, `HOST_REPLICA_MOUNT`).
`minihci vms replicas 1` shows `dest_site` (`primary` for reverse copies). With at least one succeeded
reverse replica and a ready primary host, a planned failback moves the VM home:

```
curl -X POST localhost:8000/vms/1/failback -d '{"host_id": 2}' -H 'content-type: application/json'
curl localhost:8000/vms/1/failbacks   # failback_ms, final_sync_bytes, data_loss_s per failback
```

It pauses the VM, takes a final sync, starts it on the primary host and releases the DR copy. Afterwards
the reverse policy is disabled and forward protection is NOT re-enabled: run `minihci vms protect` again.
Owner script: `scripts/acceptance_m8.py --vm 1 --to HOST_ID` (needs `MINIHCI_REAL_HOSTS`; writes
`docs/benchmarks/failback-<date>.md`, also when a later step fails). `minihci vms failback 1 --wait` is the
CLI form. The script accepts only `--runs 1`: no planned move back to the DR site exists. To repeat, get the
VM back to DR by the acceptance_m5 failover path (a dead host, or `minihci vms failover 1 --force`, which
destroys the live domain), then run it again. A forced failover loses every write made since the last
forward replica.

After a failback the VM's disk is an overlay (`/srv/minihci/replicas/vm<ID>-failback-t<TASK>.qcow2`) on the reverse
chain, so that whole chain must stay in `/srv/minihci/replicas` for as long as the overlay exists (D-042: the
overlay is never flattened). `release_dr` only undefines the stopped DR domain and never deletes a disk: the old
DR-side overlay `/srv/minihci/dr/vm<ID>-failover-t<TASK>.qcow2` stays until an operator removes it by hand, on a
DR host, once the VM runs happily at home (`ls /srv/minihci/dr/vm<ID>-failover-*` then `rm` that file; its
backing replicas are managed by retention, do not delete them).

**Known limitations** (D-033, D-037, D-041):

- One machine and one NFS server simulate a site loss; this does not survive a real one.
- The control plane is not replicated.
- The overlay is never flattened: a VM that went DR and back keeps its backing chain.
- Failback is planned only (the VM must be running on a DR host); there is no forced or automatic failback.
- Writes after the last replica are lost by design.
- A partitioned but alive primary can keep running its copy beside the DR copy.
- Stopped VMs are not replicated; they keep their last replica and the lag grows.
- Retention keeps at most `2*retention - 1` files per VM. Replica files and chains of a deleted VM stay
  on the DR share (D-035); there is no purge command yet.
- The DR host reserves domain names equal to protected VM names: a failover replaces a shut-off domain of
  that name there and refuses an active one.
- The next replica after a live migration or an HA restart is a full copy (reason `checkpoint_missing`):
  checkpoints do not travel with the domain. After a failed incremental the next replica is also a full
  copy (reason `incremental_failed`), so a checkpoint whose bitmap was lost cannot wedge the chain.
- An open `vm.replicate` does not block failover or HA: it aborts about 1 s after its host is marked
  dead (D-045). Other open tasks on the VM still do. At most `worker_threads - 1` (at least 1) replicate tasks are open at once,
  so one worker thread stays free for HA and failover.
- The replicate watcher (D-045) covers the `plan`, `backup` and `trim_checkpoints` steps. A driver call already in
  flight when it aborts still finishes; if that call creates a replica file, the file is removed by the next
  replicate's prune.
- If the NFS server drops a host's lock state (host log: `NFS: <server>: lost N locks`, for example after a large
  jump of the laptop's clock), qemu processes that had files open before it get `Input/output error` on them until
  they are restarted. Backups of such a VM fail with `backup ... did not complete (job type 4)` and a migration
  fails at completion. MiniHCI does not detect this yet. Keep time sync on the NFS server; restart the VM
  (`minihci vms stop ID --force`, `start`) to recover. Seen once on the lab, 2026-12-05.
- Stopping the worker (SIGTERM) waits for a running backup, up to `backup_timeout_s`. A SIGKILL is
  crash-safe: recovery and the next replicate clean up the attempt.
- The RPO slack is a fixed 30 s and ignores backup duration, so a full backup that takes longer than
  about 25 s can report `within_target=false` on a healthy system.
- `data_loss_s` is a lower bound: it is measured from the old host's last heartbeat, which precedes the
  real failure (clamped at 0). `acceptance_m5.py` also reports `data_lost_s` from mixed clocks (laptop
  time of the host destroy vs the guest clock of the last marker).
- HA of a VM whose DR host dies after a failover is not handled.
- A forced failover of a live primary destroys its domain and then undefines it best-effort (its disk
  stays as the pre-failover copy); if the undefine cannot run, `host.reclaim` removes the domain (reclaim only ever removes domains that have a `vms` row; unmanaged domains are skipped with a warning).
- `scripts/guestlib.py` uses `virsh console --force`, which evicts other console sessions on that domain.

## Benchmarks

All numbers below are preliminary: single manual or probe runs on the three-host lab, an idle
guest with 256 MiB of RAM, and live migration with the shared NFS disk. They are not the result
of the scripted benchmarks and carry no statistical weight.

### Live migration

| Method | Direction | Runs | Wall (ms) | Total / elapsed (ms) | Downtime (ms) | Status |
|---|---|---|---|---|---|---|
| manual `virsh migrate --live`, `domjobinfo --completed` | host1 to host2 | n=2 (best case) | not measured | 1660 | 229 | preliminary |
| manual `virsh migrate --live`, `domjobinfo --completed` | host2 to host1 | n=2 (best case) | not measured | 835 | 258 | preliminary |
| probe script via the Python API (`migrate3`, completed job stats) | host1 to host2 | n=3, run 1 | 1050 | 696 | 88 | preliminary |
| probe script via the Python API (`migrate3`, completed job stats) | host2 to host1 | n=3, run 2 | 620 | 395 | 115 | preliminary |
| probe script via the Python API (`migrate3`, completed job stats) | host1 to host2 | n=3, run 3 | 600 | 363 | 78 | preliminary |

The two methods measure slightly differently, so compare only within a method.

### HA restart (dry run)

Method: probe script, one VM on host2, power cut with `virsh destroy host2`, then restart the VM
on host1 from the same disk. There is no failure-detection step in this run: the clock starts at
the power cut and stops when `dom.create()` returns on host1. Preliminary, one run per setting.

| NFS lease | Running on host1 after the power cut | Status |
|---|---|---|
| 90 s (default) | 91 s | preliminary |
| 15 s | 27.5 s | preliminary |

The restart did not fail; `create()` blocked until the dead host's NFS lease expired and QEMU's
image lock was released. That wait is the disk fence described above, which is why the lease is
set to 15 s. The 27.5 s with a 15 s lease is about 1.8 times the lease; the extra time is
probably NFS client lock retry, but that is not verified.

### DR replication

| Measurement | Value | Method | Status |
|---|---|---|---|
| Full copy size | 50532352 bytes | `probe_dr.py Q3, CirrOS idle 60 s, n=1, preliminary` | preliminary |
| Incremental size after 60 s idle | 724992 bytes | `probe_dr.py Q3, CirrOS idle 60 s, n=1, preliminary` | preliminary |
| Sync time, incremental, 8 MiB written per round (median / worst) | 553 ms / 564 ms (n=5) | `bench_dr.py --rounds 5`, `docs/benchmarks/dr-bench-2026-11-17.md` | preliminary |
| Incremental size, 8 MiB written per round (median / worst) | 9179136 / 9310208 bytes (n=5) | `bench_dr.py --rounds 5`, `docs/benchmarks/dr-bench-2026-11-17.md` | preliminary |
| Sync time, full copy | 627 ms (50794496 bytes, n=1, first replica of a protected VM) | replica 79 of VM 5, `minihci vms replicas 5`, `duration_ms` | preliminary |
| Achieved RPO | median 65.5 s, worst 65.9 s (n=10 gaps, interval 60 s, target 90 s) | `bench_dr.py --vm 6 --rounds 10`, `docs/benchmarks/lab-results-2026-12-04.md`, steady state, no failover | preliminary |
| Data loss, API `data_loss_s` (lower bound, control-plane clock) | 60.4 s, within the 90 s target (interval 60 s + 30 s slack) | failover task 114, read from `minihci vms failovers 1`, n=1 | preliminary |
| Failover time | 2662 ms (VM 1, task 114, 2026-11-17); 1706 ms (VM 5, task 186, 2026-12-04) | `failover_ms` from `minihci vms failovers`, n=2, separate runs | preliminary |
| Data loss, guest marker check | 24.8 s (marker written each second in the guest, last marker read on the DR copy); API lower bound 24.08 s; script PASS (<= interval + 30 = 90 s) | `acceptance_m5.py --vm 5 --hosts host1,host2,host3 --interval 60`, 2026-12-04, n=1 | preliminary |

### Power fencing (M7)

Lab run on 2026-12-05 with `scripts/acceptance_m7.py` (a protected VM on host1; the host VM is suspended
or destroyed from the laptop, the simulated power endpoint is libvirt on the laptop). Times are seconds
unless marked; detect = until the host is declared dead, fence = the power-off and confirm, start = from the
fence until the VM runs elsewhere. Reports: `docs/benchmarks/fence-2026-12-05-suspend.md` and
`fence-2026-12-05-destroy.md`.

| Mode | Runs | Detect (median, range) | Fence (ms) | Start (median, range) | Total (median, range) |
|---|---|---|---|---|---|
| suspend (frozen host, still "alive") | n=5 | 28.8 (27.7 to 32.8) | 270 to 541 | 6.0 (5.7 to 8.3) | 35.1 (34.3 to 41.4) |
| destroy (host already off) | n=5 | 28.8 (27.3 to 29.0) | 11 to 279 (11 ms = already off) | 11.5 (11.2 to 12.5) | 40.5 (39.8 to 40.6) |

A re-check on the final code (n=2, suspend) gave totals of 38.8 s and 57.0 s; the slower run lost its time
inside the VM restart, not in fencing. Simulated power endpoint only: real BMC latency is not measured.
`scripts/probe_failback.py` also passed its two design checks on the lab (libvirt backs up a paused guest,
and the last write is in the backup).

### Failback (M8)

One run on 2026-12-05 with `scripts/acceptance_m8.py` (`docs/benchmarks/failback-2026-12-05.md`):
DR host to host2, 1259 ms from pause to running on the primary, 1511424 bytes in the final incremental sync,
0 markers lost (`data_loss_s` 0.0, n=1). Reverse replication before it kept the achieved RPO at 61 s against
the 90 s target. Hosts are 2.4 GB guests, so the script's follow-up live migration needs a destination with
room; it was done by hand to host3 and succeeded.

### Scripted benchmarks

Run on the three-host lab on 2026-12-04; summary in [docs/benchmarks/lab-results-2026-12-04.md](benchmarks/lab-results-2026-12-04.md). [scripts/bench_migration.py](../scripts/bench_migration.py) and
[scripts/bench_ha.py](../scripts/bench_ha.py) write their results to `docs/benchmarks/`.

| Benchmark | Result | Status |
|---|---|---|
| Live migration, repeated rounds | duration median 524 ms, p90 556 ms, worst 576 ms; downtime median 121 ms, worst 155 ms (n=20, 0 failed, host1 and host2) | `bench_migration.py`, `docs/benchmarks/migration-2026-12-04.md`, one run |
| HA failover through the control plane, with detection | 53.2 s from the kill until both affected VMs were running elsewhere (n=1, host1 killed with `--auto-kill`) | `bench_ha.py`, `docs/benchmarks/ha-2026-12-04.md`, one run |
| VM creation time | TBD | no script yet |
