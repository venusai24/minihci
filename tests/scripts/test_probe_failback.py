"""Pure parts of scripts/probe_failback.py (the probe itself is owner-run)."""

import pytest

from scripts import probe_failback


def test_probe_report_format():
    rows = [{"q": "P1", "ok": False, "detail": "refused: a|b"}, {"q": "P3", "ok": True, "detail": "{}"}]
    md = probe_failback.render_report(rows, "2026-12-04", "/srv/minihci/replicas")
    assert md.startswith("# Failback probe, 2026-12-04")
    assert "| P1 | backupBegin (incremental, push) on a paused domain | FAIL | refused: a\\|b |" in md
    assert "| P3 | laptop opens a host-written file under the replica dir | PASS | {} |" in md
    assert "swaps" in md  # P1 failed -> Task 14 consequence is stated


def test_probe_refuses_without_real_hosts(monkeypatch, capsys):
    monkeypatch.delenv("MINIHCI_REAL_HOSTS", raising=False)
    monkeypatch.setattr("sys.argv", ["probe_failback.py"])
    with pytest.raises(SystemExit) as e:
        probe_failback.main()
    assert e.value.code == 2
    assert "MINIHCI_REAL_HOSTS" in capsys.readouterr().err


def test_report_marks_skipped():
    md = probe_failback.render_report([{"q": "P2", "ok": None, "detail": "skipped (P1 failed)"}], "d", "/r")
    assert "| P2 | a synced guest marker written just before the pause is in the incremental | SKIPPED |" in md


def test_marker_helpers():
    cmd = probe_failback.write_marker_cmd("abc123")
    assert "/root/marks" in cmd and "/tmp" not in cmd and cmd.endswith("sync")
    assert probe_failback.marker_present("old\r\nabc123\n", "abc123")
    assert not probe_failback.marker_present("old\nabc1234\n", "abc123")
