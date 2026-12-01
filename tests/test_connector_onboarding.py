from __future__ import annotations

import asyncio
import time
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from engine.config import cfg
from engine.connectors.delta_sync import (
    CONNECTOR_TYPES,
    GoogleDriveConnector,
    ReauthorizationRequired,
)
from engine.connectors.lifecycle import ConnectorLifecycle
from engine.connectors.oauth import (
    GOOGLE_SCOPES,
    ConnectorOAuthFlow,
    OAuthProviderError,
    validate_granted_scopes,
)
from engine.connectors.router import create_router
from engine.connectors.sync_worker import SCHEDULER_TENANT, ConnectorSyncScheduler
from engine.db.storage import PlatformStorage
from engine.rag.doc_lifecycle import DocumentLifecycle
from engine.rag.retriever import Retriever
from engine.security.kms_envelope import LocalDevKMSProvider, TenantEnvelopeStore

_TEST_KEY = "unit-test-master-key-material-000000000000"
_GOOGLE_SCOPES = GOOGLE_SCOPES["selected_files"] + ("openid", "email")


class FakeVectorStore:
    def __init__(self):
        self.sequence = 0
        self.deleted = []

    async def upsert(self, texts, payloads):
        self.sequence += 1
        return [f"point-{self.sequence}-{index}" for index in range(len(texts))]

    async def update_point_metadata(self, point_ids, payload):
        return None

    async def deactivate_points(self, point_ids):
        return None

    async def delete_points(self, point_ids):
        self.deleted.extend(point_ids)
        return len(point_ids)


def _storage(tmp_path):
    repository = PlatformStorage(str(tmp_path / "connectors.db"))
    envelopes = TenantEnvelopeStore(repository, LocalDevKMSProvider(_TEST_KEY))
    return repository, envelopes


def test_scope_validation_rejects_write_scopes_and_accepts_narrow_read_only():
    assert validate_granted_scopes("gdrive", _GOOGLE_SCOPES)
    with pytest.raises(OAuthProviderError, match="requested read-only file scope"):
        validate_granted_scopes(
            "gdrive", _GOOGLE_SCOPES + GOOGLE_SCOPES["read_only_all"],
            _GOOGLE_SCOPES)
    with pytest.raises(OAuthProviderError, match="unsupported scopes"):
        validate_granted_scopes("gdrive", (
            "https://www.googleapis.com/auth/drive", "openid", "email"))


def test_oauth_flow_uses_single_use_state_and_persists_encrypted_refresh_tokens(
        tmp_path, monkeypatch):
    repository, envelopes = _storage(tmp_path)
    monkeypatch.setattr(cfg, "GOOGLE_OAUTH_CLIENT_ID", "client-id")
    monkeypatch.setattr(cfg, "GOOGLE_OAUTH_CLIENT_SECRET", "client-secret")
    monkeypatch.setattr(cfg, "PUBLIC_BASE_URL", "https://finesse.example.test")

    class ProviderClient:
        async def exchange_code(self, provider, *, code, verifier):
            assert provider == "gdrive"
            assert code == "authorization-code"
            assert verifier
            return {"access_token": "private-access", "refresh_token": "private-refresh",
                    "expires_in": 3600, "scope": " ".join(_GOOGLE_SCOPES)}

    flow = ConnectorOAuthFlow(repository, envelopes, ProviderClient())
    with patch("engine.connectors.sync_worker.connector_sync_scheduler.schedule") as schedule:
        result = flow.start(
            provider="gdrive", tenant_id="tenant-a", actor_sub="owner@example.test",
            connector_id="drive-main", scope_profile="selected_files",
            default_lane="general")
        query = parse_qs(urlparse(result["authorization_url"]).query)
        assert query["code_challenge_method"] == ["S256"]
        assert "drive.file" in query["scope"][0]
        assert "drive.readonly" not in query["scope"][0]

        connected = asyncio.run(flow.complete(
            state=result["state"], code="authorization-code"))

    assert connected["connected"] is True
    assert connected["tenant_id"] == "tenant-a"
    schedule.assert_called_once_with("tenant-a", "drive-main", "gdrive")
    record = repository.get("connector_sync_states", "tenant-a", "drive-main")
    assert record["configured_by"] == "owner@example.test"
    assert "private-refresh" not in str(record)
    with pytest.raises(ValueError, match="invalid or expired"):
        asyncio.run(flow.complete(state=result["state"], code="authorization-code"))


