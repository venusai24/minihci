from datetime import UTC, datetime

from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert

from minihci.dr.backup import backup_into_chain
from minihci.driver.base import DomainSpec, DomainState, DriverError, HostUnreachable
from minihci.models import DrFailback, Host, ProtectionPolicy, Replica, Vm
from minihci.scheduler.config import load_config
from minihci.scheduler.placement import NoCapacity, fits, place
from minihci.tasks.executor import Step, StepContext, TaskType
from minihci.tasks.locks import LOCK_NAMESPACE
from minihci.tasks.registry import register
from minihci.tasks.types.vm_dr_failover import _aware, _step_ran
from minihci.tasks.types.vm_replicate import mark_failed, undo_backup

# D-041 stage B: planned failback. Params: to_host_id (a primary-site host, or None to place). These steps run up to
# the point of no return: the DR guest is paused, one final increment is shipped to the primary root, the DR guest is
# stopped. Until then every undo leaves the guest running at DR (the VM row still points at the DR host). Then an
# overlay on the final replica boots on the primary host and `switch` (which sets running_at, as D-037) commits; after
# it no undo may touch the primary copy. row.disk_path (the overlay) then equals vms.disk_path, which pins
# row.replica_id (the final replica, the overlay's backing file) against pruning (D-042/D-043).


def _row(ctx: StepContext) -> DrFailback | None:
    with ctx.session_factory() as s:
        row = s.scalars(select(DrFailback).where(DrFailback.task_id == ctx.task_id)).one_or_none()
        if row is not None:
            s.expunge(row)
        return row


def _need_row(ctx: StepContext) -> DrFailback:
    row = _row(ctx)
    if row is None:
        raise RuntimeError("record has not written a dr_failbacks row")
    return row


def _dr_domain(ctx: StepContext, row: DrFailback) -> tuple[str, str, DomainState | None]:
    with ctx.session_factory() as s:
        name = s.get(Vm, ctx.target_id).name
        uri = s.get(Host, row.from_host_id).libvirt_uri
    return uri, name, ctx.driver.domain_state(uri, name)


def record(ctx: StepContext) -> None:
    if _row(ctx) is not None:
        return  # resumed: keep the target already chosen
    with ctx.session_factory() as s, s.begin():
        s.execute(text("SELECT pg_advisory_xact_lock(:ns, 0)"), {"ns": LOCK_NAMESPACE["scheduler"]})
        vm = s.get(Vm, ctx.target_id)
        src = s.get(Host, vm.host_id)
        if src.site != "dr":
            raise RuntimeError(f"vm {vm.name} is not on a DR host")
        if vm.desired_state != "running" or vm.actual_state != "running":
            raise RuntimeError(f"vm {vm.name} is {vm.desired_state}/{vm.actual_state}, not running")
        policy = s.get(ProtectionPolicy, vm.id)
        if policy is None or not policy.enabled:  # final_sync's plan needs it; refuse before any pause
            raise RuntimeError(f"reverse protection is not enabled for vm {vm.name}")
        reverse = s.scalars(
            select(Replica.id)
            .where(Replica.vm_id == vm.id, Replica.dest_site == "primary", Replica.status == "succeeded")
            .limit(1)
        ).first()
        if reverse is None:
            raise RuntimeError(f"vm {vm.name} has no succeeded reverse replica to fail back from")
        rows = s.execute(
            select(Vm.host_id, func.sum(Vm.vcpus), func.sum(Vm.mem_mb))
            .where(Vm.desired_state != "absent", Vm.id != vm.id)
            .group_by(Vm.host_id)
        )
        usage = {hid: (int(c), int(m)) for hid, c, m in rows}
        config = load_config(s)
        if (to_id := ctx.params.get("to_host_id")) is not None:
            target = s.get(Host, to_id)
            if target is None or not fits(vm, target, usage, config, allow_dr=False):
                raise RuntimeError(f"host {to_id} is not a ready primary host with capacity for vm {vm.name}")
        else:
            try:
                target = place(vm, list(s.scalars(select(Host).order_by(Host.id))), usage, config)
            except NoCapacity as e:
                raise RuntimeError(f"no primary host has capacity for vm {vm.name}") from e
        s.execute(
            pg_insert(DrFailback)
            .values(
                task_id=ctx.task_id,
                vm_id=vm.id,
                from_host_id=src.id,
                to_host_id=target.id,
                from_disk_path=vm.disk_path,
                disk_path=f"{ctx.settings.primary_replica_root}/vm{vm.id}-failback-t{ctx.task_id}.qcow2",
            )
            .on_conflict_do_nothing(index_elements=["task_id"])
        )


