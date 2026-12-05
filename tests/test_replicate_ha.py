"""A vm.replicate stuck on a dead host must neither block nor delay the fenced restart (D-045)."""

import threading
import time
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from minihci.config import Settings
from minihci.dr import backup as dr_backup
from minihci.driver.fake import FakeDriver
from minihci.ha.failover import failover_once
from minihci.models import ProtectionPolicy, Replica, Task, Vm
from minihci.tasks.engine import enqueue
from minihci.tasks.registry import REGISTRY
from minihci.tasks.worker import Worker
from tests.helpers import add_ready_host, load_task, wait_for
from tests.test_failover import set_host
from tests.test_fencing_failover import power
from tests.test_vm_power import URI, make_vm

S = Settings(fence_timeout_s=0.3, fence_poll_s=0.05, fence_retry_s=0.2)


def setup(session_factory, driver, monkeypatch):
    monkeypatch.setattr(dr_backup, "WATCH_POLL_S", 0.05)
    a = add_ready_host(session_factory, driver)
    add_ready_host(session_factory, driver, name="b", uri="qemu+ssh://b/system")
    v = make_vm(session_factory, driver, a, name="v")
    with session_factory() as s, s.begin():
        s.add(ProtectionPolicy(vm_id=v, interval_s=60, retention=2, enabled=True))
        tid = enqueue(s, "vm.replicate", v, {}).id
    return a, v, tid


def run_hung_step(session_factory, monkeypatch, hang, step, replicas=("failed",)):
    driver = FakeDriver()
    a, v, rep = setup(session_factory, driver, monkeypatch)
    hang(driver, monkeypatch)
    w = Worker(session_factory, driver, S, registry=REGISTRY)
    th = threading.Thread(target=w.run_once, daemon=True)
    th.start()
    wait_for(lambda: [x["status"] for x in load_task(session_factory, rep).steps[step : step + 1]] == ["running"], 5)
    power(session_factory, a)  # host marked dead, power endpoint set
    driver.partition_host(URI)
    t0 = time.monotonic()
    failover_once(session_factory, S)  # must not be blocked by the open replicate
    th.join(3)
    assert not th.is_alive() and time.monotonic() - t0 < 3
    t = load_task(session_factory, rep)
    assert t.state == "rolled_back" and "dead" in t.error
    with session_factory() as s:
        assert s.scalars(select(Replica.status).where(Replica.vm_id == v)).all() == list(replicas)
    for _ in range(40):
        failover_once(session_factory, S)
        while w.run_once() is not None:
            pass
        with session_factory() as s:
            if s.get(Vm, v).host_id != a and s.get(Vm, v).actual_state == "running":
                break
        time.sleep(0.1)
    with session_factory() as s:
        assert s.scalars(select(Task.state).where(Task.type == "vm.ha_restart")).all() == ["succeeded"]
        assert s.get(Vm, v).host_id != a
    assert len(driver.running_copies("v")) == 1


def hang_nth(method, n):
    """Hang (4 s) on the n-th call of a driver method: plan, backup and trim all call list_checkpoints once."""

    def hang(driver, _mp):
        orig, calls = getattr(driver, method), []

        def f(*a, **kw):
            calls.append(1)
            if len(calls) == n:
                time.sleep(4)
            return orig(*a, **kw)

        setattr(driver, method, f)

    return hang


def test_hung_replicate_is_aborted_then_fenced_restart_runs(session_factory, monkeypatch):
    run_hung_step(session_factory, monkeypatch, lambda d, _m: d.delays.__setitem__("backup_domain", 4), 1)


def test_hung_plan_is_aborted(session_factory, monkeypatch):
    run_hung_step(session_factory, monkeypatch, hang_nth("list_checkpoints", 1), 0, ())


def test_hung_trim_is_aborted(session_factory, monkeypatch):
    run_hung_step(session_factory, monkeypatch, hang_nth("list_checkpoints", 3), 3, ("succeeded",))


