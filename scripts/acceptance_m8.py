"""M8 acceptance: planned failback from the DR site to a primary host (D-041). OWNER SCRIPT: moves the VM.

Needs the VM running on a DR host. Steps: start the acceptance_m5 marker loop in the guest, PUT
/vms/ID/protection (enabled; at the DR site this is the reverse direction), wait for >= 2 succeeded
dest_site='primary' replicas, read the last marker, POST /vms/ID/failback {host_id: --to}, wait for the task,
read the last marker on the primary host, check the VM live-migrates to another primary host, and write
docs/benchmarks/failback-<date>.md (failback_ms, final_sync_bytes, markers_lost). Refuses to run unless
MINIHCI_REAL_HOSTS is set.

--runs exists for the interface but only 1 is accepted (N > 1 exits 2 before doing anything): no planned move
back to the DR site exists. To repeat: get the VM back to DR with the acceptance_m5 failover path (a dead host
or `minihci vms failover ID --force`, which destroys the live domain; see scripts/acceptance_m5.py), then run
this script again with --runs 1. A failback also disables reverse protection and leaves forward protection off
(`minihci vms failback ID` is the CLI form of the failback step).

  MINIHCI_REAL_HOSTS=1 uv run python scripts/acceptance_m8.py --api http://127.0.0.1:8000 --vm 1 --to 2
"""

import argparse
import sys
import time
from datetime import date
from pathlib import Path

try:
    from scripts import acceptance_m5, benchlib, guestlib
except ImportError:  # run as `python scripts/acceptance_m8.py`
    import acceptance_m5  # type: ignore[no-redef]
    import benchlib  # type: ignore[no-redef]
    import guestlib  # type: ignore[no-redef]

COLS = ("failback_ms", "final_sync_bytes", "markers_lost", "migrate_ok")


def markers_lost(before: int, after: int) -> int:
    """Markers written before the failback that the primary copy lacks (0 when it is at or past `before`)."""
    return max(0, before - after)


def render_report(rows: list[dict], vm: int, day: str, error: str | None = None) -> str:
    out = [f"# Failback acceptance, {day}", "", f"- vm: {vm}", f"- runs: {len(rows)}"]
    if error:
        out.append(f"- FAILED: {error}")
    out.append("")
    out.append("| run | " + " | ".join(COLS) + " |")
    out.append("|" + "|".join(" --- " for _ in range(len(COLS) + 1)) + "|")
    out += [f"| {i} | " + " | ".join(str(r[c]) for c in COLS) + " |" for i, r in enumerate(rows, 1)]
    return "\n".join(out) + "\n"


def check(r):
    """Return r when it is not an HTTP error; else SystemExit carrying the server's JSON `detail`."""
    if r.status_code >= 400:
        try:
            detail = r.json().get("detail", r.text)
        except Exception:  # noqa: BLE001  non-JSON body
            detail = r.text
        raise SystemExit(f"HTTP {r.status_code}: {detail}")
    return r


def post_failback(post, bound_s: float = 120, poll_s: float = 3, sleep=time.sleep, clock=time.monotonic):
    """POST the failback; retry a 409 'vm has an open task' (the scheduler's periodic replicate) for bound_s.

    Every other refusal (reverse protection off, no reverse replica, host not ready...) fails at once.
    """
    deadline = clock() + bound_s
    while True:
        r = post()
        if r.status_code != 409 or "open task" not in str(r.json().get("detail")) or clock() > deadline:
            return check(r)
        sleep(poll_s)


def wait_for(check, timeout_s: float, what: str, poll_s: float = 2):
    """Return check()'s first truthy value; SystemExit when timeout_s passes."""
    deadline = time.monotonic() + timeout_s
    while not (v := check()):
        if time.monotonic() > deadline:
            raise SystemExit(f"timed out waiting for {what}")
        time.sleep(poll_s)
    return v


