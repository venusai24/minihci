#!/usr/bin/env python3
"""Failback probe (M8A Task 8). Owner runs this; it refuses to run without MINIHCI_REAL_HOSTS=1.

Answers, on the lab, the three questions the failback design (Task 14) rests on, and writes
docs/benchmarks/failback-probe-<date>.md:

  P1 does backupBegin (push, incremental since a checkpoint) succeed on a PAUSED domain?
     If not, pause_dr/final_sync swap order (sync while running, then pause) and D-042 records
     the relaxed data-loss bound.
  P2 does that incremental contain the writes made just before the pause? (qemu-img compare of
     the live disk against the incremental chain, plus the incremental grew past an empty overlay)
  P3 can THIS machine open a file under --replica-dir that a host wrote, at the same path?

Set up the --replica-dir mount on the laptop first (Task 12's setup-hosts.sh change, by hand).
Creates only the domain and files named mhci-fb-probe*; cleans them up. Talks to libvirt directly
(like probe_dr.py), through no driver method.

  MINIHCI_REAL_HOSTS=1 uv run python scripts/probe_failback.py \\
      --src qemu+ssh://root@host1/system --replica-dir /srv/minihci/replicas
"""
import argparse
import datetime
import json
import os
import sys
import time
import uuid

try:
    from scripts import benchlib, guestlib, probe_dr
except ImportError:  # run as `python scripts/probe_failback.py`
    import benchlib  # type: ignore[no-redef]
    import guestlib  # type: ignore[no-redef]
    import probe_dr  # type: ignore[no-redef]

NAME = "mhci-fb-probe"
VERIFY_NAME = NAME + "-verify"
TITLES = {
    "P1": "backupBegin (incremental, push) on a paused domain",
    "P2": "a synced guest marker written just before the pause is in the incremental",
    "P3": "laptop opens a host-written file under the replica dir",
}
results: list[dict] = []


def record(q, ok, detail):
    results.append({"q": q, "ok": ok if ok is None else bool(ok), "detail": detail})
    print(f"{q}: SKIPPED {detail}" if ok is None else benchlib.format_probe_line(q, bool(ok), detail), flush=True)


def render_report(rows: list[dict], date: str, replica_dir: str) -> str:
    out = [f"# Failback probe, {date}", "",
           f"Source: `scripts/probe_failback.py`, owner-run on the lab. Replica dir: `{replica_dir}`.", "",
           "| Q | Question | Result | Detail |", "| --- | --- | --- | --- |"]
    for r in rows:
        detail = str(r["detail"]).replace("|", "\\|").replace("\n", " ")
        out.append(f"| {r['q']} | {TITLES.get(r['q'], '')} | {'SKIPPED' if r['ok'] is None else 'PASS' if r['ok'] else 'FAIL'} | {detail} |")
    if any(r["q"] == "P1" and not r["ok"] for r in rows):
        out += ["", "P1 failed: Task 14 swaps the pause_dr/final_sync order and D-042 records the relaxed bound."]
    return "\n".join(out) + "\n"


def write_marker_cmd(marker: str) -> str:
    """Persistent write (CirrOS /tmp is tmpfs); the shell prompt returning after sync means it is on disk."""
    return f"sudo sh -c 'echo {marker} >> /root/marks'; sync"


def marker_present(console_out: str, marker: str) -> bool:
    return marker in (line.strip() for line in console_out.splitlines())


def verify_marker(src, pools, cap, inc, disk, marker) -> bool:
    """Boot a throwaway guest on a fresh overlay of the incremental chain and look for the marker."""
    pools.create_vol(src, disk, cap, backing=inc)
    dom = src.defineXML(probe_dr.domain_xml(VERIFY_NAME, disk))
    dom.create()
    guest = guestlib.GuestConsole(src.getURI(), VERIFY_NAME)
    try:
        return marker_present(guest.run("sudo cat /root/marks"), marker)
    finally:
        guest.close()


