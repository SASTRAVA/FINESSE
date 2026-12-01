"""Provider OAuth, narrow file scopes, PKCE state, refresh, and token revocation."""
from __future__ import annotations

import base64
import hashlib
import json
import math
import re
import secrets
import time
from dataclasses import dataclass
from urllib.parse import urlencode

import httpx

from ..config import cfg
from ..db.storage import PlatformStorage, storage
from ..security.kms_envelope import TenantEnvelopeStore, tenant_envelope_store

STATE_TTL_SECONDS = 600
GOOGLE_SCOPES = {
    "selected_files": ("https://www.googleapis.com/auth/drive.file",),
    "read_only_all": ("https://www.googleapis.com/auth/drive.readonly",),
}
MICROSOFT_SCOPES = {
    "user_files": ("Files.Read",),
    "all_readonly": ("Files.Read.All",),
}
_ANCILLARY_SCOPES = {"email", "openid", "offline_access", "profile"}
_ALLOWED_SCOPES = {
    "gdrive": set(GOOGLE_SCOPES["selected_files"] + GOOGLE_SCOPES["read_only_all"])
    | _ANCILLARY_SCOPES,
    "sharepoint": set(MICROSOFT_SCOPES["user_files"] + MICROSOFT_SCOPES["all_readonly"])
    | _ANCILLARY_SCOPES,
}


class OAuthConfigurationError(RuntimeError):
    pass


class OAuthProviderError(RuntimeError):
    def __init__(self, message: str, *, error_code: str = "provider_error",
                 requires_reconsent: bool = False):
        super().__init__(message)
        self.error_code = error_code
        self.requires_reconsent = requires_reconsent


def valid_token(value: object) -> bool:
    return (isinstance(value, str) and 0 < len(value) <= 16_384
            and not any(ord(char) < 32 or ord(char) == 127 for char in value))


class ProviderRevocationUnsupported(RuntimeError):
    pass


@dataclass(frozen=True)
class OAuthProvider:
    authorize_url: str
    token_url: str
    client_id: str
    client_secret: str


def _provider_config(provider: str) -> OAuthProvider:
    if provider == "gdrive":
        settings = OAuthProvider(
            authorize_url="https://accounts.google.com/o/oauth2/v2/auth",
            token_url="https://oauth2.googleapis.com/token",
            client_id=cfg.GOOGLE_OAUTH_CLIENT_ID,
            client_secret=cfg.GOOGLE_OAUTH_CLIENT_SECRET,
        )
    elif provider == "sharepoint":
        tenant = cfg.MICROSOFT_OAUTH_TENANT.strip()
        if not tenant or any(char in tenant for char in "/?#"):
            raise OAuthConfigurationError("Microsoft OAuth tenant configuration is invalid")
        base = f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0"
        settings = OAuthProvider(
            authorize_url=f"{base}/authorize",
            token_url=f"{base}/token",
            client_id=cfg.MICROSOFT_OAUTH_CLIENT_ID,
            client_secret=cfg.MICROSOFT_OAUTH_CLIENT_SECRET,
        )
    else:
        raise ValueError("unsupported connector provider")
    if not settings.client_id or not settings.client_secret:
        raise OAuthConfigurationError(f"{provider} OAuth client is not configured")
    return settings


def callback_url() -> str:
    base = cfg.PUBLIC_BASE_URL
    if cfg.ENV == "production" and not base.startswith("https://"):
        raise OAuthConfigurationError("connector OAuth requires HTTPS in production")
    return f"{base}/api/connectors/oauth/callback"


def scopes_for(provider: str, profile: str) -> tuple[str, ...]:
    profiles = GOOGLE_SCOPES if provider == "gdrive" else (
        MICROSOFT_SCOPES if provider == "sharepoint" else {})
    if profile not in profiles:
        raise ValueError("unsupported read-only scope profile")
    return profiles[profile] + (("openid", "email") if provider == "gdrive"
                                 else ("offline_access", "openid", "profile"))


