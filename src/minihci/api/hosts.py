import logging
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from minihci.api.deps import get_session
from minihci.api.dr import _ts
from minihci.api.idempotency import fingerprint, run_idempotent
from minihci.ha.fencing import outage_key
from minihci.models import Host, HostFence, Vm
from minihci.tasks.engine import enqueue

log = logging.getLogger("minihci.api")
router = APIRouter()


class PowerIn(BaseModel):
    power_uri: str | None = Field(default=None, min_length=1)
    power_id: str | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def _both_or_neither(self):
        if (self.power_uri is None) != (self.power_id is None):
            raise ValueError("power_uri and power_id must be set together")
        return self


class HostIn(PowerIn):
    name: str = Field(min_length=1, max_length=63)
    libvirt_uri: str = Field(min_length=1)
    site: Literal["primary", "dr"] = "primary"


def _power_taken(s: Session, body: PowerIn, host_id: int | None = None) -> bool:
    if body.power_uri is None:
        return False
    q = select(Host.id).where(
        Host.status != "removed", Host.power_uri == body.power_uri, Host.power_id == body.power_id
    )
    if host_id is not None:
        q = q.where(Host.id != host_id)
    return s.scalars(q).first() is not None


@router.post("/hosts", status_code=202)
def register_host(
    body: HostIn,
    request: Request,
    idempotency_key: Annotated[str | None, Header()] = None,
) -> JSONResponse:
    def create(s: Session):
        taken = s.scalars(
            select(Host).where(
                Host.status != "removed", or_(Host.name == body.name, Host.libvirt_uri == body.libvirt_uri)
            )
        ).first()
        if taken is not None:
            raise HTTPException(409, "host name or libvirt_uri already registered")
        if _power_taken(s, body):
            raise HTTPException(409, "power endpoint already registered")
        host = Host(
            name=body.name,
            libvirt_uri=body.libvirt_uri,
            site=body.site,
            power_uri=body.power_uri,
            power_id=body.power_id,
            status="registering",
        )
        s.add(host)
        s.flush()
        return enqueue(s, "host.register", host.id, {})

    task, created = run_idempotent(
        request.app.state.session_factory, idempotency_key, fingerprint(body.model_dump()), create
    )
    headers = {"Location": f"/tasks/{task.id}"}
    if not created:
        headers["Idempotent-Replayed"] = "true"
    log.info("task_enqueued", extra={"fields": {"task_id": task.id}})
    return JSONResponse({"task_id": task.id, "target_id": task.target_id}, status_code=202, headers=headers)


@router.put("/hosts/{host_id}/power", status_code=202)
def put_power(
    host_id: int,
    body: PowerIn,
    request: Request,
    idempotency_key: Annotated[str | None, Header()] = None,
) -> JSONResponse:
    def create(s: Session):
        host = s.scalars(select(Host).where(Host.id == host_id).with_for_update()).first()
        if host is None or host.status == "removed":
            raise HTTPException(404, "host not found")
        if _power_taken(s, body, host_id):
            raise HTTPException(409, "power endpoint already registered")
        return enqueue(s, "host.power_set", host_id, body.model_dump())

    task, created = run_idempotent(
        request.app.state.session_factory,
        idempotency_key,
        fingerprint({"op": "host.power_set", "host_id": host_id, **body.model_dump()}),
        create,
    )
    headers = {"Location": f"/tasks/{task.id}"}
    if not created:
        headers["Idempotent-Replayed"] = "true"
    log.info("task_enqueued", extra={"fields": {"task_id": task.id}})
    return JSONResponse({"task_id": task.id, "target_id": task.target_id}, status_code=202, headers=headers)


