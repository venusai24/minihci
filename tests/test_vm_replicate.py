import logging
import os

import pytest
from sqlalchemy import select

from minihci.config import Settings
from minihci.dr import backup as dr_backup
from minihci.driver.base import DomainState, DriverError
from minihci.driver.fake import FAKE_BLOCK_BYTES, FakeDriver
from minihci.models import Host, ProtectionPolicy, Replica, Task, Vm
from minihci.tasks.engine import enqueue
from minihci.tasks.executor import StepContext
from minihci.tasks.types import vm_replicate as vr
from tests.helpers import add_ready_host
from tests.test_vm_migrate import URI_B, migrate
from tests.test_vm_power import URI, make_vm, run


@pytest.fixture
def driver():
    return FakeDriver()


@pytest.fixture
def host_id(session_factory, driver):
    return add_ready_host(session_factory, driver)


@pytest.fixture
def vm(session_factory, driver, host_id):
    vm_id = make_vm(session_factory, driver, host_id)
    protect(session_factory, vm_id, retention=5)
    return vm_id


def protect(session_factory, vm_id, retention=5, enabled=True):
    with session_factory() as s, s.begin():
        s.merge(ProtectionPolicy(vm_id=vm_id, interval_s=60, retention=retention, enabled=enabled))


def replicate(session_factory, driver, vm_id):
    return run(session_factory, driver, "replicate", vm_id)


def rows(session_factory, vm_id=None):
    with session_factory() as s:
        q = select(Replica).order_by(Replica.id)
        return list(s.scalars(q))


def disk_path(session_factory, vm_id):
    with session_factory() as s:
        return s.get(Vm, vm_id).disk_path


def step_ctx(session_factory, driver, vm_id):
    with session_factory() as s, s.begin():
        tid = enqueue(s, "vm.replicate", vm_id, {}).id
    return StepContext(
        task_id=tid,
        target_id=vm_id,
        params={},
        driver=driver,
        session_factory=session_factory,
        settings=Settings(),
        log=logging.getLogger("minihci.tasks"),
    )


def test_first_replica_full_then_incremental(session_factory, driver, vm):
    driver.write_blocks(URI, "web1", [1, 2, 3])
    t1 = replicate(session_factory, driver, vm)
    assert t1.state == "succeeded"
    driver.write_blocks(URI, "web1", [2, 7])
    t2 = replicate(session_factory, driver, vm)
    assert t2.state == "succeeded"
    first, second = rows(session_factory)
    assert (first.mode, second.mode) == ("full", "incremental")
    assert first.status == second.status == "succeeded"
    assert first.chain_id == first.id and second.chain_id == first.id
    assert second.backing_path == first.dr_path and second.since_checkpoint == first.checkpoint
    assert first.dr_path == f"/srv/minihci/dr/vm{vm}-r{first.id}.qcow2"
    assert driver.read_disk(second.dr_path) == driver.read_disk(disk_path(session_factory, vm))
    assert second.size_bytes == 2 * FAKE_BLOCK_BYTES
    assert first.size_bytes == 3 * FAKE_BLOCK_BYTES
    assert driver.list_checkpoints(URI, "web1") == [f"minihci-r{second.id}"]


def test_checkpoint_missing_falls_back_to_full(session_factory, driver, host_id, vm, caplog):
    add_ready_host(session_factory, driver, name="b", uri=URI_B)
    with session_factory() as s:
        dst = s.scalars(select(Host).where(Host.name == "b")).one().id
    driver.write_blocks(URI, "web1", [1])
    assert replicate(session_factory, driver, vm).state == "succeeded"
    assert migrate(session_factory, driver, vm, host_id, dst).state == "succeeded"
    assert driver.list_checkpoints(URI_B, "web1") == []
    with caplog.at_level(logging.INFO):
        assert replicate(session_factory, driver, vm).state == "succeeded"
    assert [r.mode for r in rows(session_factory)] == ["full", "full"]
    fallback = [r for r in caplog.records if getattr(r, "fields", {}).get("event") == "replica_full_fallback"]
    assert len(fallback) == 1 and fallback[0].fields["reason"] == "checkpoint_missing"
    assert "reason=checkpoint_missing" in fallback[0].getMessage()


