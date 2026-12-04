# MiniHCI

A small hyperconverged-infrastructure control plane. It manages KVM virtual machines on a few hosts sharing one NFS datastore, through a REST API and a CLI.

**What it does**

- VM lifecycle: create, start, stop, reboot, delete, with automatic placement
- Live migration between hosts
- HA: VMs from a dead host restart automatically on another one
- CPU-based rebalancer
- Disaster recovery: incremental disk replication to a second site, with failover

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

## Status and limits

API, task engine, worker, libvirt driver, HA, DR replication and CLI are built. The web dashboard is not. No power fencing (HA relies on NFS and QEMU image locks), a single worker process, and the control plane itself is not replicated.

## Docs

[CONTRIBUTING.md](CONTRIBUTING.md) · [Reference](docs/reference.md) (API, CLI, real-host setup, DR, benchmarks) · [Design decisions](docs/decisions.md) · [PRD](docs/PRD.md)
