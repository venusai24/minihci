"""M8A: a VM running on a DR-site host replicates back into the primary replica root (D-041)."""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from minihci.app import create_app
from minihci.config import Settings
from minihci.driver.fake import FakeDriver
from minihci.models import DrFailover, Host, ProtectionPolicy, Replica, Vm
from minihci.tasks.engine import enqueue
from tests.helpers import add_ready_host, drain, load_task
from tests.test_vm_power import URI, make_vm

S = Settings()


@pytest.fixture
def driver():
    return FakeDriver()


@pytest.fixture
def client(session_factory):
    return TestClient(create_app(S, session_factory=session_factory))


def setup_vm(session_factory, driver, site, retention=1):
    host = add_ready_host(session_factory, driver, name="h", uri=URI)
    with session_factory() as s, s.begin():
        s.get(Host, host).site = site
    vm = make_vm(session_factory, driver, host)
    with session_factory() as s, s.begin():
        s.add(ProtectionPolicy(vm_id=vm, interval_s=60, retention=retention, enabled=True))
    return vm


def replicate(session_factory, driver, vm) -> int:
    with session_factory() as s, s.begin():
        tid = enqueue(s, "vm.replicate", vm, {}).id
    drain(session_factory, driver)
    assert load_task(session_factory, tid).state == "succeeded"
    with session_factory() as s:
        return s.scalars(select(Replica.id).where(Replica.task_id == tid)).one()


def rep(session_factory, rid) -> Replica:
    with session_factory() as s:
        return s.get(Replica, rid)


def test_protect_vm_on_dr_host_accepted(session_factory, driver, client):
    vm = setup_vm(session_factory, driver, "dr")
    r = client.put(f"/vms/{vm}/protection", json={"interval_s": 60, "retention": 2})
    assert r.status_code == 202, r.text


def test_reverse_first_replica_full_in_primary_root(session_factory, driver):
    vm = setup_vm(session_factory, driver, "dr")
    r = rep(session_factory, replicate(session_factory, driver, vm))
    assert (r.mode, r.dest_site, r.status) == ("full", "primary", "succeeded")
    assert r.dr_path.startswith(S.primary_replica_root + "/")
    assert driver.disk_exists(r.dr_path)


def test_reverse_incremental_after_full(session_factory, driver):
    vm = setup_vm(session_factory, driver, "dr", retention=3)
    first = rep(session_factory, replicate(session_factory, driver, vm))
    driver.write_blocks(URI, "web1", [3])
    second = rep(session_factory, replicate(session_factory, driver, vm))
    assert (second.mode, second.dest_site, second.chain_id, second.seq) == ("incremental", "primary", first.id, 1)
    assert second.backing_path == first.dr_path


def test_forward_and_reverse_chains_independent(session_factory, driver):
    vm = setup_vm(session_factory, driver, "primary", retention=1)
    fwd = rep(session_factory, replicate(session_factory, driver, vm))
    assert fwd.dest_site == "dr" and fwd.dr_path.startswith(S.dr_root + "/")
    with session_factory() as s, s.begin():  # the VM now runs at the DR site
        s.get(Host, s.get(Vm, vm).host_id).site = "dr"
    r1 = rep(session_factory, replicate(session_factory, driver, vm))
    assert (r1.mode, r1.dest_site) == ("full", "primary")
    r2 = rep(session_factory, replicate(session_factory, driver, vm))  # retention 1 prunes r1, never the forward row
    with session_factory() as s:
        assert s.get(Replica, r1.id).status == "pruned"
        assert s.get(Replica, r2.id).status == "succeeded"
        assert s.get(Replica, fwd.id).status == "succeeded"
    assert driver.disk_exists(fwd.dr_path)


def test_failover_base_pinned(session_factory, driver):
    vm = setup_vm(session_factory, driver, "primary", retention=1)
    base = rep(session_factory, replicate(session_factory, driver, vm))
    with session_factory() as s, s.begin():  # the VM runs on an overlay of `base` (a failover of this replica)
        v = s.get(Vm, vm)
        s.add(
            DrFailover(
                task_id=base.task_id,
                vm_id=vm,
                replica_id=base.id,
                from_host_id=v.host_id,
                dr_host_id=v.host_id,
                from_disk_path="/old",
                disk_path=v.disk_path,
            )
        )
    for _ in range(3):
        newest = rep(session_factory, replicate(session_factory, driver, vm))
    with session_factory() as s:
        assert s.get(Replica, base.id).status == "succeeded"
        assert s.get(Replica, newest.id).status == "succeeded"
    assert driver.disk_exists(base.dr_path)


def test_status_shows_dest_site(session_factory, driver, client):
    vm = setup_vm(session_factory, driver, "dr")
    replicate(session_factory, driver, vm)
    p = client.get(f"/vms/{vm}/protection").json()
    assert (p["dest_site"], p["replica_count"]) == ("primary", 1)
    assert client.get(f"/vms/{vm}/replicas").json()[0]["dest_site"] == "primary"
    assert client.get("/replication").json()[0]["dest_site"] == "primary"
    assert 'dest_site="primary"' in client.get("/metrics").text
