"""M8B: the steps of vm.dr_failback up to the point of no return (record, pause_dr, final_sync, stop_dr)."""

import logging

import pytest
from sqlalchemy import select

from minihci.config import Settings
from minihci.driver.base import DomainSpec, DomainState
from minihci.driver.fake import FakeDriver
from minihci.models import DrFailback, Host, ProtectionPolicy, Replica, Task, Vm
from minihci.tasks.engine import enqueue
from minihci.tasks.executor import StepContext
from tests.helpers import add_ready_host, drain, load_task
from tests.test_vm_power import URI, make_vm

URI_P = "qemu+ssh://primary/system"


class RecordingDriver(FakeDriver):
    def __init__(self) -> None:
        super().__init__()
        self.calls: list[str] = []

    def suspend_domain(self, uri, name):
        self.calls.append("suspend")
        super().suspend_domain(uri, name)

    def backup_domain(self, *a, **k):
        self.calls.append("backup")
        return super().backup_domain(*a, **k)

    def destroy_domain(self, uri, name):
        self.calls.append("destroy")
        super().destroy_domain(uri, name)


@pytest.fixture
def driver():
    return RecordingDriver()


@pytest.fixture
def vm(session_factory, driver):
    """A running VM on a DR host with one succeeded reverse replica; a ready primary host exists."""
    dr = add_ready_host(session_factory, driver, name="dr", uri=URI)
    add_ready_host(session_factory, driver, name="p", uri=URI_P)
    with session_factory() as s, s.begin():
        s.get(Host, dr).site = "dr"
    vid = make_vm(session_factory, driver, dr)
    with session_factory() as s, s.begin():
        s.add(ProtectionPolicy(vm_id=vid, interval_s=60, retention=3, enabled=True))
    replicate(session_factory, driver, vid)
    driver.calls.clear()
    return vid


def replicate(session_factory, driver, vid):
    with session_factory() as s, s.begin():
        tid = enqueue(s, "vm.replicate", vid, {}).id
    drain(session_factory, driver)
    assert load_task(session_factory, tid).state == "succeeded"


def failback(session_factory, driver, vid, params=None) -> Task:
    with session_factory() as s, s.begin():
        tid = enqueue(s, "vm.dr_failback", vid, params or {}).id
    drain(session_factory, driver)
    return load_task(session_factory, tid)


def steps(t: Task) -> dict[str, str]:
    return {s["name"]: s["status"] for s in t.steps}


def test_record_refuses_vm_on_primary(session_factory, driver, vm):
    with session_factory() as s, s.begin():
        s.get(Host, s.get(Vm, vm).host_id).site = "primary"
    t = failback(session_factory, driver, vm)
    assert t.state == "rolled_back" and "not on a DR host" in t.error
    assert driver.calls == []


def test_record_refuses_without_reverse_replica(session_factory, driver, vm):
    with session_factory() as s, s.begin():
        for r in s.scalars(select(Replica)):
            r.status = "pruned"
    t = failback(session_factory, driver, vm)
    assert t.state == "rolled_back" and "no succeeded reverse replica" in t.error


def test_pause_sync_stop_order(session_factory, driver, vm):
    t = failback(session_factory, driver, vm)
    assert driver.calls == ["suspend", "backup", "destroy"]
    assert list(steps(t)) == [
        "record", "pause_dr", "final_sync", "stop_dr", "prepare_disk", "define_domain", "start_domain", "switch",
        "release_dr",
    ]  # fmt: skip
    assert set(steps(t).values()) == {"done"}
    with session_factory() as s:
        row = s.scalars(select(DrFailback)).one()
        assert row.paused_at is not None and row.replica_id is not None and row.final_sync_bytes is not None
        assert s.get(Host, row.to_host_id).site == "primary"
        assert row.disk_path == f"{Settings().primary_replica_root}/vm{vm}-failback-t{t.id}.qcow2"


def test_final_sync_contains_last_writes(session_factory, driver, vm):
    driver.write_blocks(URI, "web1", [5, 9])
    failback(session_factory, driver, vm)
    with session_factory() as s:
        row = s.scalars(select(DrFailback)).one()
        replica = s.get(Replica, row.replica_id)
        assert replica.dest_site == "primary" and replica.task_id == row.task_id
        dr_disk = s.get(Vm, vm).disk_path
    assert driver.read_disk(replica.dr_path) == driver.read_disk(dr_disk)


def test_undo_resumes_dr_guest(session_factory, driver, vm):
    driver.fail["destroy_domain"] = 99
    t = failback(session_factory, driver, vm)
    assert t.state == "rolled_back"
    assert driver.domain_state(URI, "web1") == DomainState.RUNNING