def test_first_full_does_not_log_fallback(session_factory, driver, vm, caplog):
    with caplog.at_level(logging.INFO):
        replicate(session_factory, driver, vm)
    assert not [r for r in caplog.records if getattr(r, "fields", {}).get("event") == "replica_full_fallback"]


def test_backup_step_rerun_after_partial_state(session_factory, driver, vm):
    driver.write_blocks(URI, "web1", [1, 2, 3])
    ctx = step_ctx(session_factory, driver, vm)
    vr.plan(ctx)
    (row,) = rows(session_factory)
    # leftovers: the target file, a stray checkpoint of this replica (via a scratch backup), a running job
    driver.create_blank_disk("/scratch.qcow2", like=disk_path(session_factory, vm))
    driver.backup_domain(URI, "web1", "/scratch.qcow2", row.checkpoint, None)
    driver.create_blank_disk(row.dr_path, like=disk_path(session_factory, vm))
    driver.set_backup_job(URI, "web1", True)
    vr.backup(ctx)
    assert driver.backup_active(URI, "web1") is False
    assert driver.read_disk(row.dr_path) == driver.read_disk(disk_path(session_factory, vm))
    assert driver.list_checkpoints(URI, "web1") == [row.checkpoint]


def test_injected_backup_failure_rolls_back(session_factory, driver, vm):
    driver.fail = {"backup_domain": 1}
    t = replicate(session_factory, driver, vm)
    assert t.state == "rolled_back"
    (row,) = rows(session_factory)
    assert row.status == "failed"
    assert not driver.disk_exists(row.dr_path)
    assert driver.list_checkpoints(URI, "web1") == []
    # and the next attempt starts clean with a full replica
    assert replicate(session_factory, driver, vm).state == "succeeded"
    assert [r.status for r in rows(session_factory)] == ["failed", "succeeded"]


def test_later_step_failure_keeps_succeeded_replica(session_factory, driver, vm):
    """Review focus: undo of `backup` must never destroy a replica that `record` already marked succeeded."""
    ctx = step_ctx(session_factory, driver, vm)
    vr.plan(ctx)
    vr.backup(ctx)
    vr.record(ctx)
    vr.undo_backup(ctx)
    vr.mark_failed(ctx)
    (row,) = rows(session_factory)
    assert row.status == "succeeded" and driver.disk_exists(row.dr_path)
    assert driver.list_checkpoints(URI, "web1") == [row.checkpoint]


def test_each_step_safe_to_rerun(session_factory, driver, vm):
    driver.write_blocks(URI, "web1", [1, 2])
    for _ in range(2):  # second round is an incremental so prune/trim have something to look at
        ctx = step_ctx(session_factory, driver, vm)
        for step in (vr.plan, vr.backup, vr.record, vr.trim_checkpoints, vr.prune):
            step(ctx)
            before = (
                [(r.id, r.status, r.size_bytes, r.dr_path) for r in rows(session_factory)],
                driver.list_checkpoints(URI, "web1"),
                {r.dr_path: driver.read_disk(r.dr_path) for r in rows(session_factory)},
            )
            step(ctx)
            after = (
                [(r.id, r.status, r.size_bytes, r.dr_path) for r in rows(session_factory)],
                driver.list_checkpoints(URI, "web1"),
                {r.dr_path: driver.read_disk(r.dr_path) for r in rows(session_factory)},
            )
            assert before == after, step.__name__
        driver.write_blocks(URI, "web1", [5])
    assert [r.mode for r in rows(session_factory)] == ["full", "incremental"]


def test_retention_prunes_whole_old_chain(session_factory, driver, host_id):
    vm_id = make_vm(session_factory, driver, host_id)
    protect(session_factory, vm_id, retention=2)
    for i in range(5):
        driver.write_blocks(URI, "web1", [i])
        assert replicate(session_factory, driver, vm_id).state == "succeeded"
    allrows = rows(session_factory)
    pruned = [r for r in allrows if r.status == "pruned"]
    live = [r for r in allrows if r.status == "succeeded"]
    assert pruned and live
    for r in pruned:
        assert not driver.disk_exists(r.dr_path)
    for r in live:
        assert driver.disk_exists(r.dr_path)
        if r.backing_path:
            assert driver.disk_exists(r.backing_path)
    assert driver.read_disk(live[-1].dr_path) == driver.read_disk(disk_path(session_factory, vm_id))


