"""Authenticated tenant-scoped OAuth and connector lifecycle API."""
from __future__ import annotations

import asyncio
import hashlib
import time
from collections.abc import Callable
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from ..audit.pg_audit import audit_log
from ..auth.rbac import role_of
from ..db.storage import PlatformStorage, storage
from .delta_sync import (
    CONNECTOR_TYPES,
    ConnectorDisabled,
    ConnectorSyncError,
    ReauthorizationRequired,
)
from .lifecycle import ConnectorLifecycle, connector_lifecycle
from .oauth import (
    ConnectorOAuthFlow,
    OAuthConfigurationError,
    OAuthProviderError,
    tenant_from_state,
)


class OAuthStartRequest(BaseModel):
    provider: Literal["gdrive", "sharepoint"]
    connector_id: str = Field(min_length=1, max_length=128,
                              pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
    scope_profile: str = Field(min_length=1, max_length=32)
    drive_id: str | None = Field(default=None, max_length=256)


def create_router(current_user: Callable, repository: PlatformStorage = storage,
                  oauth_flow: ConnectorOAuthFlow | None = None,
                  lifecycle: ConnectorLifecycle = connector_lifecycle) -> APIRouter:
    router = APIRouter(prefix="/api/connectors", tags=["connectors"])
    flow = oauth_flow or ConnectorOAuthFlow(repository=repository)

    def principal(user: dict) -> tuple[str, str]:
        tenant_id, actor = user.get("tenant_id"), user.get("sub")
        if not isinstance(tenant_id, str) or not tenant_id.strip() \
                or not isinstance(actor, str) or not actor.strip():
            raise HTTPException(401, "authenticated tenant context is required")
        return tenant_id, actor

    def authorize_connector(user: dict, record: dict) -> None:
        _, actor = principal(user)
        if (record.get("configured_by") != actor
                and role_of(user.get("role", "")).tier < 3):
            raise HTTPException(403, "connector owner or tenant administrator required")

    async def audit(tenant_id: str, actor: str, event: str,
                    connector_id: str, provider: str) -> None:
        await asyncio.to_thread(audit_log.append, tenant_id, {
            "event": event, "actor": actor, "connector_id": connector_id,
            "provider": provider,
        })

    @router.post("/oauth/start")
    async def oauth_start(body: OAuthStartRequest,
                          user: dict = Depends(current_user)):  # noqa: B008
        tenant_id, actor = principal(user)
        options = {"drive_id": body.drive_id} if body.drive_id else {}
        try:
            await audit(tenant_id, actor, "connector.oauth.started",
                        body.connector_id, body.provider)
            result = flow.start(
                provider=body.provider, tenant_id=tenant_id, actor_sub=actor,
                connector_id=body.connector_id, scope_profile=body.scope_profile,
                default_lane=role_of(user.get("role", "")).lane,
                provider_options=options,
            )
            return result
        except OAuthConfigurationError as exc:
            raise HTTPException(503, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @router.get("/oauth/callback")
    async def oauth_callback(state: str = Query(min_length=1, max_length=2048),
                             code: str | None = Query(default=None, max_length=4096),
                             error: str | None = Query(default=None, max_length=256)):
        tenant_id, actor, connector_id, provider = callback_context(repository, state)
        await audit(tenant_id, actor, "connector.oauth.callback_received",
                    connector_id, provider)
        if error:
            try:
                flow.reject(state)
            except ValueError as exc:
                raise HTTPException(400, "invalid or expired OAuth state") from exc
            raise HTTPException(400, "provider authorization was not completed")
        if not code:
            raise HTTPException(400, "OAuth authorization code is required")
        try:
            result = await flow.complete(state=state, code=code)
            return result
        except OAuthConfigurationError as exc:
            raise HTTPException(503, str(exc)) from exc
        except OAuthProviderError as exc:
            raise HTTPException(
                409 if exc.requires_reconsent else 502,
                {"detail": str(exc), "error_code": exc.error_code,
                 "requires_reconsent": exc.requires_reconsent},
            ) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @router.get("")
    async def list_connectors(user: dict = Depends(current_user)):  # noqa: B008
        tenant_id, _ = principal(user)
        result = []
        after = ""
        while True:
            page = repository.list_items_page(
                "connector_sync_states", tenant_id, after_record_id=after)
            if not page:
                break
            for connector_id, record in page:
                after = connector_id
                result.append({key: record.get(key) for key in (
                    "connector_id", "provider", "status", "scopes", "last_sync_at",
                    "last_sync_error", "last_sync_skipped_count", "configured_by", "default_lane",
                    "default_sensitivity", "provider_revocation",
                )})
            if len(page) < 500:
                break
        return {"connectors": result}

    @router.post("/{provider}/{connector_id}/sync")
    async def sync_connector(provider: str, connector_id: str,
                             user: dict = Depends(current_user)):  # noqa: B008
        tenant_id, actor = principal(user)
        record = repository.get("connector_sync_states", tenant_id, connector_id)
        connector_type = CONNECTOR_TYPES.get(provider)
        if not record or record.get("provider") != provider or not connector_type:
            raise HTTPException(404, "connector not found")
        authorize_connector(user, record)
        try:
            from .sync_worker import connector_sync_scheduler
            await audit(tenant_id, actor, "connector.sync.started",
                        connector_id, provider)
            async with connector_sync_scheduler.operation_lock(tenant_id, connector_id):
                result = await connector_type(repository=repository).sync(
                    tenant_id, connector_id)
            await audit(tenant_id, actor, "connector.sync.completed",
                        connector_id, provider)
            return result
        except ReauthorizationRequired as exc:
            raise HTTPException(409, {
                "detail": str(exc), "status": "REAUTH_REQUIRED",
            }) from exc
        except ConnectorDisabled as exc:
            raise HTTPException(409, str(exc)) from exc
        except ConnectorSyncError as exc:
            raise HTTPException(502, str(exc)) from exc

    @router.delete("/{provider}/{connector_id}")
    async def revoke_connector(provider: str, connector_id: str,
                               user: dict = Depends(current_user)):  # noqa: B008
        tenant_id, actor = principal(user)
        record = repository.get("connector_sync_states", tenant_id, connector_id)
        if not record or record.get("provider") != provider:
            raise HTTPException(404, "connector not found")
        authorize_connector(user, record)
        await audit(tenant_id, actor, "connector.revocation.started",
                    connector_id, provider)
        result = await lifecycle.revoke(tenant_id, provider, connector_id)
        await audit(tenant_id, actor, "connector.revoked", connector_id, provider)
        return result

    return router


def callback_context(repository: PlatformStorage, state: str
                     ) -> tuple[str, str, str, str]:
    try:
        tenant_id = tenant_from_state(state)
    except ValueError as exc:
        raise HTTPException(400, "invalid or expired OAuth state") from exc
    state_id = hashlib.sha256(state.encode("utf-8")).hexdigest()
    pending = repository.get("connector_oauth_states", tenant_id, state_id)
    if (not pending or pending.get("status") != "ISSUED"
            or pending.get("expires_at", 0) <= time.time()):
        raise HTTPException(400, "invalid or expired OAuth state")
    return (tenant_id, pending["actor_sub"], pending["connector_id"],
            pending["provider"])