@router.post("/hosts/{host_id}/fence/confirm", status_code=202)
def confirm_fence(
    host_id: int,
    request: Request,
    idempotency_key: Annotated[str | None, Header()] = None,
) -> JSONResponse:
    """Operator attests a dead power host is off (e.g. BMC unreachable); records a manual fence, no BMC call."""

    def create(s: Session):
        host = s.scalars(select(Host).where(Host.id == host_id).with_for_update()).first()
        if host is None or host.status == "removed":
            raise HTTPException(404, "host not found")
        if host.status != "dead" or host.power_uri is None:
            raise HTTPException(409, "host must be dead and have a power endpoint")
        key = outage_key(host, request.app.state.settings, datetime.now(UTC)).isoformat()
        return enqueue(s, "host.fence", host_id, {"failed_at": key, "manual": True})

    task, created = run_idempotent(
        request.app.state.session_factory,
        idempotency_key,
        fingerprint({"op": "host.fence_confirm", "host_id": host_id}),
        create,
    )
    headers = {"Location": f"/tasks/{task.id}"}
    if not created:
        headers["Idempotent-Replayed"] = "true"
    log.info("task_enqueued", extra={"fields": {"task_id": task.id}})
    return JSONResponse({"task_id": task.id, "target_id": task.target_id}, status_code=202, headers=headers)


@router.delete("/hosts/{host_id}", status_code=202)
def remove_host(
    host_id: int,
    request: Request,
    idempotency_key: Annotated[str | None, Header()] = None,
) -> JSONResponse:
    def create(s: Session):
        # FOR UPDATE serializes with VM creation, which takes a shared row lock on the host.
        host = s.scalars(select(Host).where(Host.id == host_id).with_for_update()).first()
        if host is None or host.status == "removed":
            raise HTTPException(404, "host not found")
        if host.status in ("registering", "removing"):
            raise HTTPException(409, f"host is busy (status={host.status})")
        names = list(
            s.scalars(select(Vm.name).where(Vm.host_id == host_id, Vm.desired_state != "absent").order_by(Vm.name))
        )
        if names:
            raise HTTPException(409, f"host has {len(names)} VM(s): {', '.join(names)}")
        prev = host.status
        host.status = "removing"
        return enqueue(s, "host.remove", host.id, {"prev_status": prev})

    task, created = run_idempotent(
        request.app.state.session_factory,
        idempotency_key,
        fingerprint({"op": "host.remove", "host_id": host_id}),
        create,
    )
    headers = {"Location": f"/tasks/{task.id}"}
    if not created:
        headers["Idempotent-Replayed"] = "true"
    log.info("task_enqueued", extra={"fields": {"task_id": task.id}})
    return JSONResponse({"task_id": task.id, "target_id": task.target_id}, status_code=202, headers=headers)


@router.get("/hosts")
def list_hosts(session: Session = Depends(get_session)) -> list[dict[str, Any]]:
    out = []
    for h in session.scalars(select(Host).where(Host.status != "removed").order_by(Host.id)):
        f = session.scalars(select(HostFence).where(HostFence.host_id == h.id).order_by(HostFence.id.desc())).first()
        out.append(
            {
                "id": h.id,
                "name": h.name,
                "libvirt_uri": h.libvirt_uri,
                "status": h.status,
                "site": h.site,
                "cpu_total": h.cpu_total,
                "mem_total_mb": h.mem_total_mb,
                "fencing": "power" if h.power_uri is not None else "lease",
                "fence": None
                if f is None
                else {"status": f.status, "method": f.method, "fenced_at": _ts(f.fenced_at), "fence_ms": f.fence_ms},
            }
        )
    return out


@router.get("/hosts/{host_id}/health")
def host_health(host_id: int, session: Session = Depends(get_session)) -> dict[str, Any]:
    h = session.get(Host, host_id)
    if h is None or h.status == "removed":
        raise HTTPException(404, "host not found")
    beat = h.last_heartbeat  # naive-UTC column
    return {
        "host_id": h.id,
        "status": h.status,
        "last_heartbeat": beat.strftime("%Y-%m-%dT%H:%M:%S.%fZ").replace(".000000Z", "Z") if beat else None,
        "missed_heartbeats": h.missed_heartbeats,
    }
