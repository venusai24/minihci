"""M7 acceptance: power fencing of a dead host, then HA restart. OWNER SCRIPT: suspends/destroys a host VM.

For each run it runs `virsh -c qemu:///system suspend|destroy NAME`, polls the API until the host is dead,
fenced (the `fence` block of the host in GET /hosts) and the VM runs on another host, then restores the host
(by its `virsh domstate`: paused -> resume, shut off -> start, running -> nothing; a fenced host is shut off), waits for it to be ready and migrates the VM back to it (so --runs N works). Prints and writes
docs/benchmarks/fence-<date>.md with per run detect_s, fence_ms, start_s, total_s. Refuses to run unless MINIHCI_REAL_HOSTS is set. The host must have a
power endpoint (`minihci hosts power`), and the VM must run on it at the start of every run.

  MINIHCI_REAL_HOSTS=1 uv run python scripts/acceptance_m7.py --api http://127.0.0.1:8000 \\
      --host host1 --vm 1 --mode suspend --runs 5
"""

import argparse
import subprocess
import sys
import time
from datetime import date
from pathlib import Path

try:
    from scripts import benchlib
except ImportError:  # run as `python scripts/acceptance_m7.py`
    import benchlib  # type: ignore[no-redef]

LAPTOP_URI = "qemu:///system"
RESTORE = {"suspend": "resume", "destroy": "start"}
COLS = ("detect_s", "fence_ms", "start_s", "total_s")


def split(failed_at: float, dead_at: float, fenced_at: float, running_at: float) -> dict:
    """Phases of one run from four wall-clock seconds: detection, fencing, restart, and the whole outage."""
    return {
        "detect_s": round(dead_at - failed_at, 1),
        "fence_ms": round((fenced_at - dead_at) * 1000),
        "start_s": round(running_at - fenced_at, 1),
        "total_s": round(running_at - failed_at, 1),
    }


def restore_line(mode: str, name: str) -> str:
    cmd = RESTORE[mode]
    extra = "  (a fenced host is shut off, so use `start`; `resume` only if domstate says paused)" if mode == "suspend" else ""
    return f"To bring the host back, run: virsh -c {LAPTOP_URI} {'start' if mode == 'suspend' else cmd} {name}{extra}"


def restore_host(name: str, run=subprocess.run) -> None:
    """Bring the host domain back from whatever state it is in. Exits with a message (no traceback) on failure."""
    try:
        out = run(["virsh", "-c", LAPTOP_URI, "domstate", name], check=True, capture_output=True, text=True).stdout
        state = out.strip()
        action = {"paused": "resume", "shut off": "start", "running": None}.get(state, "?")
        if action == "?":
            raise SystemExit(f"cannot restore {name}: unexpected domain state {state!r}; fix it by hand with virsh")
        if action:
            run(["virsh", "-c", LAPTOP_URI, action, name], check=True)
    except subprocess.CalledProcessError as e:
        raise SystemExit(f"restoring {name} failed ({e}); run by hand: virsh -c {LAPTOP_URI} start {name}") from None


def render_report(rows: list[dict], mode: str, host: str, day: str) -> str:
    out = [f"# Fence acceptance, {day}", "", f"- host: {host}", f"- mode: {mode}", f"- runs: {len(rows)}", ""]
    out.append("| run | " + " | ".join(COLS) + " |")
    out.append("|" + "|".join(" --- " for _ in range(len(COLS) + 1)) + "|")
    out += [f"| {i} | " + " | ".join(str(r[c]) for c in COLS) + " |" for i, r in enumerate(rows, 1)]
    return "\n".join(out) + "\n"


def poll(check, timeout_s: float, what: str, poll_s: float = 0.25) -> float:
    """Return the wall-clock time at which check() first was truthy; SystemExit when timeout_s passes."""
    deadline = time.monotonic() + timeout_s
    while not check():
        if time.monotonic() > deadline:
            raise SystemExit(f"timed out waiting for {what}")
        time.sleep(poll_s)
    return time.time()


TASK_DONE = ("succeeded", "failed", "rolled_back")


def task_state(client, task_id: int) -> str:
    return client.get(f"/tasks/{task_id}").raise_for_status().json()["state"]


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--api", default="http://127.0.0.1:8000")
    p.add_argument("--host", required=True, help="host name = libvirt domain on the laptop")
    p.add_argument("--vm", type=int, required=True)
    p.add_argument("--mode", choices=sorted(RESTORE), required=True)
    p.add_argument("--runs", type=int, default=5)
    p.add_argument("--timeout", type=float, default=300.0)
    p.add_argument("--out-dir", type=Path, default=Path("docs/benchmarks"))
    args = p.parse_args(argv)

    benchlib.require_real_hosts()
    import httpx

    rows: list[dict] = []
    touched = False
    try:
        with httpx.Client(base_url=args.api, timeout=30) as c:

            def host() -> dict:
                hosts = c.get("/hosts").raise_for_status().json()
                return next((h for h in hosts if h["name"] == args.host), {})

            def vm() -> dict:
                return c.get(f"/vms/{args.vm}").raise_for_status().json()

            hid = host().get("id")
            if hid is None:
                raise SystemExit(f"unknown host: {args.host}")
            for run in range(args.runs):
                if vm()["host_id"] != hid:
                    raise SystemExit(f"vm {args.vm} is not on {args.host}; migrate it there first")
                old_fenced_at = (host()["fence"] or {}).get("fenced_at")
                touched = True
                failed_at = time.time()
                subprocess.run(["virsh", "-c", LAPTOP_URI, args.mode, args.host], check=True)
                dead_at = poll(lambda: host()["status"] == "dead", args.timeout, "host dead")

                def fenced(old=old_fenced_at) -> bool:
                    f = host()["fence"] or {}
                    return f.get("status") == "succeeded" and f.get("fenced_at") != old

                fenced_at = poll(fenced, args.timeout, "fence")
                running_at = poll(
                    lambda: vm()["actual_state"] == "running" and vm()["host_id"] != hid,
                    args.timeout,
                    "vm running elsewhere",
                )
                rows.append(split(failed_at, dead_at, fenced_at, running_at))
                print(f"run {run + 1}: {rows[-1]}")
                restore_host(args.host)
                touched = False
                poll(lambda: host()["status"] == "ready", args.timeout, "host ready", poll_s=2)
                tid = c.post(f"/vms/{args.vm}/migrate", json={"host_id": hid}).raise_for_status().json()["task_id"]
                poll(lambda t=tid: task_state(c, t) in TASK_DONE, args.timeout, "migrate back", poll_s=2)
                if task_state(c, tid) != "succeeded":
                    raise SystemExit(f"migrating vm {args.vm} back to {args.host} ended {task_state(c, tid)}")
    finally:
        if rows:
            day = date.today().isoformat()
            md = render_report(rows, args.mode, args.host, day)
            args.out_dir.mkdir(parents=True, exist_ok=True)
            (args.out_dir / f"fence-{day}.md").write_text(md)
            print(md)
        print(restore_line(args.mode, args.host) + ("" if touched else "  (only needed if the host is still down)"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
