from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from minihci.models import Host
from minihci.tasks.executor import Step, StepContext, TaskType
from minihci.tasks.registry import register


def apply(ctx: StepContext) -> None:
    """Write the power endpoint (idempotent: same values on re-run; both null clears)."""
    uri, pid = ctx.params["power_uri"], ctx.params["power_id"]
    try:
        with ctx.session_factory() as s, s.begin():
            s.execute(update(Host).where(Host.id == ctx.target_id).values(power_uri=uri, power_id=pid))
    except IntegrityError as e:  # lost a race with another host taking the pair (uq_hosts_power)
        with ctx.session_factory() as s:
            other = s.scalars(
                select(Host.id).where(Host.status != "removed", Host.power_uri == uri, Host.power_id == pid)
            ).first()
        raise RuntimeError(f"power endpoint already used by host {other}") from e


HOST_POWER_SET = register(TaskType(name="host.power_set", target_kind="host", steps=[Step("apply", apply)]))
