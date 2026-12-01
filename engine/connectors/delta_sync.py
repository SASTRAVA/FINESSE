"""Opt-in Google Drive and Microsoft Graph delta sync adapters."""
from __future__ import annotations

import asyncio
import json
import math
import re
import tempfile
import time
from pathlib import Path
from urllib.parse import quote, urlparse

import httpx

from ..config import cfg
from ..db.storage import PlatformStorage, storage
from ..rag.doc_lifecycle import DocumentLifecycle, document_lifecycle
from ..rag.ingest import _read_any, ingest_text
from ..rag.upload_validator import validate_upload
from ..security.kms_envelope import TenantEnvelopeStore, tenant_envelope_store
from .oauth import OAuthProviderClient, OAuthProviderError, validate_granted_scopes

MAX_CONNECTOR_DOCUMENT_BYTES = 8 * 1024 * 1024
GRAPH_ORIGIN = "https://graph.microsoft.com"
CONNECTOR_TYPES: dict[str, type[EnterpriseConnector]] = {}


class ConnectorDisabled(RuntimeError):
    pass


class ConnectorSyncError(RuntimeError):
    pass


class ConnectorFileRejected(ConnectorSyncError):
    pass


class ReauthorizationRequired(ConnectorSyncError):
    pass


class ConnectorAccessError(ConnectorSyncError):
    pass


def _citation_source_metadata(provider: str, external_id: str,
                              url: object, last_modified: object) -> dict:
    if not external_id or len(external_id) > 512:
        raise ConnectorSyncError("provider returned an invalid file ID")
    safe_url = None
    if isinstance(url, str) and len(url) <= 2048:
        try:
            parsed = urlparse(url)
            allowed_host = (
                parsed.hostname == "drive.google.com" if provider == "gdrive" else
                bool(parsed.hostname and (
                    parsed.hostname.endswith(".sharepoint.com")
                    or parsed.hostname in {"onedrive.live.com", "1drv.ms"}))
            )
            if (parsed.scheme == "https" and allowed_host and not parsed.username
                    and not parsed.password and parsed.port in {None, 443}
                    and not parsed.query and not parsed.fragment):
                safe_url = url
        except ValueError:
            pass
    modified = last_modified if isinstance(last_modified, str) else None
    if modified and len(modified) > 128:
        modified = None
    return {"external_file_id": external_id, "external_url": safe_url,
            "last_modified": modified}


