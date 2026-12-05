import pytest
from alembic import command
from fastapi.testclient import TestClient
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError

from minihci.app import create_app
from minihci.config import Settings
from tests.dbutil import TEST_DB_URL, alembic_config


def _host(c, name="h", power=None, status="ready"):
    uri, pid = power or (None, None)
    return c.execute(
        text(
            "INSERT INTO hosts (name, libvirt_uri, power_uri, power_id, status) "
            "VALUES (:n, :n, :u, :p, :s) RETURNING id"
        ),
        {"n": name, "u": uri, "p": pid, "s": status},
    ).scalar_one()


def _fence(c, host_id, status="succeeded", failed_at="2026-01-01T00:00:00Z"):
    tid = c.execute(text("INSERT INTO tasks (type, target_id) VALUES ('host.fence', 1) RETURNING id")).scalar_one()
    c.execute(
        text("INSERT INTO host_fences (task_id, host_id, failed_at, method, status) VALUES (:t, :h, :f, 'power', :s)"),
        {"t": tid, "h": host_id, "f": failed_at, "s": status},
    )


def test_power_fields_both_or_neither(engine, session_factory):
    with pytest.raises(IntegrityError), engine.begin() as c:
        c.execute(text("INSERT INTO hosts (name, libvirt_uri, power_uri) VALUES ('a', 'a', 'qemu:///system')"))
    with engine.begin() as c:
        _host(c, "ok", ("qemu:///system", "vm1"))


def test_power_endpoint_unique(engine, session_factory):
    with engine.begin() as c:
        _host(c, "a", ("qemu:///system", "vm1"))
    with pytest.raises(IntegrityError), engine.begin() as c:
        _host(c, "b", ("qemu:///system", "vm1"))
    with engine.begin() as c:  # a removed host frees the endpoint
        _host(c, "c", ("qemu:///system", "vm2"), status="removed")
        _host(c, "d", ("qemu:///system", "vm2"))
    client = TestClient(create_app(Settings(), session_factory=session_factory))
    r = client.post(
        "/hosts",
        json={"name": "e", "libvirt_uri": "qemu+ssh://e/system", "power_uri": "qemu:///system", "power_id": "vm1"},
    )
    assert r.status_code == 409


def test_host_fence_one_success_per_outage(engine, session_factory):
    with engine.begin() as c:
        hid = _host(c)
        _fence(c, hid)
        _fence(c, hid, status="failed")
        _fence(c, hid, failed_at="2026-01-02T00:00:00Z")
    with pytest.raises(IntegrityError), engine.begin() as c:
        _fence(c, hid)


def test_migration_roundtrip(engine, session_factory):
    cfg = alembic_config(TEST_DB_URL)
    try:
        command.downgrade(cfg, "0012")
        insp = inspect(engine)
        assert "host_fences" not in insp.get_table_names()
        assert "power_uri" not in {c["name"] for c in insp.get_columns("hosts")}
        assert "fenced_at" not in {c["name"] for c in insp.get_columns("ha_restarts")}
    finally:
        command.upgrade(cfg, "head")
    insp = inspect(engine)
    assert "host_fences" in insp.get_table_names()
    assert "uq_hosts_power" in {i["name"] for i in insp.get_indexes("hosts")}
    assert "fenced_at" in {c["name"] for c in insp.get_columns("ha_restarts")}
