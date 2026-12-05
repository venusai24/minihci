"""Outage identity and power-fence lookup (M7). The outage key is what ties a fence to one host failure."""

from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from minihci.config import Settings
from minihci.models import Host, HostFence


def outage_key(host: Host, settings: Settings, now: datetime) -> datetime:
    """The `failed_at` of this outage: the last good heartbeat, or `now - heartbeat_dead_after_s` if there was none."""
    if host.last_heartbeat:
        return host.last_heartbeat.replace(tzinfo=UTC)
    return now - timedelta(seconds=settings.heartbeat_dead_after_s)


def power_fence_ok(session: Session, host: Host, settings: Settings, now: datetime) -> bool:
    return (
        session.scalars(
            select(HostFence.id).where(
                HostFence.host_id == host.id,
                HostFence.status == "succeeded",
                HostFence.failed_at == outage_key(host, settings, now),
            )
        ).first()
        is not None
    )
