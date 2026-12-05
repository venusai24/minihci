"""Pure replica chain, retention and RPO rules (D-034, D-035, D-036).

No DB, driver or I/O imports: everything here is a function of its arguments.
"""

import itertools
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

RPO_SLACK_S = 30
RPO_WINDOW = timedelta(hours=24)


@dataclass(frozen=True)
class ReplicaInfo:
    id: int
    chain_id: int
    seq: int
    dr_path: str
    checkpoint: str
    snapshot_time: datetime
    finished_at: datetime


@dataclass(frozen=True)
class NextReplica:
    mode: Literal["full", "incremental"]
    since: str | None
    backing: str | None
    chain_id: int | None
    seq: int
    # Why it is full: "first" | "checkpoint_missing" | "backing_missing" |
    # "incremental_failed" | "chain_full"; None for incremental.
    reason: str | None


@dataclass(frozen=True)
class RpoStatus:
    last_snapshot_at: datetime | None
    lag_s: float | None
    achieved_rpo_s: float | None
    target_s: int
    within_target: bool


def _by_age(replicas: list[ReplicaInfo]) -> list[ReplicaInfo]:
    """Oldest first; ties broken by id so ordering is deterministic."""
    return sorted(replicas, key=lambda r: (r.snapshot_time, r.id))


def _full(reason: str) -> NextReplica:
    return NextReplica(mode="full", since=None, backing=None, chain_id=None, seq=0, reason=reason)


def next_replica(
    succeeded: list[ReplicaInfo],
    retention: int,
    host_checkpoints: list[str],
    last_file_present: bool,
    last_attempt_failed_incremental: bool = False,
) -> NextReplica:
    """last_attempt_failed_incremental: the VM's newest replica attempt was an incremental that failed. libvirt can
    list a checkpoint whose qcow2 bitmap was never persisted (qemu killed), and then every incremental from it fails
    the same way, so the next attempt starts a new chain instead of wedging."""
    if not succeeded:
        return _full("first")
    last = _by_age(succeeded)[-1]
    if last.checkpoint not in host_checkpoints:
        return _full("checkpoint_missing")
    if not last_file_present:
        return _full("backing_missing")
    if last_attempt_failed_incremental:
        return _full("incremental_failed")
    if last.seq + 1 >= retention:
        return _full("chain_full")
    return NextReplica(
        mode="incremental",
        since=last.checkpoint,
        backing=last.dr_path,
        chain_id=last.chain_id,
        seq=last.seq + 1,
        reason=None,
    )


def prune_ids(succeeded: list[ReplicaInfo], retention: int, pinned: frozenset[int] = frozenset()) -> list[int]:
    """Ids safe to delete: keep the newest `retention`, the pinned ids (D-043), plus their backing chains.

    Callers pass replicas of one dest_site only. Returned grouped by chain, highest seq first, so children go
    before parents.
    """
    retention = max(retention, 1)
    kept = _by_age(succeeded)[::-1][:retention] + [r for r in succeeded if r.id in pinned]
    keep: set[int] = {r.id for r in kept}
    for k in kept:
        for r in succeeded:
            if r.chain_id == k.chain_id and r.seq < k.seq:
                keep.add(r.id)
    doomed = [r for r in succeeded if r.id not in keep]
    doomed.sort(key=lambda r: (r.chain_id, -r.seq, r.id))
    return [r.id for r in doomed]


def rpo_status(history: list[ReplicaInfo], interval_s: int, now: datetime) -> RpoStatus:
    """history = succeeded and pruned replicas inside RPO_WINDOW."""
    target = interval_s + RPO_SLACK_S
    if not history:
        return RpoStatus(None, None, None, target, False)
    ordered = _by_age(history)
    newest = ordered[-1]
    lag = (now - newest.snapshot_time).total_seconds()
    achieved: float | None = None
    if len(ordered) >= 2:
        achieved = max((b.finished_at - a.snapshot_time).total_seconds() for a, b in itertools.pairwise(ordered))
    return RpoStatus(
        last_snapshot_at=newest.snapshot_time,
        lag_s=lag,
        achieved_rpo_s=achieved,
        target_s=target,
        within_target=max(achieved or 0, lag) <= target,
    )
