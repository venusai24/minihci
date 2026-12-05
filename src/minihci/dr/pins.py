"""Replicas a VM is running on must never be pruned (D-043)."""

from sqlalchemy import select
from sqlalchemy.orm import Session

from minihci.models import DrFailback, DrFailover, Vm


def pinned_replica_ids(session: Session, vm_id: int) -> frozenset[int]:
    """replica_id of every failover/failback of this VM whose disk_path is the VM's current disk."""
    disk = session.scalar(select(Vm.disk_path).where(Vm.id == vm_id))
    ids: set[int | None] = set()
    for m in (DrFailover, DrFailback):
        ids.update(session.scalars(select(m.replica_id).where(m.vm_id == vm_id, m.disk_path == disk)))
    return frozenset(i for i in ids if i is not None)