class EnterpriseConnector:
    provider = ""
    source_type = ""

    def __init__(self, repository: PlatformStorage = storage,
                 envelope_store: TenantEnvelopeStore = tenant_envelope_store,
                 lifecycle: DocumentLifecycle = document_lifecycle,
                 client: httpx.AsyncClient | None = None):
        self.repository, self.envelopes = repository, envelope_store
        self.lifecycle, self.client = lifecycle, client

    def configure(self, tenant_id: str, connector_id: str, *, access_token: str,
                  refresh_token: str, expires_at: float, granted_scopes: tuple[str, ...],
                  default_lane: str, sensitivity: str = "internal",
                  provider_options: dict | None = None) -> None:
        if (not isinstance(tenant_id, str) or not tenant_id.strip()
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}",
                                               connector_id)
                or not self._valid_token(access_token)
                or not self._valid_token(refresh_token)):
            raise ValueError("tenant, connector ID, and renewable OAuth tokens are required")
        if (isinstance(expires_at, bool) or not isinstance(expires_at, (int, float))
                or not math.isfinite(expires_at) or expires_at <= time.time()):
            raise ValueError("OAuth access token must not already be expired")
        scopes = validate_granted_scopes(self.provider, granted_scopes)
        if default_lane not in {"coding", "prompt", "marketing", "bizdev", "exec",
                                "general", "security"}:
            raise ValueError("connector lane must be a recognized FINESSE lane")
        if sensitivity not in {"public", "internal", "confidential", "restricted"}:
            raise ValueError("unsupported connector sensitivity")
        options = provider_options or {}
        if (set(options) - {"drive_id"}
                or any(not isinstance(value, str) or not value or len(value) > 256
                       for value in options.values())):
            raise ValueError("only bounded, non-secret drive_id connector options are accepted")
        if options.get("drive_id") and not re.fullmatch(
                r"[A-Za-z0-9!_-]{1,256}", options["drive_id"]):
            raise ValueError("drive_id must be a valid provider identifier")
        credentials = json.dumps({
            "access_token": access_token,
            "refresh_token": refresh_token,
        }, separators=(",", ":"))
        token_envelope = self.envelopes.encrypt(
            tenant_id, "connector_sync_states", connector_id, credentials)
        self.repository.put("connector_sync_states", tenant_id, connector_id, {
            "connector_id": connector_id, "provider": self.provider,
            "token_envelope": token_envelope, "delta_cursor": None,
            "default_lane": default_lane, "default_sensitivity": sensitivity,
            "options": options, "scopes": list(scopes), "token_expires_at": expires_at,
            "status": "ACTIVE", "last_sync_at": None, "last_sync_error": None,
            "configured_at": time.time(),
        })

    @staticmethod
    def _valid_token(token: object) -> bool:
        return (isinstance(token, str) and 0 < len(token) <= 16_384
                and not any(ord(char) < 32 or ord(char) == 127 for char in token))

    def _state(self, tenant_id: str, connector_id: str) -> tuple[dict, dict]:
        if cfg.DEPLOYMENT_MODE == "portable_ssd":
            raise ConnectorDisabled("cloud connectors are disabled in portable SSD mode")
        state = self.repository.get("connector_sync_states", tenant_id, connector_id)
        if not state or state.get("provider") != self.provider:
            raise ConnectorDisabled("connector is not configured and active")
        if state.get("status") == "REAUTH_REQUIRED":
            raise ReauthorizationRequired("connector requires user re-consent")
        if state.get("status") != "ACTIVE":
            raise ConnectorDisabled("connector is not configured and active")
        try:
            state["scopes"] = list(validate_granted_scopes(self.provider, state.get("scopes", [])))
            credentials = json.loads(self.envelopes.decrypt(
                tenant_id, "connector_sync_states", connector_id,
                state["token_envelope"]).decode("utf-8"))
        except (KeyError, ValueError, TypeError, json.JSONDecodeError,
                OAuthProviderError) as exc:
            self._require_reauthorization(tenant_id, connector_id, state, "credential_invalid")
            raise ReauthorizationRequired("connector credentials require user re-consent") from exc
        if (not isinstance(credentials, dict) or not credentials.get("access_token")
                or not credentials.get("refresh_token")):
            self._require_reauthorization(tenant_id, connector_id, state, "credential_invalid")
            raise ReauthorizationRequired("connector credentials require user re-consent")
        return state, credentials

    def _require_reauthorization(self, tenant_id: str, connector_id: str,
                                 state: dict, reason: str) -> None:
        state.update({"status": "REAUTH_REQUIRED", "last_sync_error": reason,
                      "reauth_required_at": time.time()})
        self.repository.put("connector_sync_states", tenant_id, connector_id, state)

    async def _access_token(self, tenant_id: str, connector_id: str, state: dict,
                            credentials: dict, client: httpx.AsyncClient) -> str:
        if state.get("token_expires_at", 0) > time.time() + 60:
            return credentials["access_token"]
        refresh_token = credentials.get("refresh_token")
        if not refresh_token:
            self._require_reauthorization(tenant_id, connector_id, state, "refresh_token_missing")
            raise ReauthorizationRequired("connector requires user re-consent")
        try:
            refreshed = await OAuthProviderClient(client).refresh(self.provider, refresh_token)
        except OAuthProviderError as exc:
            if exc.requires_reconsent:
                self._require_reauthorization(tenant_id, connector_id, state, exc.error_code)
                raise ReauthorizationRequired(
                    "connector requires user re-consent") from exc
            raise ConnectorSyncError("provider token refresh is temporarily unavailable") from exc
        access_token = refreshed.get("access_token")
        expires_in = refreshed.get("expires_in")
        rotated_refresh = refreshed.get("refresh_token") or refresh_token
        if (not self._valid_token(access_token) or not self._valid_token(rotated_refresh)
                or isinstance(expires_in, bool) or not isinstance(expires_in, (int, float))
                or not math.isfinite(expires_in) or expires_in <= 0
                or expires_in > 365 * 24 * 60 * 60):
            self._require_reauthorization(tenant_id, connector_id, state, "invalid_refresh_response")
            raise ReauthorizationRequired("provider token refresh requires user re-consent")
        if refreshed.get("scope"):
            try:
                validate_granted_scopes(
                    self.provider, str(refreshed["scope"]).split(), state["scopes"])
            except OAuthProviderError as exc:
                self._require_reauthorization(
                    tenant_id, connector_id, state, exc.error_code)
                raise ReauthorizationRequired(
                    "provider scope changed; user re-consent is required") from exc
        credentials["access_token"] = access_token
        credentials["refresh_token"] = rotated_refresh
        state["token_envelope"] = self.envelopes.encrypt(
            tenant_id, "connector_sync_states", connector_id,
            json.dumps(credentials, separators=(",", ":")))
        state["token_expires_at"] = time.time() + float(expires_in)
        state["last_sync_error"] = None
        self.repository.put("connector_sync_states", tenant_id, connector_id, state)
        return access_token

    def _http(self) -> tuple[httpx.AsyncClient, bool]:
        return (self.client, False) if self.client else (httpx.AsyncClient(timeout=30), True)

    async def _download(self, client: httpx.AsyncClient, url: str, *,
                        headers: dict, params: dict | None = None) -> bytes:
        async with client.stream("GET", url, headers=headers, params=params) as response:
            response.raise_for_status()
            content_length = response.headers.get("content-length")
            try:
                declared_length = int(content_length) if content_length else 0
            except ValueError as exc:
                raise ConnectorFileRejected("provider returned an invalid file size") from exc
            if declared_length > MAX_CONNECTOR_DOCUMENT_BYTES:
                raise ConnectorFileRejected("connector file exceeds the 8 MiB limit")
            content = bytearray()
            async for chunk in response.aiter_bytes():
                content.extend(chunk)
                if len(content) > MAX_CONNECTOR_DOCUMENT_BYTES:
                    raise ConnectorFileRejected("connector file exceeds the 8 MiB limit")
            return bytes(content)

    async def _ingest(self, tenant_id: str, connector_id: str, state: dict,
                      external_id: str, title: str, raw: bytes, acl_ids: list[str],
                      source_metadata: dict, mime_type: str | None = None) -> None:
        if len(raw) > MAX_CONNECTOR_DOCUMENT_BYTES:
                          raise ConnectorFileRejected("connector file exceeds the 8 MiB limit")
        suffix_by_mime = {
            "text/plain": ".txt",
            "text/csv": ".csv",
            "application/pdf": ".pdf",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
            "application/vnd.ms-excel.sheet.macroEnabled.12": ".xlsm",
            "application/vnd.google-apps.document": ".txt",
            "application/vnd.google-apps.spreadsheet": ".csv",
            "application/vnd.google-apps.presentation": ".txt",
        }
        filename = title
        if mime_type in suffix_by_mime:
            filename = str(Path(title).with_suffix(suffix_by_mime[mime_type]))
        try:
            suffix = await asyncio.to_thread(validate_upload, filename, raw)
        except ValueError as exc:
            raise ConnectorFileRejected("provider file type or content is unsupported") from exc
        with tempfile.TemporaryDirectory(prefix="finesse-connector-") as directory:
            path = Path(directory) / f"source{suffix}"
            await asyncio.to_thread(path.write_bytes, raw)
            try:
                text = await asyncio.to_thread(_read_any, path)
            except (OSError, ValueError, KeyError) as exc:
                raise ConnectorFileRejected(
                    "provider file could not be converted to searchable text") from exc
        if not text.strip():
            raise ConnectorFileRejected("provider file contains no extractable text")
        await ingest_text(
            text, title=title[:300], role=state["default_lane"], lane=state["default_lane"],
            sensitivity=state["default_sensitivity"], injected_by=f"connector:{connector_id}",
            source=self.provider.lower(), tenant_id=tenant_id,
            external_id=external_id, acl_principal_ids=acl_ids,
            connector_id=connector_id, source_metadata=source_metadata)

    async def _tombstone(self, tenant_id: str, external_id: str, actor: str) -> None:
        doc_id = self.lifecycle.document_id(
            tenant_id, self.source_type, external_id, actor.removeprefix("connector:"))
        if not self.lifecycle.get(tenant_id, doc_id):
            doc_id = self.lifecycle.document_id(tenant_id, self.source_type, external_id)
        if self.lifecycle.get(tenant_id, doc_id):
            await self.lifecycle.tombstone(tenant_id, doc_id, actor)

    async def sync(self, tenant_id: str, connector_id: str) -> dict:
        raise NotImplementedError

    async def file_acl_principals(self, tenant_id: str, connector_id: str,
                                  external_id: str) -> set[str]:
        raise NotImplementedError

    async def can_read(self, tenant_id: str, connector_id: str, external_id: str,
                       principal_ids: set[str]) -> bool:
        principals = await self.file_acl_principals(tenant_id, connector_id, external_id)
        return bool(principals.intersection({item.casefold() for item in principal_ids}))


