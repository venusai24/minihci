import pytest
from alembic import command
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError

from minihci.config import Settings
from minihci.dr.paths import dest_site_for, replica_root
from minihci.driver import libvirt as lv
from minihci.driver.base import DriverError
from tests.dbutil import TEST_DB_URL, alembic_config
from tests.stubs.fake_libvirt import FakePool, FakeVolume
from tests.test_dr_schema import _host, _replica, _task, _vm

U1 = "qemu:///system"
IMG, VMS, DR, REP = "/srv/b", "/srv/v", "/srv/d", "/srv/r"


def _setup(c):
    h = _host(c)
    return h, _vm(c, h)


def test_dest_site_default_dr(engine, session_factory):
    with engine.begin() as c:
        h, v = _setup(c)
        _replica(c, v, _task(c, v), h)
        assert c.execute(text("SELECT dest_site FROM replicas")).scalar_one() == "dr"


def test_dest_site_check(engine, session_factory):
    with engine.begin() as c:
        h, v = _setup(c)
        _replica(c, v, _task(c, v), h)
    with pytest.raises(IntegrityError), engine.begin() as c:
        c.execute(text("UPDATE replicas SET dest_site = 'moon'"))
    with engine.begin() as c:
        c.execute(text("UPDATE replicas SET dest_site = 'primary'"))


def test_failback_task_unique(engine, session_factory):
    def ins(c, t, h, v):
        c.execute(
            text(
                "INSERT INTO dr_failbacks (task_id, vm_id, from_host_id, to_host_id, from_disk_path, disk_path) "
                "VALUES (:t, :v, :h, :h, '/a', '/b')"
            ),
            {"t": t, "v": v, "h": h},
        )

    with engine.begin() as c:
        h, v = _setup(c)
        t = _task(c, v)
        ins(c, t, h, v)
    with pytest.raises(IntegrityError), engine.begin() as c:
        ins(c, t, h, v)


def test_migration_roundtrip(engine, session_factory):
    cfg = alembic_config(TEST_DB_URL)
    try:
        command.downgrade(cfg, "0013")
        insp = inspect(engine)
        assert "dr_failbacks" not in insp.get_table_names()
        assert "dest_site" not in {c["name"] for c in insp.get_columns("replicas")}
    finally:
        command.upgrade(cfg, "head")
    insp = inspect(engine)
    assert "dr_failbacks" in insp.get_table_names()
    assert "ix_replicas_vm_dest_status_time" in {i["name"] for i in insp.get_indexes("replicas")}


def test_paths_mapping():
    s = Settings(dr_root="/d", primary_replica_root="/p")
    assert (dest_site_for("primary"), dest_site_for("dr")) == ("dr", "primary")
    assert (replica_root(s, "dr"), replica_root(s, "primary")) == ("/d", "/p")
    with pytest.raises(ValueError):
        dest_site_for("x")
    with pytest.raises(ValueError):
        replica_root(s, "x")


def test_replica_pool_path_accepted(stub_libvirt):
    d = lv.LibvirtDriver(storage_uris=[U1], image_root=IMG, storage_root=VMS, dr_root=DR, primary_replica_root=REP)
    try:
        base = f"{REP}/r0.qcow2"
        stub_libvirt.host(U1).storage = {}
        pool = FakePool(stub_libvirt.host(U1), "seed", REP)
        stub_libvirt.host(U1).storage[base] = FakeVolume(pool, "r0.qcow2", base, 10_000)
        new = f"{REP}/r1.qcow2"
        d.create_disk_overlay(base, new)
        assert stub_libvirt.host(U1).storage[new].backing == base
        assert stub_libvirt.host(U1).pools["minihci-replicas"].path == REP
        for bad in ("/etc/x.qcow2", f"{REP}/sub/x.qcow2"):
            with pytest.raises(DriverError):
                d.delete_disk(bad)
    finally:
        lv.stop_event_loop()
