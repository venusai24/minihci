from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from prometheus_client.parser import text_string_to_metric_families
from sqlalchemy import select

from minihci.app import create_app
from minihci.config import Settings
from minihci.driver.base import DomainState, HostUnreachable
from minihci.driver.fake import FakeDriver
from minihci.models import HaRestart, Host, HostFence, ProtectionPolicy, Vm
from minihci.tasks.engine import enqueue
from tests.helpers import add_ready_host, drain, load_task
from tests.test_ha_restart import URI_B, enqueue_restart, vm_row
from tests.test_vm_dr_failover import add_dr_host, replicate
from tests.test_vm_power import URI, make_vm

BMC = "ipmi://bmc-a"
BEAT = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)


@pytest.fixture
def driver():
    return FakeDriver()


def kill(session_factory, driver, hid):
    driver.power_off_host(URI)
    with session_factory() as s, s.begin():
        h = s.get(Host, hid)
        h.status, h.missed_heartbeats, h.last_heartbeat = "dead", 3, BEAT.replace(tzinfo=None)


@pytest.fixture
def dead(session_factory, driver):
    """A dead host (no BMC unless `power` is called) with a VM, plus a survivor."""
    hid = add_ready_host(session_factory, driver)
    add_ready_host(session_factory, driver, name="b", uri=URI_B)
    vm = make_vm(session_factory, driver, hid)
    kill(session_factory, driver, hid)
    return hid, vm


def power(session_factory, hid):
    with session_factory() as s, s.begin():
        h = s.get(Host, hid)
        h.power_uri, h.power_id = BMC, URI


def manual_fence(session_factory, driver, hid):
    with session_factory() as s, s.begin():
        enqueue(s, "host.fence", hid, {"failed_at": BEAT.isoformat(), "manual": True})
    drain(session_factory, driver)


def test_restart_refuses_without_fence(session_factory, driver, dead):
    hid, vm = dead
    power(session_factory, hid)
    tid = enqueue_restart(session_factory, vm, hid)
    drain(session_factory, driver)
    assert load_task(session_factory, tid).state == "rolled_back"
    assert driver.domain_state(URI_B, "web1") != DomainState.RUNNING


def test_unreachable_not_fenced_for_power_host(session_factory, driver, dead, monkeypatch):
    hid, vm = dead
    power(session_factory, hid)
    real = driver.domain_state

    def state(uri, name):
        if uri == URI:
            raise HostUnreachable("down")
        return real(uri, name)

    monkeypatch.setattr(driver, "domain_state", state)
    tid = enqueue_restart(session_factory, vm, hid)
    drain(session_factory, driver)
    assert load_task(session_factory, tid).state == "rolled_back"


def test_lease_host_unreachable_still_fenced(session_factory, driver, dead):
    hid, vm = dead  # no power endpoint: D-028 unchanged
    tid = enqueue_restart(session_factory, vm, hid)
    drain(session_factory, driver)
    assert load_task(session_factory, tid).state == "succeeded"


def test_fenced_at_recorded(session_factory, driver, dead):
    hid, vm = dead
    power(session_factory, hid)
    manual_fence(session_factory, driver, hid)
    with session_factory() as s, s.begin():
        s.get(Vm, vm).state_reason = "fence_pending"
    tid = enqueue_restart(session_factory, vm, hid)
    drain(session_factory, driver)
    assert load_task(session_factory, tid).state == "succeeded"
    with session_factory() as s:
        ha = s.scalars(select(HaRestart)).one()
        fence = s.scalars(select(HostFence)).one()
        assert ha.fenced_at == fence.fenced_at is not None
    assert vm_row(session_factory, vm).state_reason is None


def test_dr_failover_requires_power_fence(session_factory, driver):
    hid = add_ready_host(session_factory, driver)
    add_dr_host(session_factory, driver)
    vm = make_vm(session_factory, driver, hid)
    with session_factory() as s, s.begin():
        s.add(ProtectionPolicy(vm_id=vm, interval_s=60, retention=5, enabled=True))
    replicate(session_factory, driver, vm, [1, 2])
    kill(session_factory, driver, hid)
    power(session_factory, hid)
    client = TestClient(create_app(Settings(), session_factory=session_factory))
    tid = client.post(f"/vms/{vm}/failover").json()["task_id"]
    drain(session_factory, driver)
    assert load_task(session_factory, tid).state == "rolled_back"
    assert driver.domain_state("qemu:///system", "web1") is None
    manual_fence(session_factory, driver, hid)
    tid = client.post(f"/vms/{vm}/failover").json()["task_id"]
    drain(session_factory, driver)
    assert load_task(session_factory, tid).state == "succeeded"


def test_fence_confirm_api(session_factory, driver, dead):
    hid, _ = dead
    client = TestClient(create_app(Settings(), session_factory=session_factory))
    assert client.post(f"/hosts/{hid}/fence/confirm").status_code == 409  # dead but no power endpoint
    other = add_ready_host(session_factory, driver, name="c", uri="qemu+ssh://c/system")
    with session_factory() as s, s.begin():
        h = s.get(Host, other)
        h.power_uri, h.power_id = "ipmi://c", "c"
    assert client.post(f"/hosts/{other}/fence/confirm").status_code == 409  # ready
    assert client.post("/hosts/999/fence/confirm").status_code == 404
    power(session_factory, hid)
    assert client.post(f"/hosts/{hid}/fence/confirm").status_code == 202
    drain(session_factory, driver)
    with session_factory() as s:
        row = s.scalars(select(HostFence)).one()
        assert (row.method, row.status) == ("manual", "succeeded")


def test_fence_metrics_exposed(session_factory, driver, dead):
    hid, _ = dead
    power(session_factory, hid)
    manual_fence(session_factory, driver, hid)
    client = TestClient(create_app(Settings(), session_factory=session_factory))
    fams = {f.name: f for f in text_string_to_metric_families(client.get("/metrics").text)}
    gauge = {tuple(sorted(s.labels.items())): s.value for s in fams["minihci_host_fences"].samples}
    assert gauge[(("method", "manual"), ("status", "succeeded"))] == 1
    count = [s.value for s in fams["minihci_host_fence_seconds"].samples if s.name.endswith("_count")]
    assert count == [1]