def test_record_refuses_without_reverse_protection(session_factory, driver, vm):
    with session_factory() as s, s.begin():
        s.get(ProtectionPolicy, vm).enabled = False
    t = failback(session_factory, driver, vm)
    assert t.state == "rolled_back" and "reverse protection is not enabled" in t.error
    assert driver.calls == []  # no suspend


def test_final_sync_failure_cleans_up(session_factory, driver, vm):
    driver.fail["backup_domain"] = 99  # the target disk already exists when the backup fails
    t = failback(session_factory, driver, vm)
    assert t.state == "rolled_back"
    with session_factory() as s:
        failed = s.scalars(select(Replica).where(Replica.task_id == t.id)).one()
        assert failed.status == "failed"
    assert not driver.disk_exists(failed.dr_path)
    assert failed.checkpoint not in driver.list_checkpoints(URI, "web1")
    assert driver.domain_state(URI, "web1") == DomainState.RUNNING


def test_undo_does_not_start_guest_when_vm_left_dr_host(session_factory, driver, vm):
    from minihci.tasks.types.vm_dr_failback import undo_dr_guest

    t = failback(session_factory, driver, vm)  # the DR domain is undefined; make it a shut-off leftover
    with session_factory() as s:
        v = s.get(Vm, vm)
        spec = DomainSpec(name=v.name, vcpus=v.vcpus, mem_mb=v.mem_mb, disk_path=v.disk_path)
    driver.define_domain(URI, spec)
    with session_factory() as s, s.begin():
        s.get(Vm, vm).host_id = s.scalars(select(Host.id).where(Host.site == "primary")).one()
    ctx = StepContext(
        session_factory=session_factory,
        driver=driver,
        settings=Settings(),
        task_id=t.id,
        target_id=vm,
        params={},
        log=logging.getLogger("t"),
    )
    undo_dr_guest(ctx)
    assert driver.domain_state(URI, "web1") == DomainState.SHUT_OFF


def test_failback_happy_path(session_factory, driver, vm):
    from minihci.dr.pins import pinned_replica_ids

    driver.write_blocks(URI, "web1", [3, 7])
    with session_factory() as s:
        dr_disk = s.get(Vm, vm).disk_path
    t = failback(session_factory, driver, vm)
    assert t.state == "succeeded", t.error
    with session_factory() as s:
        row = s.scalars(select(DrFailback)).one()
        v = s.get(Vm, vm)
        assert v.host_id == row.to_host_id and v.disk_path == row.disk_path
        assert (v.desired_state, v.actual_state) == ("running", "running")
        assert row.failback_ms >= 0 and row.data_loss_s == 0
        assert s.get(ProtectionPolicy, vm).enabled is False
        assert row.replica_id in pinned_replica_ids(s, vm)
    assert driver.read_disk(row.disk_path) == driver.read_disk(dr_disk)
    assert driver.domain_state(URI, "web1") is None  # DR domain undefined, its disk kept
    assert driver.disk_exists(dr_disk)
    assert driver.domain_state(URI_P, "web1") == DomainState.RUNNING


def test_start_failure_rolls_back_to_dr(session_factory, driver, vm):
    driver.fail["start_domain"] = 1
    t = failback(session_factory, driver, vm)
    assert t.state == "rolled_back"
    with session_factory() as s:
        row = s.scalars(select(DrFailback)).one()
        assert s.get(Vm, vm).host_id != row.to_host_id and row.running_at is None
    assert driver.domain_state(URI, "web1") == DomainState.RUNNING
    assert driver.domain_state(URI_P, "web1") is None
    assert not driver.disk_exists(row.disk_path)


def test_release_dr_failure_does_not_fail_task(session_factory, driver, vm):
    driver.fail["undefine_domain"] = 99
    t = failback(session_factory, driver, vm)
    assert t.state == "succeeded" and steps(t)["release_dr"] == "done"
    assert driver.domain_state(URI, "web1") == DomainState.SHUT_OFF


def test_switch_warns_forward_protection_is_off(session_factory, driver, vm, caplog):
    tasks_log = logging.getLogger("minihci.tasks")
    tasks_log.addHandler(caplog.handler)  # propagation may be off after create_app(); attach directly
    try:
        t = failback(session_factory, driver, vm)
    finally:
        tasks_log.removeHandler(caplog.handler)
    assert t.state == "succeeded", t.error
    rec = [r for r in caplog.records if getattr(r, "fields", {}).get("event") == "dr_failback_unprotected"][
        -1
    ]  # may be seen twice via propagation + handler
    assert rec.levelno == logging.WARNING and rec.fields["vm_id"] == vm and rec.fields["task_id"] == t.id
