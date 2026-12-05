import threading
import time
from datetime import UTC, datetime

from sqlalchemy import select

from minihci.dr.chain import ReplicaInfo, next_replica
from minihci.dr.paths import replica_root
from minihci.driver.base import DriverError, HostDriver
from minihci.models import Host, ProtectionPolicy, Replica, Vm
from minihci.tasks.executor import StepContext

CHECKPOINT_PREFIX = "minihci-"
ABORT_POLLS = 60
ABORT_POLL_S = 0.5
WATCH_POLL_S = 1.0
_sleep = time.sleep  # tests replace it so the wait does not run in real time


def stop_backup_job(driver: HostDriver, uri: str, name: str) -> None:
    """Abort a running backup job and wait until it is really gone: on a real host abortJob() returns while the job
    is still unwinding, and its checkpoint can only be dropped (or a new backup started) afterwards."""
    if not driver.backup_active(uri, name):
        return
    try:
        driver.abort_backup(uri, name)
    except DriverError:
        pass  # the job ended between the check and the abort ("no backup job"); the poll below decides
    for _ in range(ABORT_POLLS):
        if not driver.backup_active(uri, name):
            return
        _sleep(ABORT_POLL_S)
    raise RuntimeError(f"backup job on {name} is still active after abort")


def check(cancelled: threading.Event) -> None:
    if cancelled.is_set():
        raise RuntimeError("replication aborted, source host is dead")


def _host_dead(ctx: StepContext, host_id: int) -> bool:
    with ctx.session_factory() as s:
        return s.get(Host, host_id).status == "dead"


def _watched(ctx: StepContext, host_id: int, fn):
    """Run fn (blocking host calls) in a thread; give up once the heartbeat marks the host dead (D-045). A call on a
    dead host can hang for backup_timeout_s with the VM lock held, which would queue the fenced restart behind it.
    fn(cancelled) gets a threading.Event, set when the watcher gives up: fn calls `check(cancelled)` between driver
    calls so an abandoned thread stops instead of recreating files or writing rows after the rollback.
    shortcut: a call already in flight on the dead host still runs until it returns; only the next one is stopped."""
    out: list[tuple[bool, object]] = []
    cancelled = threading.Event()

    def run() -> None:
        try:
            out.append((True, fn(cancelled)))
        except BaseException as e:  # noqa: BLE001 - re-raised below
            out.append((False, e))

    th = threading.Thread(target=run, name=f"replicate-{ctx.task_id}", daemon=True)
    th.start()
    while not out:
        th.join(WATCH_POLL_S)  # returns at once when the call finishes
        if not out and _host_dead(ctx, host_id):
            cancelled.set()
            raise RuntimeError("source host is dead, replication aborted")
    ok, value = out[0]
    if not ok:
        raise value  # type: ignore[misc]
    return value


def _root(ctx: StepContext, dest_site: str) -> str:
    return replica_root(ctx.settings, dest_site)


def _row(ctx: StepContext) -> Replica | None:
    with ctx.session_factory() as s:
        row = s.scalars(select(Replica).where(Replica.task_id == ctx.task_id)).one_or_none()
        if row is not None:
            s.expunge(row)
        return row


def _need_row(ctx: StepContext) -> Replica:
    row = _row(ctx)
    if row is None:
        raise RuntimeError("plan has not recorded a replica")
    return row


def _uri(ctx: StepContext, host_id: int) -> str:
    with ctx.session_factory() as s:
        return s.get(Host, host_id).libvirt_uri


def _vm(ctx: StepContext) -> Vm:
    with ctx.session_factory() as s:
        vm = s.get(Vm, ctx.target_id)
        s.expunge(vm)
        return vm


def _info(r: Replica) -> ReplicaInfo:
    return ReplicaInfo(
        id=r.id,
        chain_id=r.chain_id,
        seq=r.seq,
        dr_path=r.dr_path,
        checkpoint=r.checkpoint,
        snapshot_time=r.snapshot_time,
        finished_at=r.finished_at,
    )


def _succeeded(s, vm_id: int, dest_site: str = "dr") -> list[Replica]:
    return list(
        s.scalars(
            select(Replica).where(Replica.vm_id == vm_id, Replica.status == "succeeded", Replica.dest_site == dest_site)
        )
    )


