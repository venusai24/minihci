import time

import pytest
from sqlalchemy import select

from minihci.config import Settings
from minihci.driver.fake import FakeDriver
from minihci.ha.failover import failover_once
from minihci.models import Host, Task
from tests.helpers import add_ready_host, drain
from tests.test_failover import S, set_host, vm
from tests.test_vm_power import URI, make_vm

BMC = "ipmi://bmc-a"
FAST = Settings(fence_timeout_s=0.3, fence_poll_s=0.05, fence_retry_s=0.5)


@pytest.fixture
def driver():
    return FakeDriver()


@pytest.fixture
def ha(session_factory, driver):
    hid = add_ready_host(session_factory, driver)
    add_ready_host(session_factory, driver, name="b", uri="qemu+ssh://b/system")
    return hid


def power(session_factory, hid, misses=3):
    set_host(session_factory, hid, "dead")
    with session_factory() as s, s.begin():
        h = s.get(Host, hid)
        h.power_uri, h.power_id, h.missed_heartbeats = BMC, URI, misses


def of(session_factory, type_):
    with session_factory() as s:
        return list(s.scalars(select(Task).where(Task.type == type_).order_by(Task.id)))


def test_dead_power_host_gets_one_fence(session_factory, driver, ha):
    power(session_factory, ha)
    failover_once(session_factory, S)
    failover_once(session_factory, S)
    ts = of(session_factory, "host.fence")
    assert len(ts) == 1 and ts[0].params["manual"] is False and ts[0].target_id == ha


def test_no_restart_before_fence(session_factory, driver, ha):
    v = make_vm(session_factory, driver, ha)
    power(session_factory, ha)
    failover_once(session_factory, S)
    assert of(session_factory, "vm.ha_restart") == []
    got = vm(session_factory, v)
    assert (got.actual_state, got.state_reason) == ("pending_restart", "fence_pending")


def test_restart_after_fence(session_factory, driver, ha):
    v = make_vm(session_factory, driver, ha)
    power(session_factory, ha)
    failover_once(session_factory, S)
    drain(session_factory, driver, settings=FAST)
    failover_once(session_factory, S)
    assert [t.target_id for t in of(session_factory, "vm.ha_restart")] == [v]


def test_failed_fence_backs_off_then_retries(session_factory, driver, ha):
    power(session_factory, ha)
    driver.fake_bmc_down(BMC)
    failover_once(session_factory, FAST)
    drain(session_factory, driver, settings=FAST)
    failover_once(session_factory, FAST)
    assert len(of(session_factory, "host.fence")) == 1
    time.sleep(FAST.fence_retry_s + 0.1)
    failover_once(session_factory, FAST)
    assert len(of(session_factory, "host.fence")) == 2


def test_failed_fence_reason_visible(session_factory, driver, ha):
    v = make_vm(session_factory, driver, ha)
    power(session_factory, ha)
    driver.fake_bmc_down(BMC)
    failover_once(session_factory, FAST)
    drain(session_factory, driver, settings=FAST)
    failover_once(session_factory, FAST)
    assert vm(session_factory, v).state_reason == "fence_failed"
    assert of(session_factory, "vm.ha_restart") == []


def test_no_fence_for_dead_host_that_answers(session_factory, driver, ha):
    power(session_factory, ha, misses=0)
    failover_once(session_factory, FAST)
    time.sleep(FAST.fence_retry_s + 0.1)
    failover_once(session_factory, FAST)
    assert of(session_factory, "host.fence") == []


def test_lease_host_unchanged(session_factory, driver, ha):
    v = make_vm(session_factory, driver, ha)
    set_host(session_factory, ha, "dead")
    failover_once(session_factory, S)
    assert [t.target_id for t in of(session_factory, "vm.ha_restart")] == [v]
    assert of(session_factory, "host.fence") == []


def test_null_heartbeat_one_fence_and_vm_waits(session_factory, driver, ha):
    v = make_vm(session_factory, driver, ha)
    power(session_factory, ha)
    with session_factory() as s, s.begin():
        s.get(Host, ha).last_heartbeat = None
    failover_once(session_factory, S)
    failover_once(session_factory, S)
    assert len(of(session_factory, "host.fence")) == 1
    assert of(session_factory, "vm.ha_restart") == []
    assert vm(session_factory, v).state_reason == "fence_pending"