def pause_dr(ctx: StepContext) -> None:
    row = _need_row(ctx)
    uri, name, state = _dr_domain(ctx, row)
    if state != DomainState.PAUSED:
        ctx.driver.suspend_domain(uri, name)  # DomainNotFound / DriverError unless running
    with ctx.session_factory() as s, s.begin():
        r = s.get(DrFailback, row.id)
        if r.paused_at is None:
            r.paused_at = datetime.now(UTC)


def undo_dr_guest(ctx: StepContext) -> None:
    """Leave the guest running at DR: resume it if paused, start it if it was stopped and the VM row still points at
    the DR host."""
    row = _row(ctx)
    if row is None:
        return
    uri, name, state = _dr_domain(ctx, row)
    if state == DomainState.PAUSED:
        ctx.driver.resume_domain(uri, name)
    elif state == DomainState.SHUT_OFF:
        with ctx.session_factory() as s:
            on_dr = s.get(Vm, ctx.target_id).host_id == row.from_host_id
        if on_dr:
            ctx.driver.start_domain(uri, name)


def final_sync(ctx: StepContext) -> None:
    row = _need_row(ctx)
    rid = backup_into_chain(ctx, ctx.target_id, ctx.task_id, "primary")
    with ctx.session_factory() as s, s.begin():
        size = s.get(Replica, rid).size_bytes
        r = s.get(DrFailback, row.id)
        r.replica_id, r.final_sync_bytes = rid, size


def stop_dr(ctx: StepContext) -> None:
    uri, name, state = _dr_domain(ctx, _need_row(ctx))
    if state is not None and state.active:
        ctx.driver.destroy_domain(uri, name)
    state = ctx.driver.domain_state(uri, name)
    if state is not None and state.active:
        raise RuntimeError(f"DR domain {name} is still {state.value} after destroy")


def _refuse_if_switched(row: DrFailback | None, vm_id: int) -> None:
    if row is not None and row.running_at is not None:
        raise RuntimeError(f"failback already switched vm {vm_id} to the primary copy; leaving it in place")


def _target(ctx: StepContext, row: DrFailback) -> tuple[str, str]:
    with ctx.session_factory() as s:
        return s.get(Host, row.to_host_id).libvirt_uri, s.get(Vm, ctx.target_id).name


def prepare_disk(ctx: StepContext) -> None:
    row = _need_row(ctx)
    if row.running_at is not None:
        return
    with ctx.session_factory() as s:
        replica = s.get(Replica, row.replica_id)
        base, status = replica.dr_path, replica.status
    if status != "succeeded" or not base or not ctx.driver.disk_exists(base):
        raise RuntimeError(f"replica {row.replica_id} ({status}) file {base} is missing; refusing to fail back")
    if not ctx.driver.disk_exists(row.disk_path):
        ctx.driver.create_disk_overlay(base, row.disk_path)


def undo_prepare_disk(ctx: StepContext) -> None:
    row = _row(ctx)
    if row is None:
        return
    _refuse_if_switched(row, ctx.target_id)
    if ctx.driver.disk_exists(row.disk_path):  # named after this task: only ever ours
        ctx.driver.delete_disk(row.disk_path)


def define_domain(ctx: StepContext) -> None:
    row = _need_row(ctx)
    if row.running_at is not None:
        return
    uri, name = _target(ctx, row)
    state = ctx.driver.domain_state(uri, name)
    if state is not None and state.active:  # never ours: this step runs before our start_domain
        raise RuntimeError(f"a domain named {name} is already {state.value} on the target host; refusing")
    if state is not None:  # shut-off leftover of unknown disk: replace it with this task's spec
        ctx.driver.undefine_domain(uri, name)
    with ctx.session_factory() as s:
        vm = s.get(Vm, ctx.target_id)
        spec = DomainSpec(name=name, vcpus=vm.vcpus, mem_mb=vm.mem_mb, disk_path=row.disk_path)
    ctx.driver.define_domain(uri, spec)


