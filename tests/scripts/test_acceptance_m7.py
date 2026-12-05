"""Pure parts of scripts/acceptance_m7.py (the script itself is owner-run)."""

import pytest

from scripts import acceptance_m7


def test_split_math():
    assert acceptance_m7.split(100.0, 135.0, 135.4, 140.0) == {
        "detect_s": 35.0,
        "fence_ms": 400,
        "start_s": 4.6,
        "total_s": 40.0,
    }


def test_refuses_without_real_hosts(monkeypatch, capsys):
    monkeypatch.delenv("MINIHCI_REAL_HOSTS", raising=False)
    with pytest.raises(SystemExit) as e:
        acceptance_m7.main(["--host", "host1", "--vm", "1", "--mode", "suspend"])
    assert e.value.code == 2
    assert "MINIHCI_REAL_HOSTS" in capsys.readouterr().err


def test_restore_line_and_report():
    assert "virsh -c qemu:///system start host1" in acceptance_m7.restore_line("suspend", "host1")
    assert acceptance_m7.restore_line("destroy", "host1").endswith("virsh -c qemu:///system start host1")
    md = acceptance_m7.render_report([acceptance_m7.split(0.0, 35.0, 35.4, 40.0)], "destroy", "host1", "2026-12-04")
    assert "| 1 | 35.0 | 400 | 4.6 | 40.0 |" in md


def test_task_state_reads_the_task():
    class R:
        def raise_for_status(self):
            return self

        def json(self):
            return {"state": "succeeded"}

    class C:
        def get(self, url):
            assert url == "/tasks/7"
            return R()

    assert acceptance_m7.task_state(C(), 7) in acceptance_m7.TASK_DONE


def _fake_virsh(state):
    calls = []

    class Done:
        stdout = f"{state}\n"

    def run(cmd, **kw):
        calls.append(cmd[3])
        return Done()

    return calls, run


@pytest.mark.parametrize(
    "state,expected",
    [("paused", ["domstate", "resume"]), ("shut off", ["domstate", "start"]), ("running", ["domstate"])],
)
def test_restore_host_is_state_aware(state, expected):
    calls, run = _fake_virsh(state)
    acceptance_m7.restore_host("host1", run=run)
    assert calls == expected


def test_restore_host_unknown_state_exits_cleanly():
    calls, run = _fake_virsh("crashed")
    with pytest.raises(SystemExit) as e:
        acceptance_m7.restore_host("host1", run=run)
    assert "crashed" in str(e.value) and calls == ["domstate"]


def test_restore_host_failed_command_prints_manual_command():
    import subprocess

    def run(cmd, **kw):
        raise subprocess.CalledProcessError(1, cmd)

    with pytest.raises(SystemExit) as e:
        acceptance_m7.restore_host("host1", run=run)
    assert "virsh -c qemu:///system start host1" in str(e.value)
