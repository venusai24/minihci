from datetime import UTC, datetime

from sqlalchemy import select

from minihci.dr import backup as dr_backup
from minihci.dr.backup import CHECKPOINT_PREFIX, _info, _need_row, _row, _succeeded, _uri, _vm, stop_backup_job
from minihci.dr.chain import prune_ids
from minihci.dr.paths import dest_site_for
from minihci.dr.pins import pinned_replica_ids
from minihci.driver.base import CheckpointNotFound, DomainNotFound, DriverError, HostDriver, HostUnreachable
from minihci.models import Host, ProtectionPolicy, Replica, Task, Vm
from minihci.tasks.executor import Step, StepContext, TaskType
from minihci.tasks.registry import register

# D-034/D-035: one task = one replica (a full copy or an incremental overlay on the previous one).
# The worker already holds the per-VM advisory lock. Every step checks the real state first; the replicas row is the
# record of intent, written before any file or checkpoint exists. MiniHCI only ever touches checkpoints named
# `minihci-*`: the libvirt driver does not guard names, so the guard lives here.


def delete_minihci_checkpoints(
    driver: HostDriver, uri: str, name: str, keep: str | None = None, alive=lambda: None
) -> None:
    """Delete every `minihci-*` checkpoint of the domain except `keep`. Foreign checkpoints are never touched."""
    for cp in driver.list_checkpoints(uri, name):
        if cp.startswith(CHECKPOINT_PREFIX) and cp != keep:
            alive()
            try:
                driver.delete_checkpoint(uri, name, cp)
            except CheckpointNotFound:
                pass


def undo_backup(ctx: StepContext) -> None:
    row = _row(ctx)
    if row is None or row.status != "running":
        return  # a succeeded replica (a later step failed) must keep its file and checkpoint
    vm = _vm(ctx)
    # Each domain part may fail (domain gone, host down, job still unwinding); none of that may keep the file here.
    try:
        if dr_backup._host_dead(ctx, row.host_id):
            raise HostUnreachable("source host is dead")  # skip host calls: they could hang and keep the VM lock
        uri = _uri(ctx, row.host_id)
        try:
            stop_backup_job(ctx.driver, uri, vm.name)
        except (DriverError, RuntimeError) as e:
            ctx.log.warning("undo_backup: could not stop the backup job: %s", e)
        if row.checkpoint.startswith(CHECKPOINT_PREFIX) and row.checkpoint in ctx.driver.list_checkpoints(uri, vm.name):
            ctx.driver.delete_checkpoint(uri, vm.name, row.checkpoint)
    except (DomainNotFound, HostUnreachable):
        pass
    except DriverError as e:
        ctx.log.warning("undo_backup: could not drop checkpoint %s: %s", row.checkpoint, e)
    if row.dr_path and ctx.driver.disk_exists(row.dr_path):
        ctx.driver.delete_disk(row.dr_path)


def plan(ctx: StepContext) -> None:
    with ctx.session_factory() as s:
        vm = s.get(Vm, ctx.target_id)
        dest_site = dest_site_for(s.get(Host, vm.host_id).site)  # D-041: the destination follows the source site
    dr_backup.plan(ctx, dest_site)


def backup(ctx: StepContext) -> None:
    dr_backup.backup(ctx)


def record(ctx: StepContext) -> None:
    dr_backup.record(ctx)


def trim_checkpoints(ctx: StepContext) -> None:
    row = _need_row(ctx)
    vm = _vm(ctx)
    uri = _uri(ctx, row.host_id)
    dr_backup._watched(
        ctx,
        row.host_id,
        lambda c: delete_minihci_checkpoints(
            ctx.driver, uri, vm.name, keep=row.checkpoint, alive=lambda: dr_backup.check(c)
        ),
    )


def _warn_undeletable(ctx: StepContext, rid: int, path: str | None, err: Exception) -> None:
    ctx.log.warning(
        "replica_file_delete_failed replica_id=%s path=%s: %s",
        rid,
        path,
        err,
        extra={
            "fields": {
                "event": "replica_file_delete_failed",
                "vm_id": ctx.target_id,
                "replica_id": rid,
                "path": path,
            }
        },
    )


def sweep_dead_rows(ctx: StepContext) -> None:
    """Converge leftovers of attempts whose undo did not finish: files of `failed` rows, and of `running` rows whose
    task is no longer open. Never touches a running row whose task is still open."""
    with ctx.session_factory() as s:
        dead = [
            (r.id, r.status, r.dr_path)
            for r in s.scalars(
                select(Replica)
                .join(Task, Task.id == Replica.task_id)
                .where(
                    Replica.vm_id == ctx.target_id,
                    (Replica.status == "failed")
                    | ((Replica.status == "running") & Task.state.in_(("failed", "rolled_back"))),
                )
            )
        ]
    for rid, status, path in dead:
        try:
            if path and ctx.driver.disk_exists(path):
                ctx.driver.delete_disk(path)
        except DriverError as e:
            _warn_undeletable(ctx, rid, path, e)
            continue  # leave the row as it is; the next run retries
        if status == "running":
            with ctx.session_factory() as s, s.begin():
                row = s.get(Replica, rid)
                if row.status == "running":
                    row.status = "failed"
                    row.finished_at = datetime.now(UTC)
            ctx.log.info(
                "replica_swept",
                extra={"fields": {"event": "replica_swept", "vm_id": ctx.target_id, "replica_id": rid}},
            )


def prune(ctx: StepContext) -> None:
    row = _need_row(ctx)
    _prune(ctx, row.dest_site)  # DR files and DB rows only: nothing here talks to the source host (D-045)


def _prune(ctx: StepContext, dest_site: str) -> None:
    sweep_dead_rows(ctx)
    with ctx.session_factory() as s:
        policy = s.get(ProtectionPolicy, ctx.target_id)
        retention = policy.retention if policy else 1
        infos = [_info(r) for r in _succeeded(s, ctx.target_id, dest_site)]
        pinned = pinned_replica_ids(s, ctx.target_id)
    paths = {r.id: r.dr_path for r in infos}
    chain = {r.id: (r.chain_id, r.seq) for r in infos}
    stuck: dict[int, int] = {}  # chain_id -> seq of a row whose file could not be deleted
    for rid in prune_ids(infos, retention, pinned):
        chain_id, seq = chain[rid]
        if chain_id in stuck and seq < stuck[chain_id]:
            continue  # never delete a backing file while a child that needs it still exists
        try:
            if ctx.driver.disk_exists(paths[rid]):
                ctx.driver.delete_disk(paths[rid])
        except DriverError as e:
            stuck[chain_id] = seq
            _warn_undeletable(ctx, rid, paths[rid], e)
            continue
        with ctx.session_factory() as s, s.begin():
            s.get(Replica, rid).status = "pruned"
        ctx.log.info(
            "replica_pruned",
            extra={"fields": {"event": "replica_pruned", "vm_id": ctx.target_id, "replica_id": rid}},
        )


def mark_failed(ctx: StepContext) -> None:
    with ctx.session_factory() as s, s.begin():
        row = s.scalars(select(Replica).where(Replica.task_id == ctx.task_id)).one_or_none()
        if row is not None and row.status == "running":
            row.status = "failed"
            row.finished_at = datetime.now(UTC)


VM_REPLICATE = register(
    TaskType(
        "vm.replicate",
        "vm",
        [
            Step("plan", plan),
            Step("backup", backup, undo_backup),
            Step("record", record),
            Step("trim_checkpoints", trim_checkpoints),
            Step("prune", prune),
        ],
        mark_failed,
    )
)