def test_foreign_checkpoint_survives_trim_and_undo(session_factory, driver, vm):
    driver.create_blank_disk("/scratch.qcow2", like=disk_path(session_factory, vm))
    driver.backup_domain(URI, "web1", "/scratch.qcow2", "user-ckpt", None)
    assert replicate(session_factory, driver, vm).state == "succeeded"
    (row,) = rows(session_factory)
    assert sorted(driver.list_checkpoints(URI, "web1")) == sorted(["user-ckpt", row.checkpoint])
    # a stale minihci checkpoint is trimmed, the foreign one stays
    driver.create_blank_disk("/s2.qcow2", like=disk_path(session_factory, vm))
    driver.backup_domain(URI, "web1", "/s2.qcow2", "minihci-r12345", None)
    vr.trim_checkpoints(step_ctx_for(session_factory, driver, vm, row))
    assert sorted(driver.list_checkpoints(URI, "web1")) == sorted(["user-ckpt", row.checkpoint])


def step_ctx_for(session_factory, driver, vm_id, row):
    ctx = step_ctx(session_factory, driver, vm_id)
    return StepContext(**{**ctx.__dict__, "task_id": row.task_id})


def test_refuses_vm_not_running(session_factory, driver, host_id):
    vm_id = make_vm(session_factory, driver, host_id, running=False)
    protect(session_factory, vm_id)
    t = replicate(session_factory, driver, vm_id)
    assert t.state == "rolled_back" and "not running" in t.error
    assert rows(session_factory) == []


def test_refuses_dr_site_vm(session_factory, driver, host_id, vm):
    with session_factory() as s, s.begin():
        s.get(Host, host_id).site = "dr"
    t = replicate(session_factory, driver, vm)
    assert t.state == "succeeded"  # M8A: a VM at the DR site replicates back to the primary root
    assert [r.dest_site for r in rows(session_factory)] == ["primary"]


def test_refuses_without_enabled_policy(session_factory, driver, vm):
    protect(session_factory, vm, enabled=False)
    t = replicate(session_factory, driver, vm)
    assert t.state == "rolled_back" and "policy" in t.error


def test_dr_files_flat_under_dr_root(session_factory, driver, vm):
    replicate(session_factory, driver, vm)
    (row,) = rows(session_factory)
    assert os.path.dirname(row.dr_path) == Settings().dr_root
    assert driver.domain_state(URI, "web1") == DomainState.RUNNING


def leftovers(session_factory, driver, vm, abort_polls):
    """plan done, plus a stray checkpoint of this replica, its target file and a job that unwinds slowly."""
    ctx = step_ctx(session_factory, driver, vm)
    vr.plan(ctx)
    (row,) = rows(session_factory)
    driver.create_blank_disk("/scratch.qcow2", like=disk_path(session_factory, vm))
    driver.backup_domain(URI, "web1", "/scratch.qcow2", row.checkpoint, None)
    driver.create_blank_disk(row.dr_path, like=disk_path(session_factory, vm))
    driver.set_backup_job(URI, "web1", True, abort_polls=abort_polls)
    return ctx, row


def test_backup_waits_for_aborted_job(session_factory, driver, vm, monkeypatch):
    sleeps = []
    monkeypatch.setattr(dr_backup, "_sleep", sleeps.append, raising=False)
    ctx, row = leftovers(session_factory, driver, vm, abort_polls=3)
    vr.backup(ctx)
    assert sleeps  # it polled instead of racing the unwinding job
    assert driver.backup_active(URI, "web1") is False
    assert driver.list_checkpoints(URI, "web1") == [row.checkpoint]


