"""M8B: POST /vms/{id}/failback and GET /vms/{id}/failbacks, the CLI, and the scheduler's open-task skip."""

import json
from datetime import UTC, datetime

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from typer.testing import CliRunner

from minihci import cli
from minihci.app import create_app
from minihci.config import Settings
from minihci.dr.scheduler import replicate_once
from minihci.models import Host, ProtectionPolicy, Replica, Task, Vm
from minihci.tasks.engine import enqueue
from tests.helpers import add_ready_host, drain, load_task
from tests.test_vm_dr_failback import RecordingDriver, replicate
from tests.test_vm_power import URI, make_vm

URI_P = "qemu+ssh://primary/system"
runner = CliRunner()
KEYS = {
    "id", "task_id", "from_host_id", "to_host_id", "replica_id", "started_at", "paused_at",
    "running_at", "failback_ms", "final_sync_bytes", "data_loss_s",
}  # fmt: skip


@pytest.fixture
def driver():
    return RecordingDriver()


@pytest.fixture
def client(session_factory):
    return TestClient(create_app(Settings(), session_factory=session_factory))


@pytest.fixture
def vm(session_factory, driver):
    dr = add_ready_host(session_factory, driver, name="dr", uri=URI)
    add_ready_host(session_factory, driver, name="p", uri=URI_P)
    with session_factory() as s, s.begin():
        s.get(Host, dr).site = "dr"
    vid = make_vm(session_factory, driver, dr)
    with session_factory() as s, s.begin():
        s.add(ProtectionPolicy(vm_id=vid, interval_s=60, retention=3, enabled=True))
    replicate(session_factory, driver, vid)
    return vid


def primary_id(session_factory):
    with session_factory() as s:
        return s.scalars(select(Host.id).where(Host.name == "p")).one()


def test_failback_202_and_runs(client, session_factory, driver, vm):
    r = client.post(f"/vms/{vm}/failback")
    assert r.status_code == 202
    tid = r.json()["task_id"]
    with session_factory() as s:
        assert s.get(Task, tid).params == {"to_host_id": primary_id(session_factory)}
    drain(session_factory, driver)
    assert load_task(session_factory, tid).state == "succeeded"
    rows = client.get(f"/vms/{vm}/failbacks").json()
    assert len(rows) == 1 and rows[0]["task_id"] == tid and set(rows[0]) == KEYS
    assert rows[0]["to_host_id"] == primary_id(session_factory) and rows[0]["failback_ms"] is not None


def test_failbacks_404_and_empty(client, vm):
    assert client.get("/vms/9999/failbacks").status_code == 404
    assert client.get(f"/vms/{vm}/failbacks").json() == []
    assert client.post("/vms/9999/failback").status_code == 404


def test_409_not_on_dr(client, session_factory, vm):
    with session_factory() as s, s.begin():
        s.get(Host, s.get(Vm, vm).host_id).site = "primary"
    r = client.post(f"/vms/{vm}/failback")
    assert r.status_code == 409 and "not at the DR site" in r.json()["detail"]


@pytest.mark.parametrize("field", ["desired_state", "actual_state"])
def test_409_not_running(client, session_factory, vm, field):
    with session_factory() as s, s.begin():
        setattr(s.get(Vm, vm), field, "stopped")
    r = client.post(f"/vms/{vm}/failback")
    assert r.status_code == 409 and "not running" in r.json()["detail"]


def test_409_no_reverse_replica(client, session_factory, vm):
    with session_factory() as s, s.begin():
        for r in s.scalars(select(Replica).where(Replica.vm_id == vm)):
            r.status = "failed"
    r = client.post(f"/vms/{vm}/failback")
    assert r.status_code == 409 and "no succeeded reverse replica" in r.json()["detail"]


@pytest.mark.parametrize("delete", [False, True])
def test_409_protection_not_enabled(client, session_factory, vm, delete):
    with session_factory() as s, s.begin():
        p = s.get(ProtectionPolicy, vm)
        if delete:
            s.delete(p)
        else:
            p.enabled = False
    r = client.post(f"/vms/{vm}/failback")
    assert r.status_code == 409 and "reverse protection is not enabled" in r.json()["detail"]
    with session_factory() as s:
        assert s.query(Task).filter(Task.type == "vm.dr_failback").count() == 0


