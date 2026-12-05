import time
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from minihci.driver.base import PowerState
from minihci.ha.fencing import outage_key
from minihci.models import Host, HostFence, Task
from minihci.tasks.executor import Step, StepContext, TaskType
from minihci.tasks.registry import register

# M7: cut a dead host's power (or record an operator's manual fence) so its VMs can be restarted. No undos:
# powering off is idempotent and a failed fence is just recorded as failed.


class FenceAborted(RuntimeError):
    pass


def _failed_at(ctx: StepContext) -> datetime:
    t = datetime.fromisoformat(ctx.params["failed_at"])
    return t if t.tzinfo else t.replace(tzinfo=UTC)


def _endpoint(ctx: StepContext) -> tuple[str, str]:
    with ctx.session_factory() as s:
        h = s.get(Host, ctx.target_id)
        return h.power_uri, h.power_id


def record(ctx: StepContext) -> None:
    with ctx.session_factory() as s, s.begin():
        s.execute(
            pg_insert(HostFence)
            .values(
                task_id=ctx.task_id,
                host_id=ctx.target_id,
                failed_at=_failed_at(ctx),
                method="manual" if ctx.params["manual"] else "power",
                status="running",
            )
            .on_conflict_do_nothing(index_elements=["task_id"])
        )


def _still_dead(ctx: StepContext) -> bool:
    """Under the host row lock: still dead, still not answering, still the same outage."""
    # The row lock is released before the BMC call on purpose: host.reclaim is serialised by the host advisory lock (2, host_id).
    with ctx.session_factory() as s, s.begin():
        h = s.scalars(select(Host).where(Host.id == ctx.target_id).with_for_update()).one()
        if h.status != "dead" or h.missed_heartbeats < ctx.settings.heartbeat_suspect_misses:
            return False
        # shortcut: with no heartbeat ever the key is `now`-based and cannot be compared, so it is not checked
        return h.last_heartbeat is None or outage_key(h, ctx.settings, datetime.now(UTC)) == _failed_at(ctx)


def power_off(ctx: StepContext) -> None:
    if not _still_dead(ctx):
        ctx.log.warning("host_fence_aborted", extra={"host_id": ctx.target_id})
        raise FenceAborted("aborted: host answered")
    if ctx.params["manual"]:
        return
    uri, pid = _endpoint(ctx)
    if ctx.driver.power_status(uri, pid) != PowerState.OFF:
        ctx.driver.power_off(uri, pid)


def confirm_off(ctx: StepContext) -> None:
    if ctx.params["manual"]:
        return
    uri, pid = _endpoint(ctx)
    deadline = time.monotonic() + ctx.settings.fence_timeout_s
    while ctx.driver.power_status(uri, pid) != PowerState.OFF:
        if time.monotonic() >= deadline:
            raise RuntimeError(f"host not confirmed off within {ctx.settings.fence_timeout_s}s")
        time.sleep(ctx.settings.fence_poll_s)


def finish(ctx: StepContext) -> None:
    with ctx.session_factory() as s, s.begin():
        row = s.scalars(select(HostFence).where(HostFence.task_id == ctx.task_id)).one()
        now = datetime.now(UTC)
        row.status, row.fenced_at, row.error = "succeeded", now, None
        row.fence_ms = min(2**31 - 1, max(0, int((now - row.started_at).total_seconds() * 1000)))
    ctx.log.info("host_fence_succeeded", extra={"host_id": ctx.target_id})


def mark_failed(ctx: StepContext) -> None:
    with ctx.session_factory() as s, s.begin():
        steps = s.get(Task, ctx.task_id).steps
        error = next((st["error"] for st in steps if st["error"]), None) or "fence failed"
        row = s.scalars(select(HostFence).where(HostFence.task_id == ctx.task_id)).one_or_none()
        if row is not None:
            row.status, row.error = "failed", error
    ctx.log.warning("host_fence_failed", extra={"host_id": ctx.target_id, "error": error})


HOST_FENCE = register(
    TaskType(
        "host.fence",
        "host",
        [
            Step("record", record),
            Step("power_off", power_off),
            Step("confirm_off", confirm_off),
            Step("finish", finish),
        ],
        mark_failed,
    )
)