def test_record_survives_source_death_after_backup(session_factory, monkeypatch):
    driver = FakeDriver()
    a, v, _rep = setup(session_factory, driver, monkeypatch)
    orig = driver.backup_domain

    def backup_then_die(*args, **kw):
        r = orig(*args, **kw)
        set_host(session_factory, a, "dead")  # the source dies right after a complete backup
        return r

    driver.backup_domain = backup_then_die
    Worker(session_factory, driver, S, registry=REGISTRY).run_once()
    with session_factory() as s:
        row = s.scalars(select(Replica).where(Replica.vm_id == v)).one()
        assert row.status == "succeeded" and row.size_bytes is not None
        path = row.dr_path
    assert driver.disk_exists(path)
    # the host comes back: the next replicate chains onto the kept replica
    set_host(session_factory, a, "ready")
    driver.backup_domain = orig
    with session_factory() as s, s.begin():
        tid = enqueue(s, "vm.replicate", v, {}).id
    Worker(session_factory, driver, S, registry=REGISTRY).run_once()
    assert load_task(session_factory, tid).state == "succeeded"
    with session_factory() as s:
        rows = s.scalars(select(Replica).where(Replica.vm_id == v).order_by(Replica.id)).all()
        assert [r.status for r in rows] == ["succeeded", "succeeded"] and rows[1].mode == "incremental"


def test_abandoned_backup_thread_does_nothing_after_rollback(session_factory, monkeypatch):
    driver = FakeDriver()
    a, _v, rep = setup(session_factory, driver, monkeypatch)
    driver.delays_after["disk_exists"] = 1.5  # the in-flight call in _backup_on_host, returns after the abort
    seen = []
    for m in ("create_blank_disk", "backup_domain", "abort_backup", "delete_disk"):
        orig = getattr(driver, m)
        setattr(driver, m, lambda *a_, _o=orig, _m=m, **k: (seen.append(_m), _o(*a_, **k))[1])
    w = Worker(session_factory, driver, S, registry=REGISTRY)
    th = threading.Thread(target=w.run_once, daemon=True)
    th.start()
    wait_for(lambda: [x["status"] for x in load_task(session_factory, rep).steps[1:2]] == ["running"], 5)
    set_host(session_factory, a, "dead")
    th.join(3)
    assert not th.is_alive() and load_task(session_factory, rep).state == "rolled_back"
    with session_factory() as s:
        before = s.scalars(select(Replica)).one()
        status, snap, path = before.status, before.snapshot_time, before.dr_path
    seen.clear()
    time.sleep(2)  # the abandoned call has returned by now
    assert seen == [] and not driver.disk_exists(path)
    with session_factory() as s:
        after = s.scalars(select(Replica)).one()
        assert (after.status, after.snapshot_time) == (status, snap) and snap is None


def test_suspect_host_does_not_abort(session_factory, monkeypatch):
    driver = FakeDriver()
    a, _v, _t = setup(session_factory, driver, monkeypatch)
    set_host(session_factory, a, "suspect")
    ctx = SimpleNamespace(session_factory=session_factory, task_id=1)

    def slow(_c):
        time.sleep(0.3)
        return 7

    assert dr_backup._watched(ctx, a, slow) == 7


def test_worker_thread_exception_propagates(session_factory, monkeypatch):
    driver = FakeDriver()
    a, _v, _t = setup(session_factory, driver, monkeypatch)
    ctx = SimpleNamespace(session_factory=session_factory, task_id=1)

    def boom(_c):
        raise KeyError("x")

    with pytest.raises(KeyError):
        dr_backup._watched(ctx, a, boom)


def test_undo_backup_on_unreachable_host_does_not_wait_on_it(session_factory, monkeypatch):
    driver = FakeDriver()
    a, _v, rep = setup(session_factory, driver, monkeypatch)
    driver.fail["backup_domain"] = 1  # the backup step fails after plan; its undo runs on the dead host
    set_host(session_factory, a, "ready")
    w = Worker(session_factory, driver, S, registry=REGISTRY)
    orig = driver.backup_domain

    def die(*args, **kw):
        set_host(session_factory, a, "dead")
        driver.partition_host(URI)
        driver.delays["backup_active"] = 5  # a call to the dead host would hang
        return orig(*args, **kw)

    driver.backup_domain = die
    t0 = time.monotonic()
    w.run_once()
    assert time.monotonic() - t0 < 3
    t = load_task(session_factory, rep)
    assert t.state == "rolled_back"
    assert [x["status"] for x in t.steps[:2]] == ["undone", "undone"]
