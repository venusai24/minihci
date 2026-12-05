"""Pure parts of scripts/acceptance_m8.py (the script itself is owner-run)."""

import pytest

from scripts import acceptance_m8


def test_markers_lost():
    assert acceptance_m8.markers_lost(100, 100) == 0
    assert acceptance_m8.markers_lost(100, 105) == 0
    assert acceptance_m8.markers_lost(100, 97) == 3


def test_refuses_without_real_hosts(monkeypatch, capsys):
    monkeypatch.delenv("MINIHCI_REAL_HOSTS", raising=False)
    with pytest.raises(SystemExit) as e:
        acceptance_m8.main(["--vm", "1", "--to", "2"])
    assert e.value.code == 2
    assert "MINIHCI_REAL_HOSTS" in capsys.readouterr().err


def test_runs_above_one_fails_fast(monkeypatch, capsys):
    import httpx

    monkeypatch.setenv("MINIHCI_REAL_HOSTS", "1")

    def boom(*a, **k):
        raise AssertionError("HTTP client created")

    monkeypatch.setattr(httpx, "Client", boom)
    with pytest.raises(SystemExit) as e:
        acceptance_m8.main(["--vm", "1", "--to", "2", "--runs", "2"])
    assert e.value.code == 2
    assert "--runs 1" in capsys.readouterr().err


def test_render_partial_row_and_failure():
    row = {"failback_ms": 900, "final_sync_bytes": 4096, "markers_lost": None, "migrate_ok": False}
    md = acceptance_m8.render_report([row], 1, "2026-12-05", "RuntimeError: console died")
    assert "| 1 | 900 | 4096 | None | False |" in md
    assert "FAILED: RuntimeError: console died" in md
    assert "FAILED: x" in acceptance_m8.render_report([], 1, "2026-12-05", "x")


def test_render_report():
    md = acceptance_m8.render_report(
        [{"failback_ms": 900, "final_sync_bytes": 4096, "markers_lost": 0, "migrate_ok": True}], 1, "2026-12-05"
    )
    assert "| 1 | 900 | 4096 | 0 | True |" in md


class FakeResp:
    def __init__(self, code, detail=None):
        self.status_code, self.text, self._d = code, str(detail), detail

    def json(self):
        return {"detail": self._d} if self._d else {"task_id": 7}


def _post(codes):
    it = iter(codes)
    calls = []

    def post():
        calls.append(1)
        return next(it)

    return post, calls


def test_failback_409_open_task_then_202():
    post, calls = _post([FakeResp(409, "vm has an open task"), FakeResp(202)])
    sleeps = []
    r = acceptance_m8.post_failback(post, sleep=sleeps.append)
    assert r.status_code == 202 and len(calls) == 2 and sleeps == [3]


def test_failback_persistent_open_task_fails_after_bound():
    t = [0.0]
    post, calls = _post([FakeResp(409, "vm has an open task")] * 100)
    with pytest.raises(SystemExit) as e:
        acceptance_m8.post_failback(post, sleep=lambda s: t.__setitem__(0, t[0] + s), clock=lambda: t[0])
    assert "409: vm has an open task" in str(e.value)
    assert len(calls) == 42  # 0..120 s every 3 s, then one past the bound


def test_failback_other_409_fails_immediately_with_detail():
    post, calls = _post([FakeResp(409, "reverse protection is not enabled")])
    with pytest.raises(SystemExit) as e:
        acceptance_m8.post_failback(post, sleep=lambda s: pytest.fail("slept"))
    assert "reverse protection is not enabled" in str(e.value) and len(calls) == 1