def validate_granted_scopes(provider: str, scopes: list[str] | tuple[str, ...],
                            requested: list[str] | tuple[str, ...] | None = None) -> tuple[str, ...]:
    if provider not in _ALLOWED_SCOPES:
        raise ValueError("unsupported connector provider")
    if not isinstance(scopes, (list, tuple)) or any(
            not isinstance(scope, str) for scope in scopes):
        raise OAuthProviderError(
            "provider returned an invalid scope response",
            error_code="unsupported_scope",
            requires_reconsent=True,
        )
    normalized = {scope.strip().casefold() for scope in scopes if scope.strip()}
    allowed = {scope.casefold() for scope in _ALLOWED_SCOPES[provider]}
    if not normalized or normalized - allowed:
        raise OAuthProviderError(
            "provider granted unsupported scopes; reconnect using read-only access",
            error_code="unsupported_scope",
            requires_reconsent=True,
        )
    provider_scopes = {scope.casefold() for scope in (
        GOOGLE_SCOPES["selected_files"] + GOOGLE_SCOPES["read_only_all"]
        if provider == "gdrive" else
        MICROSOFT_SCOPES["user_files"] + MICROSOFT_SCOPES["all_readonly"]
    )}
    if requested is not None and (
            not isinstance(requested, (list, tuple))
            or any(not isinstance(scope, str) for scope in requested)):
        raise OAuthProviderError(
            "stored requested scopes are invalid",
            error_code="unsupported_scope",
            requires_reconsent=True,
        )
    granted_file_scopes = normalized & provider_scopes
    expected = {
        scope.casefold() for scope in (requested or ())
        if isinstance(scope, str) and scope.casefold() in provider_scopes
    }
    if (not granted_file_scopes
            or (expected and (
                not expected.issubset(normalized)
                or bool(granted_file_scopes - expected)))):
        raise OAuthProviderError(
            "provider did not grant the requested read-only file scope",
            error_code="insufficient_scope",
            requires_reconsent=True,
        )
    return tuple(sorted(normalized))


def _pkce_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def tenant_from_state(state: str) -> str:
    if not isinstance(state, str):
        raise TypeError("OAuth state must be a string")
    try:
        tenant_part, nonce = state.split(".", 1)
        if not re.fullmatch(r"[A-Za-z0-9_-]+", tenant_part):
            raise ValueError("invalid tenant encoding")
        tenant_id = base64.urlsafe_b64decode(
            tenant_part + "=" * (-len(tenant_part) % 4)).decode("utf-8")
    except (AttributeError, UnicodeDecodeError, ValueError) as exc:
        raise ValueError("invalid or expired OAuth state") from exc
    if not tenant_id.strip() or not nonce:
        raise ValueError("invalid or expired OAuth state")
    return tenant_id


def build_authorization_url(provider: str, *, scope_profile: str, state: str,
                            code_challenge: str) -> tuple[str, tuple[str, ...]]:
    settings = _provider_config(provider)
    scopes = scopes_for(provider, scope_profile)
    params = {
        "client_id": settings.client_id,
        "redirect_uri": callback_url(),
        "response_type": "code",
        "scope": " ".join(scopes),
        "state": state,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
    }
    if provider == "gdrive":
        params.update({"access_type": "offline", "prompt": "consent",
                       "include_granted_scopes": "false"})
    return f"{settings.authorize_url}?{urlencode(params)}", scopes


