import asyncio
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from engine.config import cfg
from engine.db.storage import PlatformStorage
from engine.db.tenant_secrets import TenantSecretStore
from engine.webhooks.failure_alerts import FailureAlertService
from engine.webhooks.router import create_router


def _service(tmp_path, sender):
    repository = PlatformStorage(str(tmp_path / "alerts.db"))
    secrets = TenantSecretStore(repository, master_key="test-kms-key-" + "k" * 40)
    return repository, FailureAlertService(
        repository, secret_store=secrets, sender=sender)


def test_failure_alert_dispatch_is_tenant_scoped_and_payload_is_sanitized(
        tmp_path, monkeypatch):
    monkeypatch.setattr(
        "engine.webhooks.failure_alerts.validate_public_target_url",
        lambda _url: ("93.184.216.34",))
    calls = []

    async def sender(url, event, secret, **kwargs):
        calls.append((url, event, secret, kwargs))
        return {"delivered": True, "status_code": 204}

    repository, service = _service(tmp_path, sender)
    service.configure("tenant-a", "https://alerts.example.test/hook",
                      "signing-secret-" + "s" * 40, "admin-a")
    delivery_id = service.enqueue(
        "tenant-a", "automation.dead_letter", "job-a",
        status="dead_letter", attempts=4)
    assert delivery_id
    assert service.enqueue(
        "tenant-b", "automation.dead_letter", "job-b",
        status="dead_letter", attempts=4) is None

    records = repository.list_items_page(
        "webhook_deliveries", "tenant-a", record_prefix="worker-failure:")
    assert len(records) == 1
    event = records[0][1]["event"]
    assert event == {
        "id": delivery_id,
        "type": "automation.dead_letter",
        "occurred_at": event["occurred_at"],
        "status": "dead_letter",
        "attempts": 4,
        "job_id": "job-a",
    }
    assert "signing-secret" not in str(event)

    assert asyncio.run(service.dispatch_due("tenant-a")) == 1
    assert calls[0][0] == "https://alerts.example.test/hook"
    assert calls[0][2] == "signing-secret-" + "s" * 40
    assert calls[0][3]["delivery_id"] == delivery_id
    updated = repository.get("webhook_deliveries", "tenant-a", records[0][0])
    assert updated["status"] == "delivered"
    assert repository.list_items_page(
        "webhook_deliveries", "tenant-b", record_prefix="worker-failure:") == []


def test_failure_alert_retries_are_bounded_and_disable_cancels_pending(
        tmp_path, monkeypatch):
    monkeypatch.setattr(
        "engine.webhooks.failure_alerts.validate_public_target_url",
        lambda _url: ("93.184.216.34",))
    calls = 0

    async def sender(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        return {"delivered": False, "status_code": 503}

    repository, service = _service(tmp_path, sender)
    service.configure("tenant-a", "https://alerts.example.test/hook",
                      "signing-secret-" + "s" * 40, "admin-a")
    service.enqueue("tenant-a", "connector.reauth_required", "drive-a",
                    status="reauth_required")
    record_id, record = repository.list_items_page(
        "webhook_deliveries", "tenant-a", record_prefix="worker-failure:")[0]
    now = time.time() + 1
    assert asyncio.run(service.dispatch_due("tenant-a", now=now)) == 1
    record = repository.get("webhook_deliveries", "tenant-a", record_id)
    assert record["status"] == "retrying"
    assert record["attempts"] == 1
    assert asyncio.run(service.dispatch_due(
        "tenant-a", now=record["available_at"] + 1)) == 1
    assert calls == 2

    service.disable("tenant-a")
    assert not service.configured("tenant-a")
    assert repository.get("webhook_deliveries", "tenant-a", record_id)["status"] == "cancelled"


def test_failure_alert_rejects_non_https_and_unsupported_events(tmp_path, monkeypatch):
    _repository, service = _service(tmp_path, lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        "engine.webhooks.failure_alerts.validate_public_target_url",
        lambda _url: ("93.184.216.34",))
    with pytest.raises(ValueError, match="HTTPS"):
        service.configure("tenant-a", "http://alerts.example.test/hook",
                          "signing-secret-" + "s" * 40, "admin-a")
    with pytest.raises(ValueError, match="unsupported"):
        service.enqueue("tenant-a", "custom.event", "subject", status="failed")


def test_failure_alert_status_is_admin_only_and_tenant_scoped(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "engine.webhooks.failure_alerts.validate_public_target_url",
        lambda _url: ("93.184.216.34",))
    repository, service = _service(tmp_path, lambda *_args, **_kwargs: None)
    service.configure("tenant-a", "https://alerts.example.test/hook",
                      "signing-secret-" + "s" * 40, "admin-a")
    principal = {
        "tenant_id": "tenant-a", "sub": "analyst-a", "role": "Research Analyst",
    }
    app = FastAPI()
    app.include_router(create_router(lambda: principal, repository, service))

    with TestClient(app) as client:
        assert client.get("/api/alerts/worker-failures").status_code == 403
        principal.update({"sub": "admin-a", "role": "CEO"})
        response = client.get("/api/alerts/worker-failures")
        assert response.status_code == 200
        assert response.json() == {"enabled": True}
        principal.update({"tenant_id": "tenant-b"})
        assert client.get("/api/alerts/worker-failures").json() == {"enabled": False}


def test_concurrent_alert_schedulers_claim_a_delivery_once(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "engine.webhooks.failure_alerts.validate_public_target_url",
        lambda _url: ("93.184.216.34",))
    entered = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def sender(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        entered.set()
        await release.wait()
        return {"delivered": True, "status_code": 204}

    _, service = _service(tmp_path, sender)
    service.configure("tenant-a", "https://alerts.example.test/hook",
                      "signing-secret-" + "s" * 40, "admin-a")
    service.enqueue("tenant-a", "connector.reauth_required", "drive-a",
                    status="reauth_required")

    async def run():
        first = asyncio.create_task(service.dispatch_due("tenant-a"))
        await entered.wait()
        assert await service.dispatch_due("tenant-a") == 0
        release.set()
        assert await first == 1

    asyncio.run(run())
    assert calls == 1


def test_portable_deployment_rejects_external_alert_configuration(
        tmp_path, monkeypatch):
    monkeypatch.setattr(cfg, "DEPLOYMENT_MODE", "portable_ssd")
    repository, service = _service(tmp_path, lambda *_args, **_kwargs: None)
    principal = {"tenant_id": "tenant-a", "sub": "admin-a", "role": "CEO"}
    app = FastAPI()
    app.include_router(create_router(lambda: principal, repository, service))

    with TestClient(app) as client:
        response = client.put("/api/alerts/worker-failures", json={
            "endpoint_url": "https://alerts.example.test/hook",
            "signing_secret": "signing-secret-" + "s" * 40,
        })
    assert response.status_code == 503
    assert not service.configured("tenant-a")