def test_409_bad_replica_id(client, vm):
    r = client.post(f"/vms/{vm}/failback", json={"replica_id": 99999})
    assert r.status_code == 409 and "99999" in r.json()["detail"]


def test_409_open_task(client, session_factory, vm):
    with session_factory() as s, s.begin():
        enqueue(s, "vm.stop", vm, {})
    r = client.post(f"/vms/{vm}/failback")
    assert r.status_code == 409 and "open task" in r.json()["detail"]


def test_409_host_not_placeable(client, session_factory, vm):
    pid = primary_id(session_factory)
    with session_factory() as s, s.begin():
        s.get(Host, pid).status = "suspect"
    assert client.post(f"/vms/{vm}/failback", json={"host_id": pid}).status_code == 409
    assert client.post(f"/vms/{vm}/failback").status_code == 409  # none left to place on
    assert client.post(f"/vms/{vm}/failback", json={"host_id": 99999}).status_code == 409


def test_409_named_host_is_dr(client, session_factory, vm):
    with session_factory() as s:
        dr = s.get(Vm, vm).host_id
    assert client.post(f"/vms/{vm}/failback", json={"host_id": dr}).status_code == 409


def test_failback_idempotency_key_replay(client, session_factory, vm):
    h = {"Idempotency-Key": "k1"}
    a = client.post(f"/vms/{vm}/failback", headers=h)
    b = client.post(f"/vms/{vm}/failback", headers=h)
    assert a.status_code == b.status_code == 202
    assert a.json()["task_id"] == b.json()["task_id"]
    assert b.headers["Idempotent-Replayed"] == "true"
    with session_factory() as s:
        assert len(list(s.scalars(select(Task).where(Task.type == "vm.dr_failback")))) == 1


def test_scheduler_skips_vm_with_open_failback(client, session_factory, vm):
    assert client.post(f"/vms/{vm}/failback").status_code == 202
    with session_factory() as s:
        before = s.query(Task).filter(Task.type == "vm.replicate").count()
    replicate_once(session_factory, Settings(), datetime(2099, 1, 1, tzinfo=UTC))
    with session_factory() as s:
        assert s.query(Task).filter(Task.type == "vm.replicate").count() == before


def _install(monkeypatch, handler):
    monkeypatch.setattr(
        cli, "make_client", lambda api: httpx.Client(base_url=api, transport=httpx.MockTransport(handler))
    )


def test_cli_failback_wait_exit_codes(monkeypatch):
    seen = []
    state = {"s": "succeeded"}

    def h(r):
        if r.method == "POST":
            seen.append((r.url.path, r.content))
            return httpx.Response(202, json={"task_id": 8, "target_id": 3})
        t = {"id": 8, "type": "vm.dr_failback", "target_id": 3, "state": state["s"], "error": None}
        return httpx.Response(200, json=t)

    _install(monkeypatch, h)
    res = runner.invoke(cli.app, ["vms", "failback", "3", "--to", "2", "--wait"])
    assert res.exit_code == 0, res.output
    assert seen[0][0] == "/vms/3/failback" and json.loads(seen[0][1]) == {"host_id": 2}
    assert "forward protection is off" in res.output and "minihci vms protect 3 --interval" in res.output
    state["s"] = "rolled_back"
    res = runner.invoke(cli.app, ["vms", "failback", "3", "--wait"])
    assert res.exit_code != 0 and "forward protection" not in res.output
    _install(monkeypatch, lambda r: httpx.Response(409, json={"detail": "vm is not at the DR site"}))
    res = runner.invoke(cli.app, ["vms", "failback", "3"])
    assert res.exit_code == 1 and "not at the DR site" in res.stderr


def test_cli_failbacks_table(monkeypatch):
    row = {
        "id": 1, "task_id": 9, "from_host_id": 5, "to_host_id": 2, "replica_id": 4, "running_at": "t",
        "failback_ms": 700, "final_sync_bytes": 10, "data_loss_s": 0.0,
    }  # fmt: skip
    _install(monkeypatch, lambda r: httpx.Response(200, json=[row]))
    res = runner.invoke(cli.app, ["vms", "failbacks", "3"])
    assert res.exit_code == 0, res.output
    assert "FAILBACK_MS" in res.stdout and "700" in res.stdout
