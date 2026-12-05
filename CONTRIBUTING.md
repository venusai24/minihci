# Contributing

## Setup

Needs Python 3.12, [uv](https://docs.astral.sh/uv/) and podman (PostgreSQL).

```
uv sync
bash scripts/dev-db.sh                       # PostgreSQL 17 on :5433
uv run alembic upgrade head
```

## Run locally (FakeDriver)

The default driver is `fake`: an in-memory host. The state file lets processes share one fake world. Settings come from `MINIHCI_*` env vars (`src/minihci/config.py`).

```
export MINIHCI_FAKE_STATE_FILE=/tmp/minihci-fake.json
uv run python -m minihci.worker_main &
uv run python -c "import uvicorn; from minihci.app import create_app; from minihci.config import Settings; uvicorn.run(create_app(Settings()), port=8000)" &
uv run minihci hosts add host1 qemu+ssh://host1/system --wait
```

## Checks

```
uv run pytest -q                  # everything against FakeDriver
CHECK_FAST=1 bash scripts/check.sh   # lint + fast tests
bash scripts/check.sh             # full gate (includes crash tests)
```

Crash tests (`tests/test_crash.py`) kill a real worker mid-task; `CRASH_ITERS` sets iterations.

Run `check.sh` from a shell with no `MINIHCI_*` variables exported (`unset $(env | grep -o '^MINIHCI_[A-Z_]*')`), because two tests assert the default settings. Run only one pytest session at a time against the test database.

The driver contract suite (`tests/contract/`) runs against real hosts only when `MINIHCI_REAL_HOSTS` is set. Run it only on hosts you own, with `uv sync --extra libvirt`. Scripts that touch real hosts (`scripts/acceptance_*.py`, `probe_*.py`) are never part of the test suite. Start the worker and the API from the checkout you are testing, and restart both after changing code.

## Conventions

- The API never calls libvirt; mutating endpoints write a task and return 202.
- All host access goes through `HostDriver`; add behavior to `FakeDriver` too.
- Task steps must check actual state before acting and be resumable.
- Non-obvious design choices are recorded in [docs/decisions.md](docs/decisions.md) as `D-nnn`; add one when you make such a choice.
- Schema changes need an Alembic migration.

## More

See [docs/reference.md](docs/reference.md) for the API table, CLI, real-host setup (NFS lease, `scripts/setup-hosts.sh`) and DR details.
