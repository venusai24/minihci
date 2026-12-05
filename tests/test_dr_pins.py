from sqlalchemy import text

from minihci.dr.pins import pinned_replica_ids
from tests.test_dr_schema import _host, _replica, _task, _vm


def test_pinned_ids_follow_current_disk(engine, session_factory):
    with engine.begin() as c:
        h = _host(c)
        v = _vm(c, h)  # disk_path '/d'
        t = _task(c, v)
        _replica(c, v, t, h)
        rid = c.execute(text("SELECT id FROM replicas")).scalar_one()
        c.execute(
            text(
                "INSERT INTO dr_failovers (task_id, vm_id, replica_id, from_host_id, dr_host_id, from_disk_path, "
                "disk_path) VALUES (:t, :v, :r, :h, :h, '/old', '/d')"
            ),
            {"t": t, "v": v, "r": rid, "h": h},
        )
    with session_factory() as s:
        assert pinned_replica_ids(s, v) == frozenset({rid})
    with engine.begin() as c:
        c.execute(text("UPDATE vms SET disk_path = '/elsewhere' WHERE id = :v"), {"v": v})
    with session_factory() as s:
        assert pinned_replica_ids(s, v) == frozenset()


def test_pins_failback_row_and_null_replica(engine, session_factory):
    with engine.begin() as c:
        h = _host(c)
        v = _vm(c, h)  # disk_path '/d'
        t = _task(c, v)
        _replica(c, v, t, h)
        rid = c.execute(text("SELECT id FROM replicas")).scalar_one()
        c.execute(
            text(
                "INSERT INTO dr_failbacks (task_id, vm_id, replica_id, from_host_id, to_host_id, from_disk_path, "
                "disk_path) VALUES (:t, :v, :r, :h, :h, '/old', '/d')"
            ),
            {"t": t, "v": v, "r": rid, "h": h},
        )
    with session_factory() as s:
        assert pinned_replica_ids(s, v) == frozenset({rid})
    with engine.begin() as c:
        c.execute(text("UPDATE dr_failbacks SET replica_id = NULL"))
    with session_factory() as s:
        assert pinned_replica_ids(s, v) == frozenset()