class OAuthProviderClient:
    def __init__(self, client: httpx.AsyncClient | None = None):
        self.client = client

    async def _post(self, url: str, data: dict) -> dict:
        client = self.client or httpx.AsyncClient(timeout=20)
        close = self.client is None
        try:
            response = await client.post(url, data=data)
            try:
                body = response.json()
            except (ValueError, json.JSONDecodeError):
                body = {}
            if not isinstance(body, dict):
                body = {}
            if response.status_code >= 400:
                error = str(body.get("error", "provider_error"))
                requires_reconsent = error in {
                    "invalid_grant", "interaction_required", "consent_required",
                }
                raise OAuthProviderError(
                    "provider rejected the OAuth request",
                    error_code=error,
                    requires_reconsent=requires_reconsent,
                )
            if not body:
                raise OAuthProviderError("provider returned an invalid OAuth response")
            return body
        except httpx.HTTPError as exc:
            raise OAuthProviderError("provider OAuth endpoint is temporarily unavailable",
                                     error_code="provider_unavailable") from exc
        finally:
            if close:
                await client.aclose()

    async def exchange_code(self, provider: str, *, code: str, verifier: str) -> dict:
        settings = _provider_config(provider)
        body = await self._post(settings.token_url, {
            "client_id": settings.client_id,
            "client_secret": settings.client_secret,
            "code": code,
            "code_verifier": verifier,
            "grant_type": "authorization_code",
            "redirect_uri": callback_url(),
        })
        return body

    async def refresh(self, provider: str, refresh_token: str) -> dict:
        settings = _provider_config(provider)
        return await self._post(settings.token_url, {
            "client_id": settings.client_id,
            "client_secret": settings.client_secret,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        })

    async def revoke(self, provider: str, refresh_token: str) -> None:
        if provider != "gdrive":
            raise ProviderRevocationUnsupported(
                "Microsoft delegated grants must be removed by the user or tenant administrator")
        client = self.client or httpx.AsyncClient(timeout=20)
        close = self.client is None
        try:
            response = await client.post(
                "https://oauth2.googleapis.com/revoke",
                data={"token": refresh_token},
            )
            if response.status_code not in {200, 400}:
                raise OAuthProviderError("Google token revocation could not be confirmed",
                                         error_code="revocation_pending")
        except httpx.HTTPError as exc:
            raise OAuthProviderError("Google token revocation endpoint is unavailable",
                                     error_code="revocation_pending") from exc
        finally:
            if close:
                await client.aclose()


