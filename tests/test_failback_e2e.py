"""M8B acceptance: protect, fail over, reverse-protect, fail back, re-protect, through the public API (D-041)."""

import logging
from datetime import timedelta

from fastapi.testclient import TestClient
from sqlalchemy import select

from minihci.app import create_app
from minihci.dr.pins import pinned_replica_ids
from minihci.dr.scheduler import replicate_once
from minihci.driver.fake import FakeDriver
from minihci.ha.heartbeat import heartbeat_once
from minihci.models import DrFailback, Host, ProtectionPolicy, Replica, Task, Vm
from tests.helpers import add_ready_host, drain, load_task
from tests.test_dr_e2e import BASE, INTERVAL, URI_DR, S, clock  # noqa: F401  (clock is a fixture)
from tests.test_vm_migrate import URI_B
from tests.test_vm_power import URI, make_vm


def test_protect_failover_reverse_failback_reprotect(session_factory, clock, caplog):  # noqa: F811
    driver = FakeDriver()
    client = TestClient(create_app(S, session_factory=session_factory))
    a = add_ready_host(session_factory, driver, name="a", uri=URI)
    b = add_ready_host(session_factory, driver, name="b", uri=URI_B)
    dr = add_ready_host(session_factory, driver, name="dr", uri=URI_DR)
    with session_factory() as s, s.begin():
        s.get(Host, dr).site = "dr"
    vm = make_vm(session_factory, driver, a)
    r = client.put(f"/vms/{vm}/protection", json={"interval_s": INTERVAL, "retention": 4})
    assert r.status_code == 202, r.text
    drain(session_factory, driver)

    tick = [0]

    def replicate(uri):
        clock[0] = BASE + timedelta(seconds=INTERVAL * tick[0])
        tick[0] += 1
        driver.write_blocks(uri, "web1", [tick[0], 10 + tick[0]])
        assert len(replicate_once(session_factory, S, now=clock[0])) == 1
        drain(session_factory, driver)

    def replicas():
        with session_factory() as s:
            return list(s.scalars(select(Replica).where(Replica.vm_id == vm).order_by(Replica.id)))

    def vm_row():
        with session_factory() as s:
            return s.get(Vm, vm)

    # 1. protect, replicate twice
    replicate(URI)
    replicate(URI)
    assert [(r.dest_site, r.mode) for r in replicas()] == [("dr", "full"), ("dr", "incremental")]

    # 2. primary host dies, fail over
    t = clock[0]
    heartbeat_once(session_factory, driver, S, now=t)
    driver.power_off_host(URI)
    for dt in (15, 20, 25, 45):
        heartbeat_once(session_factory, driver, S, now=t + timedelta(seconds=dt))
    with session_factory() as s:
        assert s.get(Host, a).status == "dead"
    r = client.post(f"/vms/{vm}/failover", headers={"Idempotency-Key": "fo"})
    assert r.status_code == 202, r.text
    drain(session_factory, driver)
    assert load_task(session_factory, r.json()["task_id"]).state == "succeeded"
    assert vm_row().host_id == dr

    # 3. reverse protection: DR-site writes replicate to the primary site
    r = client.put(f"/vms/{vm}/protection", json={"interval_s": INTERVAL, "retention": 4})
    assert r.status_code == 202, r.text
    drain(session_factory, driver)
    replicate(URI_DR)
    replicate(URI_DR)
    reverse = [x for x in replicas() if x.dest_site == "primary"]
    assert [x.mode for x in reverse] == ["full", "incremental"]
    assert driver.read_disk(vm_row().disk_path) == driver.read_disk(reverse[-1].dr_path)
    driver.write_blocks(URI_DR, "web1", [90, 91])  # after the last replica: only the paused final sync can carry it
    dr_data = driver.read_disk(vm_row().disk_path)
    assert dr_data != driver.read_disk(reverse[-1].dr_path)

    # 4. fail back to host B
    r = client.post(f"/vms/{vm}/failback", json={"host_id": b}, headers={"Idempotency-Key": "fb"})
    assert r.status_code == 202, r.text
    drain(session_factory, driver)
    assert load_task(session_factory, r.json()["task_id"]).state == "succeeded"
    (fb,) = client.get(f"/vms/{vm}/failbacks").json()
    assert fb["to_host_id"] == b and fb["replica_id"] > reverse[-1].id  # the final sync replica is the base
    assert fb["final_sync_bytes"] > 0
    final = next(x for x in client.get(f"/vms/{vm}/replicas").json() if x["id"] == fb["replica_id"])
    assert (final["dest_site"], final["mode"]) == ("primary", "incremental")

    # 5. guest data survived, exactly one running copy, on B
    v = vm_row()
    assert (v.host_id, v.actual_state) == (b, "running")
    assert driver.read_disk(v.disk_path) == dr_data
    assert driver.running_copies("web1") == [URI_B]
    with session_factory() as s:
        assert fb["replica_id"] in pinned_replica_ids(s, vm)
        assert s.get(ProtectionPolicy, vm).enabled is False

    # 6. re-protect forward: first replica is a full copy (no checkpoint on B); the failback base survives pruning
    r = client.put(f"/vms/{vm}/protection", json={"interval_s": INTERVAL, "retention": 2})
    assert r.status_code == 202, r.text
    drain(session_factory, driver)
    tasks_log = logging.getLogger("minihci.tasks")
    tasks_log.addHandler(caplog.handler)  # create_app() turns propagation off, so caplog needs a direct handler
    try:
        replicate(URI_B)
    finally:
        tasks_log.removeHandler(caplog.handler)
    fallback = [x for x in caplog.records if getattr(x, "fields", {}).get("event") == "replica_full_fallback"]
    assert fallback and fallback[-1].fields["reason"] == "checkpoint_missing"
    for _ in range(3):  # exceed retention so pruning runs
        replicate(URI_B)
    base_id = fb["replica_id"]
    fwd = [x for x in replicas() if x.dest_site == "dr" and x.id > base_id]
    assert fwd[0].mode == "full" and fwd[1].mode == "incremental"
    assert any(x.status == "pruned" for x in fwd)
    base = next(x for x in replicas() if x.id == base_id)
    assert base.status == "succeeded" and driver.disk_exists(base.dr_path)
    with session_factory() as s:
        assert s.scalars(select(DrFailback.replica_id).where(DrFailback.vm_id == vm)).one() == base_id

    # 7. the primary host dies again: forward failover must pick a 'dr' replica, never the reverse base
    t = clock[0]
    heartbeat_once(session_factory, driver, S, now=t)
    driver.power_off_host(URI_B)
    for dt in (15, 20, 25, 45):
        heartbeat_once(session_factory, driver, S, now=t + timedelta(seconds=dt))
    r = client.post(f"/vms/{vm}/failover", json={"replica_id": base_id}, headers={"Idempotency-Key": "fo-rev"})
    assert r.status_code == 409 and "'dr'" in r.json()["detail"]
    r = client.post(f"/vms/{vm}/failover", headers={"Idempotency-Key": "fo2"})
    assert r.status_code == 202, r.text
    with session_factory() as s:
        picked = s.get(Replica, s.get(Task, r.json()["task_id"]).params["replica_id"])
        assert picked.dest_site == "dr" and picked.status == "succeeded"
        assert picked.id == max(x.id for x in replicas() if x.dest_site == "dr" and x.status == "succeeded")
