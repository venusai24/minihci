from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from minihci.config import Settings
from minihci.driver.base import PowerState
from minihci.driver.fake import FakeDriver
from minihci.ha.fencing import outage_key, power_fence_ok
from minihci.models import Host, HostFence
from minihci.tasks.engine import enqueue
from tests.helpers import add_ready_host, drain, load_task
from tests.test_vm_power import URI

BMC = "ipmi://bmc-a"
BEAT = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
FAST = Settings(fence_timeout_s=0.3, fence_poll_s=0.05)


@pytest.fixture
def driver():
    return FakeDriver()


@pytest.fixture
def hid(session_factory, driver):
    hid = add_ready_host(session_factory, driver)
    with session_factory() as s, s.begin():
        h = s.get(Host, hid)
        h.status, h.missed_heartbeats, h.last_heartbeat = "dead", 3, BEAT
        h.power_uri, h.power_id = BMC, URI
    return hid


def fence(session_factory, driver, hid, manual=False, settings=FAST, failed_at=BEAT):
    with session_factory() as s, s.begin():
        tid = enqueue(s, "host.fence", hid, {"failed_at": failed_at.isoformat(), "manual": manual}).id
    drain(session_factory, driver, settings=settings)
    return load_task(session_factory, tid)


def row(session_factory):
    with session_factory() as s:
        return s.scalars(select(HostFence)).one()


def test_fence_powers_off_dead_host(session_factory, driver, hid):
    t = fence(session_factory, driver, hid)
    assert t.state == "succeeded", t.error
    r = row(session_factory)
    assert (r.status, r.method, r.failed_at) == ("succeeded", "power", BEAT)
    assert r.fence_ms >= 0 and r.fenced_at is not None
    assert driver.power_status(BMC, URI) == PowerState.OFF


def test_fence_skips_power_off_when_already_off(session_factory, driver, hid, monkeypatch):
    driver.power_off_host(URI)
    monkeypatch.setattr(driver, "power_off", lambda *a: pytest.fail("power_off called"))
    assert fence(session_factory, driver, hid).state == "succeeded"


def test_fence_fails_on_timeout(session_factory, driver, hid, monkeypatch):
    monkeypatch.setattr(driver, "power_off", lambda *a: None)
    t = fence(session_factory, driver, hid)
    assert t.state == "rolled_back"
    r = row(session_factory)
    assert r.status == "failed" and "not confirmed off" in r.error


def test_fence_fails_when_bmc_down(session_factory, driver, hid):
    driver.fake_bmc_down(BMC)
    t = fence(session_factory, driver, hid)
    assert t.state == "rolled_back"
    assert row(session_factory).status == "failed"
    assert driver.power_status("ipmi://other", URI) == PowerState.ON


def _aborts(session_factory, driver, hid, caplog, monkeypatch):
    monkeypatch.setattr(driver, "power_off", lambda *a: pytest.fail("power_off called"))
    monkeypatch.setattr(driver, "power_status", lambda *a: pytest.fail("power_status called"))
    with caplog.at_level("WARNING"):
        t = fence(session_factory, driver, hid)
    assert t.state == "rolled_back"
    r = row(session_factory)
    assert (r.status, r.error) == ("failed", "aborted: host answered")
    assert any(rec.message == "host_fence_aborted" for rec in caplog.records)


def test_fence_aborts_when_host_returns(session_factory, driver, hid, caplog, monkeypatch):
    with session_factory() as s, s.begin():
        s.get(Host, hid).status = "ready"
    _aborts(session_factory, driver, hid, caplog, monkeypatch)


def test_fence_aborts_when_dead_host_answers(session_factory, driver, hid, caplog, monkeypatch):
    # what heartbeat._apply writes on a good ping while the host stays dead
    with session_factory() as s, s.begin():
        h = s.get(Host, hid)
        h.missed_heartbeats, h.last_heartbeat = 0, BEAT + timedelta(seconds=5)
    _aborts(session_factory, driver, hid, caplog, monkeypatch)


def test_manual_fence_makes_no_driver_call(session_factory, driver, hid, monkeypatch):
    for m in ("power_off", "power_status"):
        monkeypatch.setattr(driver, m, lambda *a: pytest.fail("driver called"))
    t = fence(session_factory, driver, hid, manual=True)
    assert t.state == "succeeded", t.error
    assert row(session_factory).method == "manual"


def test_power_fence_ok_matches_outage(session_factory, driver, hid):
    fence(session_factory, driver, hid)
    now = datetime.now(UTC)
    with session_factory() as s:
        h = s.get(Host, hid)
        assert outage_key(h, Settings(), now) == BEAT
        assert power_fence_ok(s, h, Settings(), now)
    with session_factory() as s, s.begin():
        s.get(Host, hid).last_heartbeat = BEAT + timedelta(seconds=5)
    with session_factory() as s:
        assert not power_fence_ok(s, s.get(Host, hid), Settings(), now)
