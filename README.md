# MiniHCI

A small hyperconverged-infrastructure control plane. It manages KVM virtual machines on a few hosts sharing one NFS datastore, through a REST API and a CLI.

**What it does**

- VM lifecycle: create, start, stop, reboot, delete, with automatic placement
- Live migration between hosts
- HA: VMs from a dead host restart automatically on another one
- CPU-based rebalancer
- Power fencing: a dead host is switched off through its power endpoint before its VMs restart elsewhere
- Disaster recovery: incremental disk replication to a second site, with failover and a planned failback

**How it is built**

```
CLI / REST client -> FastAPI -> PostgreSQL (tasks, VMs, hosts) -> worker -> HostDriver -> KVM hosts + NFS
```

- Python 3.12, FastAPI, SQLAlchemy/Alembic, PostgreSQL, libvirt
- The API never touches hosts: every change is a task row (202 + `task_id`) executed by a worker.
- Task steps check real state first and are logged before and after running, so a crashed worker resumes or rolls back. This is tested by killing a real worker with SIGKILL at random steps.
- All host access goes through a `HostDriver` interface; tests run against an in-memory `FakeDriver`, so no hardware is needed.

## Try it (no real hosts needed)

Needs Python 3.12, [uv](https://docs.astral.sh/uv/) and podman.

```
uv sync
bash scripts/dev-db.sh && uv run alembic upgrade head
uv run pytest -q
```

Then see [CONTRIBUTING.md](CONTRIBUTING.md) to run the API, worker and CLI.

## Results

Measured on a three-host KVM lab (nested VMs, shared NFS). Small sample sizes, so treat them as indicative; full tables are in [docs/reference.md](docs/reference.md).

| What | Result |
|---|---|
| Live migration downtime | median 121 ms, worst 155 ms (20 runs, idle guest) |
| Host failure to VMs running again | 53.2 s through the control plane, detection included (1 run); a raw restart took 27.5 s with a 15 s NFS lease |
| DR failover time | 1.7 to 2.7 s from the latest replica (2 runs) |
| Achieved RPO | median 65.5 s, worst 65.9 s with a 60 s interval (10 gaps) |
| Fenced restart | about 35 s from a frozen host to its VM running elsewhere, 34 to 41 s over 5 runs (about 29 s of that is failure detection) |
| Planned failback | 1.3 s from pausing the DR guest to running at home, no marker lost (1 run) |
| Incremental replication sync | about 0.55 s per round with 8 MiB written |
| Incremental replica size | 0.7 MB after 60 s idle, against 50 MB for a full copy |
| Crash safety | worker SIGKILLed at random steps; tasks always finish or roll back cleanly |

## Status and limits

API, task engine, worker, libvirt driver, HA, power fencing, DR replication with failover and failback, and the CLI are built. The web dashboard is not, and neither are TLS or per-user tokens. Hosts without a power endpoint still rely on NFS and QEMU image locks. There is a single worker process and the control plane itself is not replicated.

## Docs

[CONTRIBUTING.md](CONTRIBUTING.md) · [Reference](docs/reference.md) (API, CLI, real-host setup, DR, benchmarks) · [Design decisions](docs/decisions.md) · [PRD](docs/PRD.md)