def test_expired_refresh_token_moves_connector_to_reauthorization_state(
        tmp_path, monkeypatch):
    repository, envelopes = _storage(tmp_path)
    monkeypatch.setattr(cfg, "GOOGLE_OAUTH_CLIENT_ID", "client-id")
    monkeypatch.setattr(cfg, "GOOGLE_OAUTH_CLIENT_SECRET", "client-secret")
    connector = GoogleDriveConnector(repository, envelopes)
    connector.configure("tenant-a", "drive-main", access_token="expired",
                        refresh_token="revoked", expires_at=time.time() + 3600,
                        granted_scopes=_GOOGLE_SCOPES, default_lane="general")
    record = repository.get("connector_sync_states", "tenant-a", "drive-main")
    record["token_expires_at"] = time.time() - 1
    repository.put("connector_sync_states", "tenant-a", "drive-main", record)

    def handler(request):
        assert request.method == "POST"
        return httpx.Response(400, json={"error": "invalid_grant"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    connector.client = client
    with pytest.raises(ReauthorizationRequired):
        asyncio.run(connector.sync("tenant-a", "drive-main"))
    assert repository.get(
        "connector_sync_states", "tenant-a", "drive-main")["status"] == "REAUTH_REQUIRED"
    assert repository.get("connector_sync_states", "tenant-b", "drive-main") is None
    asyncio.run(client.aclose())


def test_provider_documents_fail_closed_when_live_acl_does_not_allow_user():
    payload = {
        "text": "Private provider document", "title": "Private",
        "source": "gdrive", "source_type": "GDRIVE", "lane": "general",
        "sensitivity": "internal", "tenant_id": "tenant-a",
        "connector_id": "drive-main", "external_file_id": "file-1",
        "acl_restricted": True, "acl_principal_ids": [],
    }
    checker = AsyncMock(return_value=False)
    with patch("engine.rag.retriever.store.search",
               new=AsyncMock(return_value=[(0.9, payload)])):
        result = asyncio.run(Retriever(checker).retrieve(
            "private document", role="Analyst", user_id="alice@example.test",
            tenant_id="tenant-a"))
    checker.assert_awaited_once()
    assert result == []


def test_connector_purge_removes_every_version_but_preserves_other_connectors_and_tenants(
        tmp_path):
    repository = PlatformStorage(str(tmp_path / "purge.db"))
    vectors = FakeVectorStore()
    lifecycle = DocumentLifecycle(repository, vectors)

    def index(tenant_id, connector_id, external_id, text):
        return asyncio.run(lifecycle.index(
            text, [text], tenant_id=tenant_id, source_type="GDRIVE",
            external_id=external_id, title=external_id, lane="general",
            sensitivity="internal", actor=f"connector:{connector_id}",
            connector_id=connector_id, acl_principal_ids=[],
            source_metadata={"external_file_id": external_id}))

    first = index("tenant-a", "drive-main", "file-1", "version one")
    second = index("tenant-a", "drive-main", "file-1", "version two")
    other_connector = index("tenant-a", "drive-other", "file-1", "other connector")
    other_tenant = index("tenant-b", "drive-main", "file-1", "other tenant")

    result = asyncio.run(lifecycle.purge_connector("tenant-a", "gdrive", "drive-main"))
    assert result == {"documents_deleted": 1, "versions_deleted": 2, "vectors_deleted": 2}
    assert repository.get("knowledge_documents", "tenant-a", first["doc_id"]) is None
    assert repository.get("knowledge_documents", "tenant-a", other_connector["doc_id"])
    assert repository.get("knowledge_documents", "tenant-b", other_tenant["doc_id"])
    assert set(vectors.deleted) == {first["point_ids"][0], second["point_ids"][0]}


def test_revocation_removes_credentials_and_only_owned_vault_mirrors(
        tmp_path, monkeypatch):
    repository, envelopes = _storage(tmp_path)
    vectors = FakeVectorStore()
    documents = DocumentLifecycle(repository, vectors)
    connector = GoogleDriveConnector(repository, envelopes, documents)
    connector.configure("tenant-a", "drive-main", access_token="access",
                        refresh_token="refresh", expires_at=time.time() + 3600,
                        granted_scopes=_GOOGLE_SCOPES, default_lane="general")
    record = repository.get("connector_sync_states", "tenant-a", "drive-main")
    record["configured_by"] = "owner@example.test"
    repository.put("connector_sync_states", "tenant-a", "drive-main", record)
    root = tmp_path / "vault"
    monkeypatch.setattr(cfg, "VAULT", root)
    connector_dir = root / "_Tenants" / "tenant-a" / "11_Knowledge_Base" / "_Connectors" / "drive-main"
    connector_dir.mkdir(parents=True)
    (connector_dir / "owned.md").write_text("owned", encoding="utf-8")
    legacy = root / "_Tenants" / "tenant-a" / "11_Knowledge_Base" / "_Injected"
    legacy.mkdir(parents=True)
    (legacy / "owned.md").write_text(
        "---\ninjected_by: connector:drive-main\n---\nowned", encoding="utf-8")
    (legacy / "other.md").write_text(
        "---\ninjected_by: connector:drive-other\n---\nkeep", encoding="utf-8")
    provider = AsyncMock()
    lifecycle = ConnectorLifecycle(repository, envelopes, documents, provider)

    with patch("engine.connectors.sync_worker.connector_sync_scheduler.disable",
               new=AsyncMock()):
        result = asyncio.run(lifecycle.revoke("tenant-a", "gdrive", "drive-main"))

    provider.revoke.assert_awaited_once_with("gdrive", "refresh")
    revoked = repository.get("connector_sync_states", "tenant-a", "drive-main")
    assert revoked["status"] == "REVOKED"
    assert "token_envelope" not in revoked
    assert result["mirror_files_deleted"] == 2
    assert list(connector_dir.iterdir()) == []
    assert [path.name for path in legacy.iterdir()] == ["other.md"]


def test_durable_scheduler_respects_disable_during_a_sync(tmp_path, monkeypatch):
    repository = PlatformStorage(str(tmp_path / "scheduler.db"))
    scheduler = ConnectorSyncScheduler(repository)

    class FakeConnector:
        def __init__(self, repository):
            self.repository = repository

        async def sync(self, tenant_id, connector_id):
            await scheduler.disable(tenant_id, connector_id)
            return {"synced": 1}

    monkeypatch.setitem(CONNECTOR_TYPES, "gdrive", FakeConnector)
    scheduler.schedule("tenant-a", "drive-main", "gdrive")
    schedule_id = scheduler._record_id("tenant-a", "drive-main")
    processed = asyncio.run(scheduler.run_due(now=time.time() + 1))

    assert processed == 1
    result = repository.get("connector_sync_schedules", SCHEDULER_TENANT, schedule_id)
    assert result["status"] == "DISABLED"
    assert result["target_tenant_id"] == "tenant-a"


def test_connector_list_is_scoped_to_authenticated_tenant(tmp_path):
    repository, _ = _storage(tmp_path)
    repository.put("connector_sync_states", "tenant-a", "drive-a", {
        "connector_id": "drive-a", "provider": "gdrive", "status": "ACTIVE",
        "configured_by": "alice@example.test", "token_envelope": "secret-a",
    })
    repository.put("connector_sync_states", "tenant-b", "drive-b", {
        "connector_id": "drive-b", "provider": "gdrive", "status": "ACTIVE",
        "configured_by": "bob@example.test", "token_envelope": "secret-b",
    })

    def current_user():
        return {"tenant_id": "tenant-a", "sub": "alice@example.test",
                "role": "Analyst", "tier": 1}

    app = FastAPI()
    app.include_router(create_router(current_user, repository))
    with TestClient(app) as client:
        response = client.get("/api/connectors")

    assert response.status_code == 200
    assert [item["connector_id"] for item in response.json()["connectors"]] == ["drive-a"]
    assert "secret-a" not in response.text
    assert "secret-b" not in response.text
