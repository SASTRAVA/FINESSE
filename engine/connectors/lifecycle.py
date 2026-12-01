"""Tenant-scoped connector disable, revocation, and data purge."""
from __future__ import annotations

import json
import re
import time

from ..config import cfg
from ..db.storage import PlatformStorage, storage
from ..rag.doc_lifecycle import DocumentLifecycle, document_lifecycle
from ..security.kms_envelope import TenantEnvelopeStore, tenant_envelope_store
from .oauth import (
    OAuthProviderClient,
    OAuthProviderError,
    ProviderRevocationUnsupported,
)


class ConnectorLifecycle:
    def __init__(self, repository: PlatformStorage = storage,
                 envelopes: TenantEnvelopeStore = tenant_envelope_store,
                 documents: DocumentLifecycle = document_lifecycle,
                 provider_client: OAuthProviderClient | None = None):
        self.repository = repository
        self.envelopes = envelopes
        self.documents = documents
        self.provider_client = provider_client or OAuthProviderClient()

    @staticmethod
    def _remove_vault_mirror(tenant_id: str, connector_id: str) -> int:
        tenant_root = (cfg.VAULT if tenant_id == "default" else
                       cfg.VAULT / "_Tenants" /
                       re.sub(r"[^a-zA-Z0-9_-]", "_", tenant_id)[:128])
        root = (tenant_root / "11_Knowledge_Base").resolve()
        connector_dir = (root / "_Connectors" /
                         re.sub(r"[^a-zA-Z0-9_-]", "_", connector_id)[:128]).resolve()
        deleted = 0
        if connector_dir.is_relative_to(root) and connector_dir.is_dir():
            for path in connector_dir.iterdir():
                if path.is_file() and path.suffix.casefold() == ".md":
                    path.unlink()
                    deleted += 1

        legacy_dir = (root / "_Injected").resolve()
        if legacy_dir.is_relative_to(root) and legacy_dir.is_dir():
            marker = f"injected_by: connector:{connector_id}"
            for path in legacy_dir.iterdir():
                if not path.is_file() or path.suffix.casefold() != ".md":
                    continue
                with path.open("r", encoding="utf-8") as note:
                    frontmatter = note.read(4096).split("---", 2)
                if len(frontmatter) >= 3 and marker in frontmatter[1].splitlines():
                    path.unlink()
                    deleted += 1
        return deleted

    async def revoke(self, tenant_id: str, provider: str, connector_id: str) -> dict:
        from .sync_worker import connector_sync_scheduler

        async with connector_sync_scheduler.operation_lock(tenant_id, connector_id):
            return await self._revoke_locked(tenant_id, provider, connector_id)

    async def _revoke_locked(self, tenant_id: str, provider: str,
                             connector_id: str) -> dict:
        from .sync_worker import connector_sync_scheduler

        if not tenant_id or not connector_id:
            raise ValueError("tenant_id and connector_id are required")
        record = self.repository.get("connector_sync_states", tenant_id, connector_id)
        if not record or record.get("provider") != provider:
            raise KeyError("connector not found")
        if record.get("status") == "REVOKED":
            return {"status": "REVOKED", "connector_id": connector_id,
                    "provider_revocation": record.get("provider_revocation",
                                                       "CONFIRMED"),
                    "documents_deleted": 0, "versions_deleted": 0,
                    "vectors_deleted": 0, "mirror_files_deleted": 0}

        record.update({"status": "REVOKING", "sync_enabled": False,
                       "revocation_started_at": time.time()})
        self.repository.put("connector_sync_states", tenant_id, connector_id, record)

        await connector_sync_scheduler.disable(tenant_id, connector_id)

        provider_revocation = record.get("provider_revocation", "CONFIRMED")
        credentials = None
        token_envelope = record.get("token_envelope")
        if token_envelope:
            try:
                credentials = self.envelopes.decrypt(
                    tenant_id, "connector_sync_states", connector_id,
                    token_envelope).decode("utf-8")
            except (KeyError, ValueError):
                provider_revocation = "UNAVAILABLE"
        elif not record.get("provider_revocation"):
            provider_revocation = (
                "MANUAL_ACTION_REQUIRED" if provider == "sharepoint" else "UNAVAILABLE")

        if credentials:
            try:
                token_data = json.loads(credentials)
            except (UnicodeDecodeError, ValueError):
                provider_revocation = "UNAVAILABLE"
            else:
                refresh_token = (token_data.get("refresh_token")
                                 if isinstance(token_data, dict) else None)
                if not isinstance(refresh_token, str) or not refresh_token:
                    provider_revocation = "UNAVAILABLE"
                else:
                    try:
                        await self.provider_client.revoke(provider, refresh_token)
                    except ProviderRevocationUnsupported:
                        provider_revocation = "MANUAL_ACTION_REQUIRED"
                    except OAuthProviderError:
                        provider_revocation = "MANUAL_ACTION_REQUIRED"
        elif provider == "sharepoint" and not record.get("provider_revocation"):
            provider_revocation = "MANUAL_ACTION_REQUIRED"

        record.pop("token_envelope", None)
        record.pop("delta_cursor", None)
        record.pop("token_expires_at", None)
        record["provider_revocation"] = provider_revocation
        self.repository.put("connector_sync_states", tenant_id, connector_id, record)

        record.update({"status": "PURGE_PENDING", "purge_started_at": time.time()})
        self.repository.put("connector_sync_states", tenant_id, connector_id, record)
        purged = await self.documents.purge_connector(tenant_id, provider, connector_id)
        mirror_files_deleted = self._remove_vault_mirror(tenant_id, connector_id)

        record.update({"status": "REVOKED", "revoked_at": time.time(),
                       "purge_error": None})
        self.repository.put("connector_sync_states", tenant_id, connector_id, record)
        return {"status": "REVOKED", "connector_id": connector_id,
                "provider_revocation": provider_revocation,
                **purged, "mirror_files_deleted": mirror_files_deleted}


connector_lifecycle = ConnectorLifecycle()
