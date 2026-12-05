"""Level-triggered failover pass (D-028). Reads and writes the DB only, never calls a driver."""

import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session, sessionmaker

from minihci.config import Settings
from minihci.ha.fencing import outage_key, power_fence_ok
from minihci.models import Host, Task, Vm
from minihci.scheduler.config import load_config
from minihci.scheduler.placement import NoCapacity, place
from minihci.tasks.engine import enqueue
from minihci.tasks.locks import LOCK_NAMESPACE

log = logging.getLogger("minihci.failover")

# paused and crashed guests died with their host just the same (D-026 amendment 4)
RESTARTABLE = ("running", "pending_restart", "paused", "crashed")


def _candidates(session_factory: sessionmaker[Session]) -> list[int]:
    with session_factory() as s:
        return list(
            s.scalars(
                select(Vm.id)
                .join(Host, Host.id == Vm.host_id)
                .where(Host.status == "dead", Vm.desired_state == "running", Vm.actual_state.in_(RESTARTABLE))
                .order_by(Vm.id)
            )
        )


def _newest_fence(s: Session, host_id: int, failed_at: str | None = None) -> Task | None:
    """Newest host.fence of the host; with `failed_at`, only of that outage."""
    q = select(Task).where(Task.type == "host.fence", Task.target_id == host_id)
    if failed_at is not None:
        q = q.where(Task.params["failed_at"].astext == failed_at)
    return s.scalars(q.order_by(Task.id.desc())).first()


def _fence_dead_hosts(session_factory: sessionmaker[Session], settings: Settings) -> None:
    """Enqueue one power fence per dead, silent host. Own short txn per host: host row lock only (D-025 untouched)."""
    with session_factory() as s:
        ids = list(
            s.scalars(select(Host.id).where(Host.status == "dead", Host.power_uri.is_not(None)).order_by(Host.id))
        )
    for hid in ids:
        with session_factory() as s, s.begin():
            host = s.scalars(select(Host).where(Host.id == hid).with_for_update(skip_locked=True)).first()
            # a dead host that answered has 0 missed heartbeats and is being reclaimed: never fence it
            if host is None or host.status != "dead" or host.missed_heartbeats < settings.heartbeat_suspect_misses:
                continue
            now = datetime.now(UTC)
            if power_fence_ok(s, host, settings, now):
                continue
            key = outage_key(host, settings, now).isoformat()
            # not keyed by outage: with no heartbeat the key changes every pass, and one open fence per host (FR-4.6)
            newest = _newest_fence(s, hid)
            if newest is not None and newest.state in ("pending", "running"):
                continue
            # backoff measured on the DB clock: finished_at is a naive func.now() column
            if newest is not None and s.scalar(
                select(newest.finished_at > func.now() - timedelta(seconds=settings.fence_retry_s))
            ):
                continue
            task = enqueue(s, "host.fence", hid, {"failed_at": key, "manual": False})
            log.info(
                "host_fence_enqueued",
                extra={"fields": {"event": "host_fence_enqueued", "task_id": task.id, "host_id": hid}},
            )


def _handle(session_factory: sessionmaker[Session], vm_id: int, settings: Settings) -> None:
    event: dict | None = None
    level = logging.INFO
    with session_factory() as s, s.begin():
        # Lock order matches the rebalancer: VM row first, then the scheduler advisory lock.
        # FOR NO KEY UPDATE SKIP LOCKED: a VM busy elsewhere is retried on the next pass.
        vm = s.scalars(select(Vm).where(Vm.id == vm_id).with_for_update(skip_locked=True, key_share=True)).first()
        if vm is None or vm.desired_state != "running" or vm.actual_state not in RESTARTABLE:
            return
        host = s.get(Host, vm.host_id)
        if host.status != "dead":
            return
        open_task = s.scalars(
            select(Task.id).where(
                Task.type.like("vm.%"),
                Task.type != "vm.replicate",  # D-045: a replicate on a dead host aborts itself
                Task.target_id == vm.id,
                Task.state.in_(("pending", "running")),
            )
        ).first()
        if open_task is not None:
            return
        s.execute(text("SELECT pg_advisory_xact_lock(:ns, 0)"), {"ns": LOCK_NAMESPACE["scheduler"]})
        s.refresh(host)
        if host.status != "dead":
            return
        failed_at = outage_key(host, settings, datetime.now(UTC)).isoformat()
        if host.power_uri and not power_fence_ok(s, host, settings, datetime.now(UTC)):
            newest = _newest_fence(s, host.id, failed_at)
            reason = (
                "fence_failed" if newest is not None and newest.state in ("failed", "rolled_back") else "fence_pending"
            )
            if vm.actual_state != "pending_restart" or vm.state_reason != reason:
                vm.actual_state, vm.state_reason = "pending_restart", reason
                event = {"event": "ha_pending_restart", "vm_id": vm.id, "dead_host_id": host.id, "reason": reason}
                level = logging.WARNING
            if event:
                log.log(level, event["event"], extra={"fields": event})
            return
        # Same outage = same failed_at. Stop retrying a restart that keeps failing; the VM waits in pending_restart.
        failures = s.scalar(
            select(func.count(Task.id)).where(
                Task.type == "vm.ha_restart",
                Task.target_id == vm.id,
                Task.state.in_(("failed", "rolled_back")),
                Task.params["failed_at"].astext == failed_at,
            )
        )
        if failures >= settings.ha_restart_max_attempts:
            if vm.actual_state != "pending_restart":
                vm.actual_state = "pending_restart"
                event = {"event": "ha_restart_gave_up", "vm_id": vm.id, "dead_host_id": host.id, "failures": failures}
                level = logging.WARNING
        else:
            rows = s.execute(
                select(Vm.host_id, func.sum(Vm.vcpus), func.sum(Vm.mem_mb))
                .where(Vm.desired_state != "absent", Vm.id != vm.id)
                .group_by(Vm.host_id)
            )
            usage = {hid: (int(c), int(m)) for hid, c, m in rows}
            try:
                place(vm, list(s.scalars(select(Host).order_by(Host.id))), usage, load_config(s))
            except NoCapacity:
                if vm.actual_state != "pending_restart":
                    vm.actual_state = "pending_restart"
                    event = {"event": "ha_pending_restart", "vm_id": vm.id, "dead_host_id": host.id}
                    level = logging.WARNING
            else:
                task = enqueue(s, "vm.ha_restart", vm.id, {"dead_host_id": host.id, "failed_at": failed_at})
                event = {"event": "ha_restart_enqueued", "task_id": task.id, "vm_id": vm.id, "dead_host_id": host.id}
    if event:
        log.log(level, event["event"], extra={"fields": event})


def failover_once(session_factory: sessionmaker[Session], settings: Settings) -> None:
    _fence_dead_hosts(session_factory, settings)
    for vm_id in _candidates(session_factory):
        _handle(session_factory, vm_id, settings)