def p3(path):
    def open_it():
        with open(path, "rb") as f:
            return f.read(4)

    try:
        magic, waited = benchlib.retry_until(open_it, probe_dr.POOL_SCAN_RETRY_S, probe_dr.POOL_SCAN_INTERVAL_S,
                                             retry_on=(OSError,))
        record("P3", magic == b"QFI\xfb", json.dumps({"path": path, "magic": magic.hex(), "wait_s": round(waited, 1)}))
    except OSError as e:
        record("P3", False, f"open({path}) failed after {probe_dr.POOL_SCAN_RETRY_S} s: {e}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", default="qemu+ssh://root@host1/system", help="host that runs the probe guest")
    ap.add_argument("--replica-dir", default="/srv/minihci/replicas",
                    help="primary replica path: mounted on the hosts and on this machine at the same path")
    ap.add_argument("--disk", default="/var/lib/minihci/vms/mhci-fb-probe.qcow2",
                    help="guest disk to create; deleted at the end")
    ap.add_argument("--image", default="/var/lib/minihci/images/cirros.img", help="qcow2 base image")
    ap.add_argument("--out-dir", default="docs/benchmarks")
    a = ap.parse_args()

    benchlib.require_real_hosts()
    if not os.path.basename(a.disk).startswith(NAME):
        sys.exit(f"--disk must be named {NAME}*: cleanup deletes it.")
    try:
        import libvirt
    except ImportError as e:
        sys.exit(f"libvirt-python missing ({e}); install the extra: uv sync --extra libvirt")
    lv = probe_dr.lv = libvirt
    lv.registerErrorHandler(lambda ctx, err: None, None)
    probe_dr.start_event_loop()

    base = f"{a.replica_dir.rstrip('/')}/{NAME}-{time.strftime('%y%m%d%H%M%S')}"
    full, inc, blank = f"{base}-full.qcow2", f"{base}-inc1.qcow2", f"{base}-blank.qcow2"
    verify_disk = os.path.join(os.path.dirname(a.disk), f"{NAME}-verify-{time.strftime('%y%m%d%H%M%S')}.qcow2")
    top_down = [verify_disk, inc, blank, full, a.disk]
    src, pools = None, probe_dr.Pools()
    try:
        src = lv.open(a.src)
        src.setKeepAlive(5, 3)
        probe_dr.remove_domain(src, NAME)
        probe_dr.remove_domain(src, VERIFY_NAME)
        cap = src.storageVolLookupByPath(a.image).info()[1]
        pools.create_vol(src, a.disk, cap, backing=a.image)
        dom = src.defineXML(probe_dr.domain_xml(NAME, a.disk))
        dom.create()
        guest = guestlib.GuestConsole(a.src, NAME)  # logged in = boot noise is over
        pools.create_vol(src, full, cap)
        pools.create_vol(src, inc, cap, backing=full)
        pools.create_vol(src, blank, cap, backing=full)  # baseline allocation of an empty overlay
        base_alloc = probe_dr.vol_alloc(src, blank)
        if not probe_dr.run_backup(dom, full, "fb1"):
            raise RuntimeError("full backup did not finish")
        p3(full)  # the host just wrote `full`
        marker = uuid.uuid4().hex
        guest.run(write_marker_cmd(marker))  # the prompt returns after sync: the write is on disk
        dom.suspend()  # immediately, no sleep
        guest.close()
        try:
            done = False
            try:
                done = probe_dr.run_backup(dom, inc, "fb2", incremental="fb1")
            except lv.libvirtError as e:
                record("P1", False, f"backupBegin on a paused domain refused: {e}")
            else:
                cps = probe_dr.checkpoint_names(dom)
                grown = probe_dr.vol_alloc(src, inc) - base_alloc
                keys = probe_dr.stats_keys(dom, lv.VIR_DOMAIN_JOB_STATS_COMPLETED
                                           | lv.VIR_DOMAIN_JOB_STATS_KEEP_COMPLETED)
                # JOB_NONE also follows a failed job, so judge by the checkpoint and the data written.
                record("P1", done and "fb2" in cps and grown > 0,
                       json.dumps({"job_none": done, "checkpoints": cps, "incr_alloc_over_empty_bytes": grown,
                                   "completed_keys": keys, "domain_state": dom.state()[0]}))
            if not results[-1]["ok"]:
                record("P2", None, "skipped (P1 failed)")
            else:
                p3(inc)
                rc, out = probe_dr.sh(benchlib.qemu_img_compare_argv(a.src, a.disk, inc))
                found = verify_marker(src, pools, cap, inc, verify_disk, marker)
                record("P2", found, json.dumps({"marker": marker, "found_in_booted_chain": found,
                                                "qemu_img_rc": rc, "qemu_img_out": out[:200],
                                                "qemu_img_identical": benchlib.parse_qemu_img_compare(out)}))
        finally:
            dom.resume()
    except Exception as e:  # noqa: BLE001
        record("SETUP", False, f"{type(e).__name__}: {e}")
    finally:
        if src is not None:
            probe_dr.remove_domain(src, NAME)
            probe_dr.remove_domain(src, VERIFY_NAME)
            for p in top_down:
                probe_dr.remove_vol(src, p)
        pools.release()

    date = datetime.date.today().isoformat()
    os.makedirs(a.out_dir, exist_ok=True)
    path = os.path.join(a.out_dir, f"failback-probe-{date}.md")
    with open(path, "w") as f:
        f.write(render_report(results, date, a.replica_dir))
    print(f"wrote {path}")
    print(json.dumps({"summary": benchlib.summarise_probe(results), "results": results}, indent=1))


if __name__ == "__main__":
    main()