def undo_define_domain(ctx: StepContext) -> None:
    row = _row(ctx)
    if row is None:
        return
    _refuse_if_switched(row, ctx.target_id)
    uri, name = _target(ctx, row)
    state = ctx.driver.domain_state(uri, name)
    if state is None:
        return
    if state.active:
        if not _step_ran(ctx, "start_domain"):  # the foreign domain define_domain refused: leave it
            ctx.log.warning("dr_failback_foreign_domain_kept", extra={"fields": {"vm_id": ctx.target_id}})
            return
        ctx.driver.destroy_domain(uri, name)
    ctx.driver.undefine_domain(uri, name)


def start_domain(ctx: StepContext) -> None:
    uri, name = _target(ctx, _need_row(ctx))
    if ctx.driver.domain_state(uri, name) != DomainState.RUNNING:
        ctx.driver.start_domain(uri, name)


def undo_start_domain(ctx: StepContext) -> None:
    row = _row(ctx)
    if row is None:
        return
    _refuse_if_switched(row, ctx.target_id)
    uri, name = _target(ctx, row)
    state = ctx.driver.domain_state(uri, name)
    if state is not None and state.active:
        ctx.driver.destroy_domain(uri, name)


def switch(ctx: StepContext) -> None:
    with ctx.session_factory() as s, s.begin():
        row = s.scalars(select(DrFailback).where(DrFailback.task_id == ctx.task_id).with_for_update()).one()
        vm = s.get(Vm, ctx.target_id)
        vm.host_id = row.to_host_id
        vm.disk_path = row.disk_path
        vm.desired_state = "running"
        vm.actual_state = "running"
        vm.state_reason = None
        policy = s.get(ProtectionPolicy, vm.id)
        if policy is not None:
            policy.enabled = False  # reverse protection ends; the operator re-enables forward protection
        if row.running_at is None:
            now = datetime.now(UTC)
            row.running_at = now
            ms = int((now - _aware(row.paused_at)).total_seconds() * 1000)
            row.failback_ms = min(2**31 - 1, max(0, ms))  # int32 column
            row.data_loss_s = 0.0  # the DR guest was paused before the final sync
        fields = {
            "event": "dr_failback_running",
            "vm_id": vm.id,
            "replica_id": row.replica_id,
            "to_host_id": row.to_host_id,
            "failback_ms": row.failback_ms,
        }
    ctx.log.info("dr_failback_running", extra={"fields": fields})
    ctx.log.warning(
        "dr_failback_unprotected: forward protection is off; re-enable it",
        extra={"fields": {"event": "dr_failback_unprotected", "vm_id": ctx.target_id, "task_id": ctx.task_id}},
    )


def release_dr(ctx: StepContext) -> None:
    """Best effort after the switch: undefine the stopped DR domain. Never deletes a disk; errors are swallowed
    (host.reclaim / reconcile cover a leftover)."""
    row = _need_row(ctx)
    if row.running_at is None:
        return
    try:
        uri, name, state = _dr_domain(ctx, row)
        if state is not None and not state.active:
            ctx.driver.undefine_domain(uri, name)
    except (HostUnreachable, DriverError) as e:
        fields = {"event": "dr_failback_release_failed", "vm_id": ctx.target_id, "error": str(e)}
        ctx.log.warning("dr_failback_release_failed: %s", e, extra={"fields": fields})


def on_rolled_back(ctx: StepContext) -> None:
    mark_failed(ctx)  # a rolled-back final_sync must not leave its replica row `running`
    ctx.log.warning(
        "dr_failback_rolled_back", extra={"fields": {"event": "dr_failback_rolled_back", "vm_id": ctx.target_id}}
    )


VM_DR_FAILBACK = register(
    TaskType(
        "vm.dr_failback",
        "vm",
        [
            Step("record", record),
            Step("pause_dr", pause_dr, undo_dr_guest),
            Step("final_sync", final_sync, undo_backup),
            Step("stop_dr", stop_dr, undo_dr_guest),
            Step("prepare_disk", prepare_disk, undo_prepare_disk),
            Step("define_domain", define_domain, undo_define_domain),
            Step("start_domain", start_domain, undo_start_domain),
            Step("switch", switch),
            Step("release_dr", release_dr),
        ],
        on_rolled_back,
    )
)