def last_marker(uri: str, name: str) -> int:
    g = guestlib.GuestConsole(uri, name)
    try:
        out = g.run("sudo tail -1 /root/marks").split()
    finally:
        g.close()
    if not out:
        raise SystemExit("no marker found (/root/marks empty)")
    return int(float(out[-1]))


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--api", default="http://127.0.0.1:8000")
    p.add_argument("--vm", type=int, required=True)
    p.add_argument("--to", type=int, required=True, help="id of the primary host to fail back to")
    p.add_argument("--runs", type=int, default=1)
    p.add_argument("--interval", type=int, default=60)
    p.add_argument("--timeout", type=float, default=900.0)
    p.add_argument("--out-dir", type=Path, default=Path("docs/benchmarks"))
    args = p.parse_args(argv)

    benchlib.require_real_hosts()
    if args.runs != 1:
        print(
            "refusing --runs > 1: no planned move back to the DR site exists. Get the VM back to DR "
            "(acceptance_m5 failover path: `minihci vms failover ID --force` or a dead host), "
            "then re-run with --runs 1.",
            file=sys.stderr,
        )
        raise SystemExit(2)
    import httpx

    rows: list[dict] = []
    with httpx.Client(base_url=args.api, timeout=30) as c:

        def get(path):
            return check(c.get(path)).json()

        def run_task(r, what):
            tid = check(r).json()["task_id"]
            t = wait_for(
                lambda: (t := get(f"/tasks/{tid}"))["state"] in ("succeeded", "failed", "rolled_back") and t,
                args.timeout,
                what,
            )
            if t["state"] != "succeeded":
                raise SystemExit(f"{what} ended {t['state']}: {t.get('error')}")
            return tid

        error = None
        try:
            vm, hosts = get(f"/vms/{args.vm}"), get("/hosts")
            site = {h["id"]: h["site"] for h in hosts}
            uri = {h["id"]: h["libvirt_uri"] for h in hosts}
            if site[vm["host_id"]] != "dr":
                raise SystemExit(f"vm {args.vm} is not on a DR host; bring it to the DR site first")
            check(
                c.put(f"/vms/{args.vm}/protection", json={"interval_s": args.interval, "retention": 3, "enabled": True})
            )
            g = guestlib.GuestConsole(uri[vm["host_id"]], vm["name"])
            g.run(acceptance_m5.MARKER_LOOP)
            g.close()
            wait_for(
                lambda: (
                    sum(
                        r["dest_site"] == "primary" and r["status"] == "succeeded"
                        for r in get(f"/vms/{args.vm}/replicas")
                    )
                    >= 2
                ),
                args.timeout,
                ">= 2 reverse replicas",
            )
            before = last_marker(uri[vm["host_id"]], vm["name"])
            tid = run_task(
                post_failback(lambda: c.post(f"/vms/{args.vm}/failback", json={"host_id": args.to})), "failback"
            )
            fb = next(r for r in get(f"/vms/{args.vm}/failbacks") if r["task_id"] == tid)
            # kept from here on: a later failure must not lose the failback numbers
            row = {
                "failback_ms": fb["failback_ms"],
                "final_sync_bytes": fb["final_sync_bytes"],
                "markers_lost": None,
                "migrate_ok": False,
            }
            rows.append(row)
            vm = get(f"/vms/{args.vm}")
            row["markers_lost"] = markers_lost(before, last_marker(uri[vm["host_id"]], vm["name"]))
            # live migration between primary hosts still works after a failback
            other = next(
                (
                    h["id"]
                    for h in get("/hosts")
                    if h["site"] == "primary" and h["status"] == "ready" and h["id"] != vm["host_id"]
                ),
                None,
            )
            if other is None:
                print("migrate check skipped: no second ready primary host", file=sys.stderr)
            else:
                run_task(c.post(f"/vms/{args.vm}/migrate", json={"host_id": other}), "migrate")
                row["migrate_ok"] = get(f"/vms/{args.vm}")["host_id"] == other
            print(f"run 1: {row}")
        except (Exception, SystemExit) as e:  # noqa: BLE001  the report below is written whatever failed
            error = f"{type(e).__name__}: {e}"
            print(f"FAILED: {error}", file=sys.stderr)
        finally:
            day = date.today().isoformat()
            md = render_report(rows, args.vm, day, error)
            args.out_dir.mkdir(parents=True, exist_ok=True)
            (args.out_dir / f"failback-{day}.md").write_text(md)
            print(md)
            print(
                "Failback does not re-enable forward protection: run "
                f"`minihci vms protect {args.vm} --interval {args.interval} --retention 3`."
            )
    return 0 if error is None and rows and all(r["migrate_ok"] and r["markers_lost"] == 0 for r in rows) else 1


if __name__ == "__main__":
    sys.exit(main())