class GoogleDriveConnector(EnterpriseConnector):
    provider = "gdrive"
    source_type = "GDRIVE"
    _BASE = "https://www.googleapis.com/drive/v3"

    async def sync(self, tenant_id: str, connector_id: str) -> dict:
        state, credentials = self._state(tenant_id, connector_id)
        client, close = self._http()
        cursor = state.get("delta_cursor")
        try:
            token = await self._access_token(tenant_id, connector_id, state, credentials, client)
            headers = {"Authorization": f"Bearer {token}"}
            if not cursor:
                response = await client.get(f"{self._BASE}/changes/startPageToken",
                                            headers=headers)
                response.raise_for_status()
                cursor = response.json()["startPageToken"]
            response = await client.get(f"{self._BASE}/changes", headers=headers,
                                        params={"pageToken": cursor, "includeRemoved": "true",
                                                "fields": "nextPageToken,newStartPageToken,"
                                                         "changes(file(id,name,trashed,mimeType,"
                                                         "webViewLink,modifiedTime),removed,fileId)"})
            response.raise_for_status()
            payload = response.json()
            changes = list(payload.get("changes", []))
            next_cursor = payload.get("newStartPageToken") or payload.get("nextPageToken")
            while payload.get("nextPageToken"):
                response = await client.get(f"{self._BASE}/changes", headers=headers,
                                            params={"pageToken": payload["nextPageToken"],
                                                    "includeRemoved": "true",
                                                    "fields": "nextPageToken,newStartPageToken,"
                                                             "changes(file(id,name,trashed,mimeType,"
                                                             "webViewLink,modifiedTime),removed,fileId)"})
                response.raise_for_status()
                payload = response.json()
                changes.extend(payload.get("changes", []))
                next_cursor = payload.get("newStartPageToken") or next_cursor
            synced = removed = skipped = 0
            for change in changes:
                file = change.get("file") or {}
                file_id = str(file.get("id") or change.get("fileId") or "")
                if not file_id:
                    continue
                if change.get("removed") or file.get("trashed"):
                    await self._tombstone(tenant_id, file_id, f"connector:{connector_id}")
                    removed += 1
                    continue
                mime_type = str(file.get("mimeType") or "")
                if mime_type in {
                    "application/vnd.google-apps.folder",
                    "application/vnd.google-apps.shortcut",
                }:
                    continue
                permissions_response = await client.get(
                    f"{self._BASE}/files/{quote(file_id, safe='')}/permissions", headers=headers,
                    params={"fields": "permissions(id,emailAddress,domain,displayName,type,deleted)"})
                permissions_response.raise_for_status()
                acl_ids = sorted(self._google_permission_principals(
                    permissions_response.json().get("permissions", [])))
                try:
                    if mime_type.startswith("application/vnd.google-apps."):
                        export_types = {
                            "application/vnd.google-apps.document": "text/plain",
                            "application/vnd.google-apps.spreadsheet": "text/csv",
                            "application/vnd.google-apps.presentation": "text/plain",
                        }
                        export_type = export_types.get(mime_type)
                        if not export_type:
                            skipped += 1
                            continue
                        content = await self._download(
                            client,
                            f"{self._BASE}/files/{quote(file_id, safe='')}/export",
                            headers=headers, params={"mimeType": export_type})
                    else:
                        content = await self._download(
                            client, f"{self._BASE}/files/{quote(file_id, safe='')}",
                            headers=headers, params={"alt": "media"})
                except ConnectorFileRejected:
                    skipped += 1
                    continue
                try:
                    await self._ingest(tenant_id, connector_id, state, file_id,
                                       str(file.get("name") or file_id),
                                       content, acl_ids, {
                                           **_citation_source_metadata(
                                               self.provider, file_id, file.get("webViewLink"),
                                               file.get("modifiedTime")),
                                       }, mime_type)
                except ConnectorFileRejected:
                    skipped += 1
                    continue
                synced += 1
            committed_cursor = next_cursor or cursor
            if committed_cursor and committed_cursor != cursor:
                from ..orchestra.automation_worker import AutomationScheduler
                AutomationScheduler(self.repository).register_connector_event(
                    tenant_id, connector_id, self.provider, committed_cursor)
            state["delta_cursor"] = committed_cursor
            state["last_sync_at"] = time.time()
            state["last_sync_error"] = "unsupported_files_skipped" if skipped else None
            state["last_sync_skipped_count"] = skipped
            self.repository.put("connector_sync_states", tenant_id, connector_id, state)
            return {"synced": synced, "removed": removed, "skipped": skipped,
                    "cursor_updated": True}
        except ReauthorizationRequired:
            raise
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 401:
                self._require_reauthorization(tenant_id, connector_id, state, "provider_unauthorized")
                raise ReauthorizationRequired("connector requires user re-consent") from exc
            state["last_sync_error"] = "provider_request_failed"
            self.repository.put("connector_sync_states", tenant_id, connector_id, state)
            raise ConnectorSyncError(
                "Google Drive delta sync failed; cursor was not advanced") from exc
        except (httpx.HTTPError, KeyError, ValueError) as exc:
            state["last_sync_error"] = "provider_response_invalid"
            self.repository.put("connector_sync_states", tenant_id, connector_id, state)
            raise ConnectorSyncError("Google Drive delta sync failed; cursor was not advanced") from exc
        finally:
            if close:
                await client.aclose()

    @staticmethod
    def _google_permission_principals(permissions: list[dict]) -> set[str]:
        principals = set()
        for item in permissions:
            if item.get("deleted"):
                continue
            if item.get("type") == "domain" and item.get("domain"):
                principals.add("domain:" + str(item["domain"]).casefold())
            elif item.get("emailAddress") or item.get("id"):
                principals.add(str(item.get("emailAddress") or item["id"]).casefold())
        return principals

    async def file_acl_principals(self, tenant_id: str, connector_id: str,
                                  external_id: str) -> set[str]:
        state, credentials = self._state(tenant_id, connector_id)
        client, close = self._http()
        try:
            token = await self._access_token(tenant_id, connector_id, state, credentials, client)
            response = await client.get(
                f"{self._BASE}/files/{quote(external_id, safe='')}/permissions",
                headers={"Authorization": f"Bearer {token}"},
                params={"fields": "permissions(id,emailAddress,domain,type,deleted)"},
            )
            response.raise_for_status()
            return self._google_permission_principals(
                response.json().get("permissions", []))
        except ReauthorizationRequired:
            raise
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 401:
                self._require_reauthorization(
                    tenant_id, connector_id, state, "provider_unauthorized")
                raise ReauthorizationRequired("connector requires user re-consent") from exc
            raise ConnectorAccessError("Google Drive ACL could not be verified") from exc
        except httpx.HTTPError as exc:
            raise ConnectorAccessError("Google Drive ACL could not be verified") from exc
        finally:
            if close:
                await client.aclose()