def plan(ctx: StepContext, dest_site: str) -> None:
    root = _root(ctx, dest_site)
    if _row(ctx) is not None:
        return
    with ctx.session_factory() as s:
        vm = s.get(Vm, ctx.target_id)
        host = s.get(Host, vm.host_id)
        policy = s.get(ProtectionPolicy, vm.id)
        if vm.desired_state != "running" or vm.actual_state != "running":
            raise RuntimeError(f"vm {vm.name} is {vm.desired_state}/{vm.actual_state}, not running")
        if host.status != "ready":
            raise RuntimeError(f"host {host.name} is {host.status}, not ready")
        if policy is None or not policy.enabled:
            raise RuntimeError(f"vm {vm.name} has no enabled protection policy")
        name, host_id, uri, retention = vm.name, host.id, host.libvirt_uri, policy.retention
        succeeded = _succeeded(s, vm.id, dest_site)
        infos = [_info(r) for r in succeeded]
        last = max(succeeded, key=lambda r: (r.snapshot_time, r.id)) if succeeded else None
        last_path = last.dr_path if last else None
        # the newest finished attempt (this task's own row does not exist yet)
        newest = s.scalars(
            select(Replica)
            .where(
                Replica.vm_id == vm.id,
                Replica.dest_site == dest_site,
                Replica.status.in_(("succeeded", "failed", "pruned")),
            )
            .order_by(Replica.id.desc())
            .limit(1)
        ).first()
        failed_incremental = newest is not None and newest.status == "failed" and newest.mode == "incremental"
    checkpoints, present = _watched(
        ctx,
        host_id,
        lambda c: (
            ctx.driver.list_checkpoints(uri, name),
            check(c) or (ctx.driver.disk_exists(last_path) if last_path else False),
        ),
    )
    nxt = next_replica(infos, retention, checkpoints, present, failed_incremental)
    with ctx.session_factory() as s, s.begin():
        if s.scalars(select(Replica.id).where(Replica.task_id == ctx.task_id)).first() is not None:
            return
        row = Replica(
            vm_id=ctx.target_id,
            task_id=ctx.task_id,
            host_id=host_id,
            dest_site=dest_site,
            mode=nxt.mode,
            status="running",
            seq=nxt.seq,
            since_checkpoint=nxt.since,
            backing_path=nxt.backing,
        )
        s.add(row)
        s.flush()
        row.dr_path = f"{root}/vm{ctx.target_id}-r{row.id}.qcow2"
        row.checkpoint = f"{CHECKPOINT_PREFIX}r{row.id}"
        row.chain_id = row.id if nxt.mode == "full" else nxt.chain_id
    if nxt.mode == "full" and nxt.reason != "first":
        ctx.log.warning(
            "replica_full_fallback reason=%s",
            nxt.reason,
            extra={"fields": {"event": "replica_full_fallback", "vm_id": ctx.target_id, "reason": nxt.reason}},
        )


def _backup_on_host(ctx: StepContext, row: Replica, vm: Vm, uri: str, c: threading.Event):
    # Leftovers of an interrupted attempt: a running job, this replica's checkpoint, a half-written target.
    check(c)
    stop_backup_job(ctx.driver, uri, vm.name)
    check(c)
    if row.checkpoint in ctx.driver.list_checkpoints(uri, vm.name):
        ctx.driver.delete_checkpoint(uri, vm.name, row.checkpoint)
    check(c)
    if ctx.driver.disk_exists(row.dr_path):
        ctx.driver.delete_disk(row.dr_path)
    check(c)
    if row.mode == "full":
        ctx.driver.create_blank_disk(row.dr_path, like=vm.disk_path)
    else:
        ctx.driver.create_disk_overlay(row.backing_path, row.dr_path)
    check(c)
    with ctx.session_factory() as s, s.begin():
        s.get(Replica, row.id).snapshot_time = datetime.now(UTC)
    check(c)
    return ctx.driver.backup_domain(uri, vm.name, row.dr_path, row.checkpoint, row.since_checkpoint)


def backup(ctx: StepContext) -> None:
    row = _need_row(ctx)
    if row.status == "succeeded":
        return
    vm = _vm(ctx)
    uri = _uri(ctx, row.host_id)
    result = _watched(ctx, row.host_id, lambda c: _backup_on_host(ctx, row, vm, uri, c))
    with ctx.session_factory() as s, s.begin():
        s.get(Replica, row.id).duration_ms = result.duration_ms


def record(ctx: StepContext) -> None:
    row = _need_row(ctx)
    if row.status == "succeeded":
        return
    # DR storage only (no host URI): not watched, a dead source must not discard a complete replica (D-045)
    size = ctx.driver.disk_allocation(row.dr_path)
    with ctx.session_factory() as s, s.begin():
        r = s.get(Replica, row.id)
        r.size_bytes = size
        # the worker clock, like snapshot_time in `backup`: achieved_rpo_s subtracts the two, so DB/worker skew
        # must not leak into it
        r.finished_at = datetime.now(UTC)
        r.status = "succeeded"
        mode, duration = r.mode, r.duration_ms
    ctx.log.info(
        "replica_succeeded",
        extra={
            "fields": {
                "event": "replica_succeeded",
                "vm_id": ctx.target_id,
                "replica_id": row.id,
                "mode": mode,
                "size_bytes": size,
                "duration_ms": duration,
            }
        },
    )


def backup_into_chain(ctx: StepContext, vm_id: int, task_id: int, dest_site: str) -> int:
    """Plan (full or incremental), back up into the new replica file and mark it succeeded; returns the replica id.
    Every phase checks the real state first, so re-running after a crash resumes where it stopped."""
    if (ctx.target_id, ctx.task_id) != (vm_id, task_id):
        raise ValueError("vm_id/task_id do not match the step context")
    plan(ctx, dest_site)
    backup(ctx)
    record(ctx)
    return _need_row(ctx).id
