"""NFR-9: with a power endpoint a partitioned host never runs a VM next to its restarted copy."""

import random
import time
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from minihci.app import create_app
from minihci.config import Settings
from minihci.driver.base import PowerState
from minihci.driver.fake import FakeDriver
from minihci.ha.failover import failover_once
from minihci.ha.heartbeat import heartbeat_once
from minihci.models import Host, HostFence, Task, Vm
from minihci.tasks.registry import REGISTRY
from minihci.tasks.worker import Worker
from tests.helpers import add_ready_host
from tests.test_vm_power import URI, make_vm

URI_B = "qemu+ssh://b/system"
BMC = "ipmi://bmc-a"
T0 = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
S = Settings(fence_timeout_s=1.0, fence_poll_s=0.01, fence_retry_s=0.05)


def one_copy(driver):
    assert len(driver.running_copies("v")) <= 1, driver.running_copies("v")


GUARDED = ("start_domain", "define_domain", "resume_domain", "power_off", "destroy_domain")


def guard_every_call(driver):
    """Assert the one-copy invariant right after every mutating driver call, i.e. inside tasks too."""
    for name in GUARDED:
        orig = getattr(driver, name)

        def wrapped(*a, _orig=orig, _name=name, **kw):
            try:
                return _orig(*a, **kw)
            finally:
                assert len(driver.running_copies("v")) <= 1, f"two copies after {_name}"

        setattr(driver, name, wrapped)


def setup(session_factory, driver, power=True, bmc_down=False, guard=True):
    """Partition A, then age it to dead through heartbeat_once, checking after each pass."""
    if guard:
        guard_every_call(driver)
    a = add_ready_host(session_factory, driver)
    add_ready_host(session_factory, driver, name="b", uri=URI_B)
    v = make_vm(session_factory, driver, a, name="v")
    if power:
        with session_factory() as s, s.begin():
            h = s.get(Host, a)
            h.power_uri, h.power_id = BMC, URI
    if bmc_down:
        driver.fake_bmc_down(BMC)
    driver.partition_host(URI)
    for i in (1, 2, 3, 7):  # 3 misses -> suspect, then past heartbeat_dead_after_s -> dead
        heartbeat_once(session_factory, driver, S, now=T0 + timedelta(seconds=5 * i))
        one_copy(driver)
    return a, v, Worker(session_factory, driver, S, registry=REGISTRY)


def settle(session_factory, driver, worker, rounds=6):
    """failover pass, then one task at a time, asserting after every step."""
    for _ in range(rounds):
        failover_once(session_factory, S)
        one_copy(driver)
        while worker.run_once() is not None:
            one_copy(driver)
        time.sleep(S.fence_retry_s + 0.01)


@pytest.mark.parametrize("seed", range(20))
def test_partitioned_power_host_never_two_copies(session_factory, seed):
    """Each seed varies the path: random delays on power_off/start/define, power_off failing 0-2 times,
    power_status answering UNKNOWN for the first 0-4 polls, the BMC down for the first pass, and the host
    healing (answering a heartbeat) after its fence was enqueued, so that fence aborts and a later one runs.
    The invariant is checked after every mutating driver call; at the end the VM runs once, on B, A is off."""
    rnd = random.Random(seed)
    driver = FakeDriver(delays={m: rnd.uniform(0, 0.03) for m in ("power_off", "start_domain", "define_domain")})
    driver.fail["power_off"] = rnd.choice([0, 1, 2])
    unknown = [rnd.randint(0, 4)]
    real_status = driver.power_status

    def status(uri, pid):
        if unknown[0] > 0:
            unknown[0] -= 1
            return PowerState.UNKNOWN
        return real_status(uri, pid)

    driver.power_status = status
    bmc_flaky, heal = rnd.random() < 0.4, rnd.random() < 0.4
    _, v, worker = setup(session_factory, driver, bmc_down=bmc_flaky)
    if heal:
        failover_once(session_factory, S)  # enqueues the fence; the host answers before it runs
        driver.heal_host(URI)
        heartbeat_once(session_factory, driver, S, now=T0 + timedelta(seconds=40))
        while worker.run_once() is not None:  # fence aborts, host.reclaim runs
            one_copy(driver)
        with session_factory() as s:  # the heal always precedes power_off, so this path is always exercised
            aborted = s.scalars(select(HostFence)).all()
            assert [(f.status, f.error) for f in aborted] == [("failed", "aborted: host answered")]
        driver.partition_host(URI)
        for i in (9, 10, 11, 19):
            heartbeat_once(session_factory, driver, S, now=T0 + timedelta(seconds=5 * i))
            one_copy(driver)
    if bmc_flaky:
        failover_once(session_factory, S)
        while worker.run_once() is not None:
            one_copy(driver)
        driver.fake_bmc_up(BMC)
    settle(session_factory, driver, worker, rounds=10)
    assert driver.running_copies("v") == [URI_B]
    assert real_status(BMC, URI) == PowerState.OFF
    with session_factory() as s:
        done = [f.status for f in s.scalars(select(HostFence).order_by(HostFence.id))]
        assert done[-1] == "succeeded" and (not heal or "failed" in done)
    with session_factory() as s:
        assert s.get(Host, s.get(Vm, v).host_id).libvirt_uri == URI_B


def test_partitioned_lease_host_documents_gap(session_factory):
    """No power endpoint: nothing can stop the partitioned host, so two copies run. This is the lease-only
    gap, accepted in D-028 and D-040; the NFS lease and image lock are the only fence there."""
    driver = FakeDriver()
    _, _, worker = setup(session_factory, driver, power=False, guard=False)
    for _ in range(3):
        failover_once(session_factory, S)
        while worker.run_once() is not None:
            pass
    assert len(driver.running_copies("v")) == 2


def test_fence_failure_then_manual_confirm(session_factory):
    driver = FakeDriver()
    a, _, worker = setup(session_factory, driver, bmc_down=True)
    settle(session_factory, driver, worker, rounds=3)
    assert driver.running_copies("v") == [URI]  # fail closed: no restart while the fence fails
    with session_factory() as s:
        assert s.scalars(select(Task).where(Task.type == "vm.ha_restart")).first() is None
    driver.power_off_host(URI)  # the operator pulled the plug
    client = TestClient(create_app(Settings(), session_factory=session_factory))
    assert client.post(f"/hosts/{a}/fence/confirm").status_code == 202
    settle(session_factory, driver, worker)
    assert driver.running_copies("v") == [URI_B]