class ConnectorOAuthFlow:
    def __init__(self, repository: PlatformStorage = storage,
                 envelopes: TenantEnvelopeStore = tenant_envelope_store,
                 provider_client: OAuthProviderClient | None = None):
        self.repository, self.envelopes = repository, envelopes
        self.provider_client = provider_client or OAuthProviderClient()

    def start(self, *, provider: str, tenant_id: str, actor_sub: str,
              connector_id: str, scope_profile: str, default_lane: str,
              sensitivity: str = "internal", provider_options: dict | None = None) -> dict:
        if (provider not in {"gdrive", "sharepoint"} or not tenant_id.strip()
                or not actor_sub.strip()
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", connector_id)):
            raise ValueError("provider, tenant, actor, and connector are required")
        options = provider_options or {}
        if (set(options) - {"drive_id"}
                or any(not isinstance(value, str) or not value or len(value) > 256
                       for value in options.values())
                or (options.get("drive_id")
                    and not re.fullmatch(r"[A-Za-z0-9!_-]{1,256}",
                                         options["drive_id"]))):
            raise ValueError("invalid provider options")
        verifier = secrets.token_urlsafe(64)
        tenant_component = base64.urlsafe_b64encode(
            tenant_id.encode("utf-8")).rstrip(b"=").decode("ascii")
        tenant_state = f"{tenant_component}.{secrets.token_urlsafe(32)}"
        state_id = hashlib.sha256(tenant_state.encode("utf-8")).hexdigest()
        auth_url, scopes = build_authorization_url(
            provider, scope_profile=scope_profile, state=tenant_state,
            code_challenge=_pkce_challenge(verifier),
        )
        envelope = self.envelopes.encrypt(
            tenant_id, "connector_oauth_states", state_id, verifier)
        self.repository.put("connector_oauth_states", tenant_id, state_id, {
            "status": "ISSUED",
            "provider": provider,
            "connector_id": connector_id,
            "actor_sub": actor_sub,
            "scope_profile": scope_profile,
            "requested_scopes": list(scopes),
            "default_lane": default_lane,
            "sensitivity": sensitivity,
            "provider_options": options,
            "code_verifier_envelope": envelope,
            "expires_at": time.time() + STATE_TTL_SECONDS,
        })
        return {"authorization_url": auth_url, "state": tenant_state}

    def reject(self, state: str) -> None:
        tenant_id = tenant_from_state(state)
        state_id = hashlib.sha256(state.encode("utf-8")).hexdigest()
        pending = self.repository.get("connector_oauth_states", tenant_id, state_id)
        if (not pending or pending.get("status") != "ISSUED"
                or pending.get("expires_at", 0) <= time.time()):
            raise ValueError("invalid or expired OAuth state")
        if not self.repository.consume_once(
                "connector_oauth_states", tenant_id, state_id,
                {"status": "ISSUED", "provider": pending.get("provider"),
                 "actor_sub": pending.get("actor_sub")}):
            raise ValueError("OAuth state has already been used or expired")
        pending.pop("code_verifier_envelope", None)
        pending.update({"status": "DENIED", "provider_error": "authorization_denied",
                        "consumed_at": time.time()})
        self.repository.put("connector_oauth_states", tenant_id, state_id, pending)

    async def complete(self, *, state: str, code: str) -> dict:
        tenant_id = tenant_from_state(state)
        state_id = hashlib.sha256(state.encode("utf-8")).hexdigest()
        pending = self.repository.get("connector_oauth_states", tenant_id, state_id)
        if (not pending or pending.get("status") != "ISSUED"
                or pending.get("expires_at", 0) <= time.time()):
            raise ValueError("invalid or expired OAuth state")
        if not self.repository.consume_once(
                "connector_oauth_states", tenant_id, state_id,
                {"status": "ISSUED", "provider": pending.get("provider"),
                 "actor_sub": pending.get("actor_sub")}):
            raise ValueError("OAuth state has already been used or expired")
        verifier = self.envelopes.decrypt(
            tenant_id, "connector_oauth_states", state_id,
            pending["code_verifier_envelope"]).decode("ascii")
        pending.pop("code_verifier_envelope", None)
        pending.update({"status": "EXCHANGING", "exchange_started_at": time.time()})
        self.repository.put("connector_oauth_states", tenant_id, state_id, pending)
        token_data = await self.provider_client.exchange_code(
            pending["provider"], code=code, verifier=verifier)
        if not isinstance(token_data, dict):
            raise OAuthProviderError("provider returned an invalid token response")
        returned_scopes = str(token_data.get("scope", "")).split()
        scopes = validate_granted_scopes(
            pending["provider"], returned_scopes, pending["requested_scopes"])
        access_token = token_data.get("access_token")
        refresh_token = token_data.get("refresh_token")
        expires_in = token_data.get("expires_in")
        if (not valid_token(access_token) or not valid_token(refresh_token)
                or isinstance(expires_in, bool) or not isinstance(expires_in, (int, float))
                or not math.isfinite(expires_in) or expires_in <= 0
                or expires_in > 365 * 24 * 60 * 60):
            raise OAuthProviderError(
                "provider did not return a renewable token; consent again with offline access",
                error_code="refresh_token_missing",
                requires_reconsent=True,
            )
        from .delta_sync import CONNECTOR_TYPES

        connector = CONNECTOR_TYPES[pending["provider"]](
            repository=self.repository, envelope_store=self.envelopes)
        connector.configure(
            tenant_id, pending["connector_id"],
            access_token=access_token,
            refresh_token=refresh_token,
            expires_at=time.time() + float(expires_in),
            granted_scopes=scopes,
            default_lane=pending["default_lane"],
            sensitivity=pending["sensitivity"],
            provider_options=pending["provider_options"],
        )
        configured = self.repository.get(
            "connector_sync_states", tenant_id, pending["connector_id"])
        configured["configured_by"] = pending["actor_sub"]
        self.repository.put(
            "connector_sync_states", tenant_id, pending["connector_id"], configured)
        from .sync_worker import connector_sync_scheduler
        connector_sync_scheduler.schedule(
            tenant_id, pending["connector_id"], pending["provider"])
        pending.update({"status": "COMPLETED", "completed_at": time.time()})
        self.repository.put("connector_oauth_states", tenant_id, state_id, pending)
        return {"connected": True, "tenant_id": tenant_id,
                "provider": pending["provider"],
                "connector_id": pending["connector_id"], "scopes": list(scopes)}