def test_backup_survives_abort_race(session_factory, driver, vm, monkeypatch):
    """The job ends between backup_active and abort_backup: 'no backup job' is success."""
    monkeypatch.setattr(dr_backup, "_sleep", lambda s: None, raising=False)
    ctx, row = leftovers(session_factory, driver, vm, abort_polls=0)
    real = driver.abort_backup

    def racing(uri, name):
        real(uri, name)  # the job is gone now
        real(uri, name)  # second abort raises DriverError("no backup job")

    monkeypatch.setattr(driver, "abort_backup", racing)
    vr.backup(ctx)
    assert driver.list_checkpoints(URI, "web1") == [row.checkpoint]


def test_backup_gives_up_if_job_never_ends(session_factory, driver, vm, monkeypatch):
    monkeypatch.setattr(dr_backup, "_sleep", lambda s: None, raising=False)
    ctx, _ = leftovers(session_factory, driver, vm, abort_polls=10_000)
    with pytest.raises(RuntimeError, match="still active"):
        vr.backup(ctx)


def test_undo_waits_for_aborted_job(session_factory, driver, vm, monkeypatch):
    monkeypatch.setattr(dr_backup, "_sleep", lambda s: None, raising=False)
    ctx, row = leftovers(session_factory, driver, vm, abort_polls=3)
    vr.undo_backup(ctx)
    assert driver.list_checkpoints(URI, "web1") == []
    assert not driver.disk_exists(row.dr_path)


def test_undo_still_deletes_file_when_domain_parts_fail(session_factory, driver, vm, monkeypatch):
    monkeypatch.setattr(dr_backup, "_sleep", lambda s: None, raising=False)
    ctx, row = leftovers(session_factory, driver, vm, abort_polls=0)
    driver.fail = {"delete_checkpoint": 5, "abort_backup": 5}
    vr.undo_backup(ctx)
    assert not driver.disk_exists(row.dr_path)


def failing_delete(driver, monkeypatch, bad_paths):
    real = driver.delete_disk

    def delete_disk(path):
        if path in bad_paths:
            raise DriverError(f"cannot delete {path}")
        real(path)

    monkeypatch.setattr(driver, "delete_disk", delete_disk)


def test_sweep_isolates_a_failing_dead_row(session_factory, driver, host_id, monkeypatch):
    monkeypatch.setattr(dr_backup, "_sleep", lambda s: None, raising=False)
    vm_id = make_vm(session_factory, driver, host_id)
    protect(session_factory, vm_id, retention=1)
    for i in range(3):  # chain_full every time with retention 1: rows 1,2 become prunable after the 3rd
        driver.write_blocks(URI, "web1", [i])
        if i < 2:
            assert replicate(session_factory, driver, vm_id).state == "succeeded"
    dead = []
    for _ in range(2):  # two failed rows with files left behind
        ctx = step_ctx(session_factory, driver, vm_id)
        vr.plan(ctx)
        row = rows(session_factory)[-1]
        driver.create_blank_disk(row.dr_path, like=disk_path(session_factory, vm_id))
        with session_factory() as s, s.begin():
            s.get(Replica, row.id).status = "failed"
            s.get(Task, ctx.task_id).state = "failed"  # keep drain() from picking the task up
        dead.append(row)
    old = [r for r in rows(session_factory) if r.status == "succeeded"]
    failing_delete(driver, monkeypatch, {dead[0].dr_path})
    assert replicate(session_factory, driver, vm_id).state == "succeeded"
    by_id = {r.id: r for r in rows(session_factory)}
    assert driver.disk_exists(dead[0].dr_path) and by_id[dead[0].id].status == "failed"
    assert not driver.disk_exists(dead[1].dr_path)
    assert by_id[old[0].id].status == "pruned" and not driver.disk_exists(old[0].dr_path)


def test_retention_prune_isolates_a_failing_row(session_factory, driver, host_id, monkeypatch):
    monkeypatch.setattr(dr_backup, "_sleep", lambda s: None, raising=False)
    vm_id = make_vm(session_factory, driver, host_id)
    protect(session_factory, vm_id, retention=1)
    for i in range(3):
        driver.write_blocks(URI, "web1", [i])
        assert replicate(session_factory, driver, vm_id).state == "succeeded"
    first, second, _third = rows(session_factory)
    # retention 1: each run is a full replica in its own chain; third is kept, first two are doomed
    with session_factory() as s, s.begin():
        for r in (first, second):
            s.get(Replica, r.id).status = "succeeded"
    for r in (first, second):
        driver.create_blank_disk(r.dr_path, like=disk_path(session_factory, vm_id))
    failing_delete(driver, monkeypatch, {first.dr_path})
    ctx = step_ctx(session_factory, driver, vm_id)
    vr.plan(ctx)
    vr.backup(ctx)
    vr.record(ctx)
    vr.prune(ctx)  # must not raise
    by_id = {r.id: r for r in rows(session_factory)}
    assert by_id[first.id].status == "succeeded" and driver.disk_exists(first.dr_path)
    assert by_id[second.id].status == "pruned" and not driver.disk_exists(second.dr_path)


