"""Tenant-admin controls for worker-failure alert delivery."""
from __future__ import annotations

import asyncio
from collections.abc import Callable

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from ..audit.pg_audit import audit_log
from ..auth.rbac import role_of
from ..config import cfg
from ..db.storage import PlatformStorage, storage
from .failure_alerts import FailureAlertService, failure_alerts


class FailureAlertConfigIn(BaseModel):
    endpoint_url: str = Field(min_length=1, max_length=2048)
    signing_secret: str = Field(min_length=32, max_length=512)


def create_router(current_user: Callable, repository: PlatformStorage = storage,
                  service: FailureAlertService | None = None) -> APIRouter:
    router = APIRouter(prefix="/api/alerts", tags=["alerts"])
    alerts = service or (failure_alerts if repository is storage
                         else FailureAlertService(repository))

    def principal(user: dict) -> tuple[str, str]:
        tenant_id, actor = user.get("tenant_id"), user.get("sub")
        if not isinstance(tenant_id, str) or not tenant_id.strip() \
                or not isinstance(actor, str) or not actor.strip():
            raise HTTPException(401, "authenticated tenant context is required")
        if role_of(user.get("role", "")).tier < 3:
            raise HTTPException(403, "tenant administrator access is required")
        return tenant_id, actor

    async def audit(tenant_id: str, actor: str, event: str) -> None:
        await asyncio.to_thread(audit_log.append, tenant_id, {
            "event": event, "actor": actor,
        })

    @router.get("/worker-failures")
    async def alert_status(user: dict = Depends(current_user)):  # noqa: B008
        tenant_id, _ = principal(user)
        return {"enabled": alerts.configured(tenant_id)}

    @router.put("/worker-failures")
    async def configure_alerts(body: FailureAlertConfigIn,
                               user: dict = Depends(current_user)):  # noqa: B008
        tenant_id, actor = principal(user)
        if cfg.IS_VERCEL or cfg.DEPLOYMENT_MODE == "portable_ssd":
            raise HTTPException(503, "worker alert delivery is unavailable in this deployment")
        try:
            await asyncio.to_thread(
                alerts.configure, tenant_id, body.endpoint_url, body.signing_secret, actor)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(503, "alert configuration could not be stored securely") from exc
        await audit(tenant_id, actor, "worker_failure_alert.configured")
        return {"enabled": True}

    @router.delete("/worker-failures")
    async def disable_alerts(user: dict = Depends(current_user)):  # noqa: B008
        tenant_id, actor = principal(user)
        await asyncio.to_thread(alerts.disable, tenant_id)
        await audit(tenant_id, actor, "worker_failure_alert.disabled")
        return {"enabled": False}

    return router
