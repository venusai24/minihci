# MiniHCI: product requirements

## What it is

MiniHCI is a control plane that manages KVM virtual machines across two or three hosts as one cluster. It places VMs, migrates them live, restarts them when a host dies, and replicates them to a second site. It is a small, from-scratch take on what a commercial hyperconverged platform does.

The goals are to learn and demonstrate distributed-systems work (scheduling, live migration, failure detection, crash-safe task execution, replication) and to publish measured results: migration downtime, recovery time and replication lag.

**Not in scope:** writing a hypervisor or storage engine (KVM, QEMU, libvirt and NFS are used as they are), multi-tenancy or user accounts, production-grade security and networking, and a highly available control plane. The control plane is a single instance; it has to survive its own restart, not run as a cluster.

## Who uses it and where it runs

One administrator manages VMs through the REST API, the CLI or (eventually) a web dashboard. There is no login.

The environment is 2–3 Linux hosts running KVM and libvirt, which can be nested VMs on one machine. All hosts mount the same NFS share at the same path, so live migration never has to copy a disk. A second NFS export acts as the disaster-recovery site. The control plane runs on one machine with network access to each host's libvirt. Guests are tiny images (CirrOS, Alpine).

## Architecture

The API never touches a host. It writes a task row to PostgreSQL and returns `202 Accepted` with a task ID. Background workers pick tasks up and carry them out through libvirt. PostgreSQL holds the desired state, and workers reconcile the hosts toward it.

That one rule is what makes the system crash-safe, idempotent and recoverable.

Stack: Python 3.12, FastAPI, PostgreSQL, libvirt Python bindings, pytest. A React dashboard is planned.

## Features, in build order

1. **Hosts and VM lifecycle.** Register and remove hosts. Create a VM (qcow2 overlay on shared NFS), start, stop, reboot and delete it. Reconcile the database with libvirt at startup and every 30 seconds. A small CLI wraps the API.
2. **Crash-safe task engine.** Every change is a task with recorded steps. Clients can send an idempotency key so retries are safe. If the control plane dies mid-task, the task resumes or rolls back on restart, and tasks on the same VM never run at once.
3. **Live migration and scheduler.** Migrate a running VM to a named host. When no host is named, place the VM by a documented policy (best fit on memory, with a CPU headroom limit) and reject it if nothing fits. Collect per-host CPU and memory, and run a rebalancer with a cooldown to avoid ping-pong. Record duration and downtime of every migration.
4. **High availability.** Heartbeat every host and mark it suspect, then dead. Restart a dead host's VMs on surviving hosts, and never before the old host is confirmed dead. VMs that cannot be placed stay visible as `pending_restart`. A host with a power endpoint is powered off first, and if that fails nothing is restarted until an operator confirms.
5. **Disaster-recovery replication.** A per-VM policy sets the replication interval and retention. Replication is incremental after the first full copy. A failover command boots the latest replica at the DR site, and the API reports each VM's lag and achieved RPO. After a failover the VM can be replicated back and moved home with a planned failback.
6. **Dashboard.** Pages for hosts, VMs, tasks and replication, using only the public REST API.

## Quality requirements

- **Correctness over speed.** The database and libvirt must never silently disagree; reconciliation logs and fixes drift.
- **Crash safety.** Killing any MiniHCI process at any point must leave the system recoverable. A scripted kill test proves it.
- **Idempotency.** Every mutating call is safe to retry.
- **Observability.** Structured JSON logs carrying task IDs, and a Prometheus `/metrics` endpoint.
- **Testability.** Unit tests run against a fake libvirt layer. Integration and failure tests run against real hosts and are scripted and repeatable.
- **Documented decisions.** Each trade-off is recorded in [decisions.md](decisions.md).
- **Reproducible setup.** One script builds the hosts, NFS and libvirt from scratch.

Starting performance targets, to be replaced by measured numbers: live-migration downtime under 1 second for a 1 GiB VM, HA restart within 60 seconds of a host failure, and achieved RPO within the configured interval plus 30 seconds.

## API

Every mutating endpoint returns `202` with a task ID and accepts an optional `Idempotency-Key` header.

| Area | Endpoints |
| --- | --- |
| Hosts | `POST/GET /hosts`, `DELETE /hosts/{id}`, `GET /hosts/{id}/health`, `PUT /hosts/{id}/power`, `POST /hosts/{id}/fence/confirm` |
| VMs | `POST/GET /vms`, `GET/DELETE /vms/{id}`, `POST /vms/{id}/start\|stop\|reboot\|migrate` |
| Tasks | `GET /tasks`, `GET /tasks/{id}` |
| Scheduler | `GET/PUT /scheduler/config` |
| Replication | `PUT/GET /vms/{id}/protection`, `GET /vms/{id}/replicas`, `GET /replication`, `POST /vms/{id}/failover\|failback`, `GET /vms/{id}/failovers\|failbacks` |
| Metrics | `GET /metrics` |

The main tables are `hosts`, `vms`, `tasks`, `host_metrics`, `migrations`, `protection_policies`, `replicas`, `host_fences`, `dr_failovers` and `dr_failbacks`. Each VM stores both a desired and an actual state. That pair is what lets reconciliation and HA work: the system always knows what should be running and can act to make it so.

## Results to publish

Live-migration duration and downtime (median and worst over at least ten runs), host balance before and after rebalancing, HA recovery time, achieved RPO and failover time, and crash-test iterations passed.

## Priorities if time runs short

Hosts and VMs, the task engine and migration with the scheduler come first. HA is next, because it shows the most distributed-systems work per hour. DR replication and the dashboard come last, and the dashboard only needs to be basic.

## Decisions taken up front

- **Hardware:** one Linux machine with nested virtualization. Three VMs act as the hosts. The machine itself runs the control plane, PostgreSQL and two NFS exports (primary storage and the DR site). A host power cut in HA tests is `virsh destroy` on that host's VM.
- **DR method:** incremental, using libvirt checkpoints and incremental backups. The first sync of a VM is a full copy; later syncs send only changed blocks.