class SharePointConnector(EnterpriseConnector):
    provider = "sharepoint"
    source_type = "SHAREPOINT"

    async def sync(self, tenant_id: str, connector_id: str) -> dict:
        state, credentials = self._state(tenant_id, connector_id)
        client, close = self._http()
        drive_id_value = str(state.get("options", {}).get("drive_id", "me"))
        if not re.fullmatch(r"[A-Za-z0-9!_-]{1,256}", drive_id_value):
            raise ConnectorSyncError("SharePoint drive ID is invalid")
        drive_id = quote(drive_id_value, safe="!_-")
        cursor = state.get("delta_cursor")
        url = cursor or f"{GRAPH_ORIGIN}/v1.0/drives/{drive_id}/root/delta"
        synced = removed = skipped = 0
        next_cursor = cursor
        try:
            token = await self._access_token(tenant_id, connector_id, state, credentials, client)
            headers = {"Authorization": f"Bearer {token}"}
            while url:
                parsed = urlparse(url)
                if parsed.scheme != "https" or parsed.netloc != "graph.microsoft.com":
                    raise ConnectorSyncError("Microsoft Graph returned an unsafe delta URL")
                response = await client.get(url, headers=headers)
                response.raise_for_status()
                payload = response.json()
                for item in payload.get("value", []):
                    item_id = str(item.get("id", ""))
                    if not item_id:
                        continue
                    if item.get("@removed"):
                        await self._tombstone(tenant_id, item_id, f"connector:{connector_id}")
                        removed += 1
                        continue
                    permission_response = await client.get(
                        f"{GRAPH_ORIGIN}/v1.0/drives/{drive_id}/items/"
                        f"{quote(item_id, safe='')}/permissions",
                        headers=headers)
                    permission_response.raise_for_status()
                    acl_ids = self._sharepoint_permission_principals(
                        permission_response.json().get("value", []))
                    try:
                        content = await self._download(
                            client,
                            f"{GRAPH_ORIGIN}/v1.0/drives/{drive_id}/items/"
                            f"{quote(item_id, safe='')}/content",
                            headers=headers)
                    except ConnectorFileRejected:
                        skipped += 1
                        continue
                    try:
                        await self._ingest(
                            tenant_id, connector_id, state, item_id,
                            str(item.get("name") or item_id), content, sorted(acl_ids), {
                                **_citation_source_metadata(
                                    self.provider, item_id, item.get("webUrl"),
                                    item.get("lastModifiedDateTime")),
                            }, str(item.get("file", {}).get("mimeType") or ""))
                    except ConnectorFileRejected:
                        skipped += 1
                        continue
                    synced += 1
                url = payload.get("@odata.nextLink")
                next_cursor = payload.get("@odata.deltaLink") or next_cursor
            committed_cursor = next_cursor or cursor
            if committed_cursor and committed_cursor != cursor:
                from ..orchestra.automation_worker import AutomationScheduler
                AutomationScheduler(self.repository).register_connector_event(
                    tenant_id, connector_id, self.provider, committed_cursor)
            state["delta_cursor"] = committed_cursor
            state["last_sync_at"] = time.time()
            state["last_sync_error"] = "unsupported_files_skipped" if skipped else None
            state["last_sync_skipped_count"] = skipped
            self.repository.put("connector_sync_states", tenant_id, connector_id, state)
            return {"synced": synced, "removed": removed, "skipped": skipped,
                    "cursor_updated": True}
        except ReauthorizationRequired:
            raise
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 401:
                self._require_reauthorization(tenant_id, connector_id, state, "provider_unauthorized")
                raise ReauthorizationRequired("connector requires user re-consent") from exc
            state["last_sync_error"] = "provider_request_failed"
            self.repository.put("connector_sync_states", tenant_id, connector_id, state)
            raise ConnectorSyncError(
                "Microsoft Graph delta sync failed; cursor was not advanced") from exc
        except (httpx.HTTPError, KeyError, ValueError) as exc:
            state["last_sync_error"] = "provider_response_invalid"
            self.repository.put("connector_sync_states", tenant_id, connector_id, state)
            raise ConnectorSyncError("Microsoft Graph delta sync failed; cursor was not advanced") from exc
        finally:
            if close:
                await client.aclose()

    @staticmethod
    def _sharepoint_permission_principals(permissions: list[dict]) -> set[str]:
        principals = set()
        for permission in permissions:
            identities = [permission.get("grantedToV2") or {}]
            identities.extend(permission.get("grantedToIdentitiesV2") or [])
            for identity in identities:
                email = identity.get("user", {}).get("email")
                principal_id = identity.get("group", {}).get("id")
                if email or principal_id:
                    principals.add(str(email or principal_id).casefold())
        return principals

    async def file_acl_principals(self, tenant_id: str, connector_id: str,
                                  external_id: str) -> set[str]:
        state, credentials = self._state(tenant_id, connector_id)
        client, close = self._http()
        drive_id_value = str(state.get("options", {}).get("drive_id", "me"))
        if not re.fullmatch(r"[A-Za-z0-9!_-]{1,256}", drive_id_value):
            raise ConnectorSyncError("SharePoint drive ID is invalid")
        drive_id = quote(drive_id_value, safe="!_-")
        try:
            token = await self._access_token(tenant_id, connector_id, state, credentials, client)
            response = await client.get(
                f"{GRAPH_ORIGIN}/v1.0/drives/{drive_id}/items/"
                f"{quote(external_id, safe='')}/permissions",
                headers={"Authorization": f"Bearer {token}"},
            )
            response.raise_for_status()
            return self._sharepoint_permission_principals(
                response.json().get("value", []))
        except ReauthorizationRequired:
            raise
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 401:
                self._require_reauthorization(
                    tenant_id, connector_id, state, "provider_unauthorized")
                raise ReauthorizationRequired("connector requires user re-consent") from exc
            raise ConnectorAccessError("SharePoint ACL could not be verified") from exc
        except httpx.HTTPError as exc:
            raise ConnectorAccessError("SharePoint ACL could not be verified") from exc
        finally:
            if close:
                await client.aclose()


CONNECTOR_TYPES.update({
    GoogleDriveConnector.provider: GoogleDriveConnector,
    SharePointConnector.provider: SharePointConnector,
})


async def verify_provider_acl(tenant_id: str, source_type: str, connector_id: str,
                              external_id: str, principal_ids: set[str]) -> bool:
    provider = {"GDRIVE": "gdrive", "SHAREPOINT": "sharepoint"}.get(source_type.upper())
    if not provider or provider not in CONNECTOR_TYPES:
        return False
    connector = CONNECTOR_TYPES[provider]()
    return await connector.can_read(tenant_id, connector_id, external_id, principal_ids)