def test_prune_sweeps_dead_rows_but_not_open_ones(session_factory, driver, vm, monkeypatch):
    monkeypatch.setattr(dr_backup, "_sleep", lambda s: None, raising=False)
    # row 1: undo failed, task finished failed, row still running, file still there
    ctx1, row1 = leftovers(session_factory, driver, vm, abort_polls=0)
    with session_factory() as s, s.begin():
        s.get(Task, ctx1.task_id).state = "failed"
    # row 2: a failed row whose file was left behind
    ctx2 = step_ctx(session_factory, driver, vm)
    vr.plan(ctx2)
    row2 = rows(session_factory)[-1]
    driver.create_blank_disk(row2.dr_path, like=disk_path(session_factory, vm))
    with session_factory() as s, s.begin():
        s.get(Replica, row2.id).status = "failed"
    # row 3: running with an OPEN task: must not be touched
    ctx3 = step_ctx(session_factory, driver, vm)
    vr.plan(ctx3)
    row3 = rows(session_factory)[-1]
    driver.create_blank_disk(row3.dr_path, like=disk_path(session_factory, vm))
    vr.prune(ctx3)
    by_id = {r.id: r for r in rows(session_factory)}
    assert by_id[row1.id].status == "failed" and not driver.disk_exists(row1.dr_path)
    assert by_id[row2.id].status == "failed" and not driver.disk_exists(row2.dr_path)
    assert by_id[row3.id].status == "running" and driver.disk_exists(row3.dr_path)


def test_failed_incremental_falls_back_to_full(session_factory, driver, vm, caplog, monkeypatch):
    """F1: after a qemu kill the last checkpoint can be listed while its qcow2 bitmap is gone, so every incremental
    from it fails. The next replica after a failed incremental must be a full copy, not the same incremental again."""
    monkeypatch.setattr(dr_backup, "_sleep", lambda s: None, raising=False)
    driver.write_blocks(URI, "web1", [1, 2, 3])
    assert replicate(session_factory, driver, vm).state == "succeeded"
    driver.write_blocks(URI, "web1", [2, 7])
    driver.fail_next_incremental = 100  # the bitmap is gone: every incremental fails until a full copy is taken
    assert replicate(session_factory, driver, vm).state == "rolled_back"
    with caplog.at_level(logging.INFO):
        assert replicate(session_factory, driver, vm).state == "succeeded"
    _first, failed, full = rows(session_factory)
    assert (failed.mode, failed.status) == ("incremental", "failed")
    assert (full.mode, full.status, full.chain_id, full.seq) == ("full", "succeeded", full.id, 0)
    fallback = [r for r in caplog.records if getattr(r, "fields", {}).get("event") == "replica_full_fallback"]
    assert [r.fields["reason"] for r in fallback] == ["incremental_failed"]
    assert driver.read_disk(full.dr_path) == driver.read_disk(disk_path(session_factory, vm))
    # the bitmap is fresh again: the chain continues incrementally on the new full and compares equal
    driver.fail_next_incremental = 0
    driver.write_blocks(URI, "web1", [9])
    assert replicate(session_factory, driver, vm).state == "succeeded"
    nxt = rows(session_factory)[-1]
    assert (nxt.mode, nxt.chain_id, nxt.backing_path) == ("incremental", full.id, full.dr_path)
    assert driver.read_disk(nxt.dr_path) == driver.read_disk(disk_path(session_factory, vm))


def test_prune_never_deletes_a_backing_file_under_a_live_child(session_factory, driver, host_id, monkeypatch):
    """F9: chain full+incr+incr is doomed and the top incremental's delete fails: its parents (the files it is backed
    by) must stay with their rows unpruned, the failed row stays retriable, and other doomed chains are still pruned."""
    monkeypatch.setattr(dr_backup, "_sleep", lambda s: None, raising=False)
    vm_id = make_vm(session_factory, driver, host_id)
    protect(session_factory, vm_id, retention=3)
    for i in range(9):  # retention 3: chains (1,2,3), (4,5,6), (7,8,9)
        driver.write_blocks(URI, "web1", [i])
        assert replicate(session_factory, driver, vm_id).state == "succeeded"
    allrows = rows(session_factory)
    assert [(r.mode, r.seq) for r in allrows] == [("full", 0), ("incremental", 1), ("incremental", 2)] * 3
    c1, c2 = allrows[0:3], allrows[3:6]
    # bring the two old chains back as succeeded rows with their files, so this prune pass has both to do
    with session_factory() as s, s.begin():
        for r in c1 + c2:
            s.get(Replica, r.id).status = "succeeded"
    for r in c1 + c2:
        driver.create_blank_disk(r.dr_path, like=disk_path(session_factory, vm_id))
    top = c1[2]
    failing_delete(driver, monkeypatch, {top.dr_path})
    vr.prune(step_ctx_for(session_factory, driver, vm_id, allrows[8]))  # must not raise
    by_id = {r.id: r for r in rows(session_factory)}
    for r in c1:  # the top could not be deleted, so its backing chain stays whole
        assert by_id[r.id].status == "succeeded", r.seq
        assert driver.disk_exists(r.dr_path), r.seq
    for r in c2:  # the other doomed chain is pruned in the same pass
        assert by_id[r.id].status == "pruned" and not driver.disk_exists(r.dr_path), r.seq
    # the next pass retries the failed row and, once it goes, the parents after it
    monkeypatch.undo()
    monkeypatch.setattr(dr_backup, "_sleep", lambda s: None, raising=False)
    vr.prune(step_ctx_for(session_factory, driver, vm_id, allrows[8]))
    by_id = {r.id: r for r in rows(session_factory)}
    for r in c1:
        assert by_id[r.id].status == "pruned" and not driver.disk_exists(r.dr_path), r.seq


def test_snapshot_time_and_finished_at_use_one_clock(session_factory, driver, vm, monkeypatch):
    """F-clocks: achieved_rpo_s = finished_at - snapshot_time, so both must come from the worker's clock, not one
    from Python and one from the DB (skew between them would corrupt the RPO)."""
    from datetime import UTC, datetime

    t = datetime(2020, 5, 5, 5, 5, 5, tzinfo=UTC)  # far from the DB clock, so a DB-stamped value cannot match

    class FakeDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return t if tz is not None else t.replace(tzinfo=None)

    monkeypatch.setattr(vr, "datetime", FakeDateTime)
    monkeypatch.setattr(dr_backup, "datetime", FakeDateTime)
    assert replicate(session_factory, driver, vm).state == "succeeded"
    (row,) = rows(session_factory)
    assert row.snapshot_time == t
    assert row.finished_at == t


def test_backup_into_chain_full_then_incremental_and_rejects_primary(session_factory, driver, vm):
    ctx = step_ctx(session_factory, driver, vm)
    rid = dr_backup.backup_into_chain(ctx, vm, ctx.task_id, "dr")
    (row,) = rows(session_factory)
    assert (row.id, row.status, row.mode, row.seq) == (rid, "succeeded", "full", 0)
    assert row.dr_path == f"{ctx.settings.dr_root}/vm{vm}-r{rid}.qcow2"
    assert driver.disk_exists(row.dr_path) and row.finished_at and row.snapshot_time
    ctx2 = step_ctx(session_factory, driver, vm)
    rid2 = dr_backup.backup_into_chain(ctx2, vm, ctx2.task_id, "dr")
    second = rows(session_factory)[1]
    assert (second.id, second.status, second.mode, second.chain_id) == (rid2, "succeeded", "incremental", rid)
    with pytest.raises(ValueError):
        dr_backup.backup_into_chain(ctx2, vm, ctx2.task_id, "elsewhere")
