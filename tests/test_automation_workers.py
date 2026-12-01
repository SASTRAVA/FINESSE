from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from engine.audit.pg_audit import HashChainedAuditLog
from engine.db.storage import PlatformStorage
from engine.mcp.base import ToolResult
from engine.orchestra.automation_worker import AutomationScheduler
from engine.orchestra.jobs import JobQueue
from engine.provisioning.manifest import AutomationPackRegistry, ManifestRejected
from engine.provisioning.models import AutomationPackManifest, TenantBusinessProfile
from engine.security.staff_oidc import (
    StaffOIDCConfigurationError,
    StaffOIDCVerificationError,
    StaffOIDCVerifier,
)

PACK_PATH = Path(__file__).resolve().parents[1] / "packs" / "starter_growth" / "manifest.json"


class FakeToolRegistry:
    def __init__(self, *, responses: list[ToolResult] | None = None):
        self.responses = list(responses or [])
        self.calls: list[dict] = []

    def get(self, name: str):
        return SimpleNamespace(write=name == "github_create_issue")

    async def dispatch(self, name: str, args: dict, **kwargs) -> ToolResult:
        self.calls.append({"name": name, "args": args, **kwargs})
        if self.responses:
            return self.responses.pop(0)
        return ToolResult(True, data={"ok": True})


def _manifest(*, trigger: str, approval_required: bool = False):
    payload = json.loads(PACK_PATH.read_text(encoding="utf-8"))
    payload["pack_id"] = "worker_test"
    payload["version"] = "1.0.0"
    if trigger == "manual" and approval_required:
        automation = payload["automations"][-1]
        automation["automation_id"] = "approved_write"
        selected = [automation]
        payload["required_connectors"] = ["github"]
    else:
        automation = payload["automations"][0]
        automation["automation_id"] = "test_automation"
        automation["trigger"] = trigger
        automation["approval_required"] = approval_required
        selected = [automation]
        payload["required_connectors"] = []
    payload["automations"] = selected
    return AutomationPackManifest.model_validate(payload)


def _setup(tmp_path: Path, manifest, *, responses=None):
    tmp_path.mkdir(parents=True, exist_ok=True)
    repository = PlatformStorage(str(tmp_path / "automation.db"))
    audit = HashChainedAuditLog(repository)
    registry = AutomationPackRegistry(repository)
    registry.save_profile("tenant-a", TenantBusinessProfile(
        industry="services", goals=["grow"], approved_connectors=["github"],
        llm_preference="local"))
    registry.register_reviewed_version(
        "tenant-a", manifest, reviewed_by="sastrava-consultant-1")
    registry.activate("tenant-a", manifest.pack_id, manifest.version)
    fake_tools = FakeToolRegistry(responses=responses)
    scheduler = AutomationScheduler(
        repository, job_queue=JobQueue(repository, audit), tool_registry=fake_tools,
        audit=audit)
    return repository, audit, scheduler, fake_tools


def test_manual_run_is_tenant_scoped_idempotent_and_manifest_driven(tmp_path):
    async def run():
        manifest = _manifest(trigger="manual")
        repository, audit, scheduler, tools = _setup(tmp_path, manifest)
        first = scheduler.enqueue_manual(
            "tenant-a", manifest.pack_id, "test_automation",
            actor_sub="user-a", actor_role="Research Analyst",
            request_key="manual-stable-key")
        repeated = scheduler.enqueue_manual(
            "tenant-a", manifest.pack_id, "test_automation",
            actor_sub="user-a", actor_role="Research Analyst",
            request_key="manual-stable-key")
        assert first.id == repeated.id
        assert scheduler.jobs.get("tenant-b", first.id) is None

        assert await scheduler.run_due(now=time.time() + 1) == 1
        completed = scheduler.jobs.get("tenant-a", first.id)
        assert completed.status == "completed"
        assert len(tools.calls) == 1
        assert tools.calls[0]["tenant_id"] == "tenant-a"
        assert audit.verify("tenant-a")
        assert repository.get("jobs", "tenant-b", first.id) is None

    asyncio.run(run())


def test_approval_preview_and_portable_status_are_tenant_scoped(tmp_path, monkeypatch):
    from engine.sales import router_v1
    from engine.portable import license_gate

    manifest = _manifest(trigger="manual", approval_required=True)
    repository, _, scheduler, _ = _setup(tmp_path, manifest)
    scheduler.enqueue_manual(
        "tenant-a", manifest.pack_id, "approved_write",
        actor_sub="requester", actor_role="Research Analyst",
        request_key="preview-request")
    monkeypatch.setattr(router_v1, "storage", repository)
    monkeypatch.setattr(router_v1, "automation_scheduler", scheduler)
    monkeypatch.setattr(router_v1.cfg, "DEPLOYMENT_MODE", "local")
    principal = {"tenant_id": "tenant-a", "sub": "reviewer", "role": "CEO"}
    app = FastAPI()
    app.include_router(router_v1.router)
    app.dependency_overrides[router_v1.current_sales_user] = lambda: principal

    with TestClient(app) as client:
        response = client.get("/api/v1/automations/runs/pending-approval")
        assert response.status_code == 200
        run = response.json()["runs"][0]
        assert run["action_preview"]["name"]
        assert run["action_preview"]["steps"][0]["capability"]
        assert "inputs" not in run["action_preview"]["steps"][0]

        status = client.get("/api/v1/portable/status")
        assert status.status_code == 200
        assert status.json()["license"]["status"] == "not_required"
        assert status.json()["active_packs"][0]["pack_id"] == manifest.pack_id

        claims = {
            "tenant_id": "tenant-a",
            "pack_id": manifest.pack_id,
            "pack_version": manifest.version,
            "tier": manifest.tier,
            "expires_at": 4_000_000_000,
        }
        monkeypatch.setattr(router_v1.cfg, "DEPLOYMENT_MODE", "portable_ssd")
        monkeypatch.setattr(license_gate, "parse_public_keyring", lambda _value: {})
        monkeypatch.setattr(license_gate, "validate_portable_license",
                            lambda **_kwargs: claims)
        monkeypatch.setattr(license_gate, "validate_license_pack_pin",
                            lambda _claims, _registry: None)
        licensed_status = client.get("/api/v1/portable/status")
        assert licensed_status.status_code == 200
        assert licensed_status.json()["license"]["status"] == "valid"
        assert licensed_status.json()["license"]["expires_at"] == claims["expires_at"]

        principal["tenant_id"] = "tenant-b"
        mismatch = client.get("/api/v1/portable/status")
        assert mismatch.status_code == 403
        monkeypatch.setattr(router_v1.cfg, "DEPLOYMENT_MODE", "local")
        other_tenant = client.get("/api/v1/automations/runs/pending-approval")
        assert other_tenant.status_code == 200
        assert other_tenant.json()["runs"] == []
        other_status = client.get("/api/v1/portable/status")
        assert other_status.status_code == 200
        assert other_status.json()["active_packs"] == []


def test_read_only_failure_uses_exponential_backoff_then_completes(tmp_path):
    async def run():
        manifest = _manifest(trigger="manual")
        _, audit, scheduler, tools = _setup(
            tmp_path, manifest,
            responses=[ToolResult(False, error="temporary"), ToolResult(True, data={"ok": True})])
        job = scheduler.enqueue_manual(
            "tenant-a", manifest.pack_id, "test_automation",
            actor_sub="user-a", actor_role="Research Analyst",
            request_key="retry-key")
        now = time.time() + 1

        await scheduler.run_due(now=now)
        retried = scheduler.jobs.get("tenant-a", job.id)
        assert retried.status == "queued"
        assert retried.attempts == 1
        assert retried.available_at == now + 5
        assert await scheduler.run_due(now=now + 4) == 0
        assert len(tools.calls) == 1
        await scheduler.run_due(now=now + 5)
        assert scheduler.jobs.get("tenant-a", job.id).status == "completed"
        assert len(tools.calls) == 2
        assert audit.verify("tenant-a")

    asyncio.run(run())


def test_write_job_waits_for_tenant_approval_and_never_retries_uncertain_side_effect(
        tmp_path, monkeypatch):
    alerts = []
    monkeypatch.setattr(
        "engine.webhooks.failure_alerts.failure_alerts.enqueue",
        lambda *args, **kwargs: alerts.append((args, kwargs)))

    async def run():
        manifest = _manifest(trigger="manual", approval_required=True)
        _, audit, scheduler, tools = _setup(
            tmp_path, manifest, responses=[ToolResult(False, error="provider timeout")])
        job = scheduler.enqueue_manual(
            "tenant-a", manifest.pack_id, "approved_write",
            actor_sub="requester", actor_role="CEO",
            request_key="approval-key")
        assert job.status == "PENDING_APPROVAL"
        assert await scheduler.run_due(now=time.time() + 1) == 0
        assert not tools.calls

        scheduler.approve_job("tenant-a", job.id, "tenant-ceo@example.test")
        await scheduler.run_due(now=time.time() + 2)
        failed = scheduler.jobs.get("tenant-a", job.id)
        assert failed.status == "needs_reconciliation"
        assert failed.attempts == 0
        assert len(tools.calls) == 1
        assert tools.calls[0]["approve_writes"] is True
        assert tools.calls[0]["actor"] == "tenant-ceo@example.test"
        assert audit.verify("tenant-a")
        decisions = [
            item["payload"] for item in audit.list_recent("tenant-a")
            if item["payload"].get("event") == "automation.approval_decision"
        ]
        assert decisions[0]["reviewer_id"] == "tenant-ceo@example.test"

    asyncio.run(run())
    assert alerts[0][0][1] == "automation.needs_reconciliation"
    assert alerts[0][0][0] == "tenant-a"


def test_stale_pending_approval_can_be_rejected_but_not_approved(tmp_path):
    manifest = _manifest(trigger="manual", approval_required=True)
    repository, _, scheduler, _ = _setup(tmp_path, manifest)
    job = scheduler.enqueue_manual(
        "tenant-a", manifest.pack_id, "approved_write",
        actor_sub="requester", actor_role="CEO", request_key="stale-approval")

    updated_data = manifest.model_dump(mode="json")
    updated_data["version"] = "1.1.0"
    updated_manifest = AutomationPackManifest.model_validate(updated_data)
    scheduler.registry.register_reviewed_version(
        "tenant-a", updated_manifest, reviewed_by="sastrava-consultant-1")
    scheduler.registry.activate("tenant-a", manifest.pack_id, "1.1.0")

    with pytest.raises(ManifestRejected, match="no longer matches"):
        scheduler.approve_job("tenant-a", job.id, "tenant-ceo@example.test")
    rejected = scheduler.reject_job("tenant-a", job.id, "tenant-ceo@example.test")
    assert rejected.status == "rejected"
    assert repository.get("jobs", "tenant-a", job.id).get("status") == "rejected"


def test_scheduled_and_connector_event_triggers_are_durable(tmp_path):
    async def run():
        scheduled_manifest = _manifest(trigger="daily")
        repository, audit, scheduler, _ = _setup(tmp_path, scheduled_manifest)
        pack_index_id = scheduler._pack_index_id("tenant-a", scheduled_manifest.pack_id)
        index = repository.get(
            "automation_worker_index", "__automation_scheduler__", pack_index_id)
        due_at = index["schedule_runs"]["test_automation"]

        assert await scheduler.run_due(now=due_at) == 2
        jobs = repository.list("jobs", "tenant-a", limit=10)
        assert len(jobs) == 1
        assert jobs[0]["payload"]["trigger"] == "daily"
        assert jobs[0]["status"] == "completed"

        event_manifest = _manifest(trigger="connector_event")
        repository2, audit2, event_scheduler, _ = _setup(
            tmp_path / "event", event_manifest)
        event_id = event_scheduler.register_connector_event(
            "tenant-a", "drive-1", "gdrive", "cursor-1")
        repeated_event_id = event_scheduler.register_connector_event(
            "tenant-a", "drive-1", "gdrive", "cursor-1")
        assert event_id == repeated_event_id
        event_jobs = repository2.list("jobs", "tenant-a", limit=10)
        assert len(event_jobs) == 0
        assert await event_scheduler.run_due(now=time.time() + 1) == 2
        event_jobs = repository2.list("jobs", "tenant-a", limit=10)
        assert len(event_jobs) == 1
        assert event_scheduler.jobs.get("tenant-a", event_jobs[0]["id"]).status == "completed"
        assert audit.verify("tenant-a")
        assert audit2.verify("tenant-a")

    asyncio.run(run())


def test_dead_letter_and_sastrava_grants_fail_closed(tmp_path):
    manifest = _manifest(trigger="manual")
    _, audit, scheduler, _ = _setup(tmp_path, manifest)
    job = scheduler.jobs.enqueue(
        tenant_id="tenant-a", actor_sub="user-a", job_type="automation_run",
        payload={"pack_id": manifest.pack_id}, max_retries=0)
    failed = scheduler.jobs.fail(
        "tenant-a", job.id, "invalid manifest", policy_or_validation=True)
    assert failed.status == "dead_letter"

    grant = scheduler.grant_sastrava_reviewer(
        "tenant-a", "staff-1842", "tenant-ceo@example.test")
    assert grant["status"] == "ACTIVE"
    assert scheduler.list_sastrava_reviewer_grants("tenant-a")[0]["staff_id"] == "staff-1842"
    grant_event = next(
        item["payload"] for item in audit.list_recent("tenant-a")
        if item["payload"].get("event") == "automation.sastrava_reviewer_granted")
    assert grant_event["staff_id"] == "staff-1842"
    revoked = scheduler.revoke_sastrava_reviewer(
        "tenant-a", "staff-1842", "tenant-ceo@example.test")
    assert revoked["status"] == "REVOKED"
    assert audit.verify("tenant-a")


def _oidc_fixture(*, algorithm="RS256"):
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(private_key.public_key()))
    public_jwk.update({"kid": "staff-key-1", "use": "sig", "alg": "RS256"})
    settings = SimpleNamespace(
        STAFF_OIDC_ISSUER="https://staff.example.test",
        STAFF_OIDC_AUDIENCE="finesse-staff-approvals",
        STAFF_OIDC_JWKS_URL="https://staff.example.test/.well-known/jwks.json",
        STAFF_OIDC_STAFF_ID_CLAIM="staff_id",
        STAFF_OIDC_ALGORITHM=algorithm,
    )
    verifier = StaffOIDCVerifier(
        config=settings, jwks_loader=lambda _url: {"keys": [public_jwk]})

    def token(*, omit=(), **overrides):
        claims = {
            "iss": settings.STAFF_OIDC_ISSUER,
            "aud": settings.STAFF_OIDC_AUDIENCE,
            "exp": int(time.time()) + 300,
            "staff_id": "staff-1842",
        }
        for claim in omit:
            claims.pop(claim, None)
        claims.update(overrides)
        return jwt.encode(
            claims, private_key, algorithm="RS256",
            headers={"kid": "staff-key-1"})

    return verifier, token


def test_staff_oidc_requires_pinned_asymmetric_signature_and_required_claims():
    verifier, token = _oidc_fixture()
    assert verifier.verify(token()) == "staff-1842"

    for claims in (
            {"iss": "https://attacker.example.test"},
            {"aud": "other-service"},
            {"exp": int(time.time()) - 1}):
        with pytest.raises(StaffOIDCVerificationError):
            verifier.verify(token(**claims))
    for missing in ("iss", "aud", "exp"):
        claims = {
            "iss": "https://staff.example.test",
            "aud": "finesse-staff-approvals",
            "exp": int(time.time()) + 300,
            "staff_id": "staff-1842",
        }
        with pytest.raises(StaffOIDCVerificationError):
            verifier.verify(token(omit=(missing,)))

    hs_token = jwt.encode(
        {"iss": "https://staff.example.test", "aud": "finesse-staff-approvals",
         "exp": int(time.time()) + 300, "staff_id": "staff-1842"},
        "symmetric-secret-material-long-enough-for-hs256",
        algorithm="HS256", headers={"kid": "staff-key-1"})
    with pytest.raises(StaffOIDCVerificationError):
        verifier.verify(hs_token)
    other_private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    forged_token = jwt.encode(
        {"iss": "https://staff.example.test", "aud": "finesse-staff-approvals",
         "exp": int(time.time()) + 300, "staff_id": "staff-1842"},
        other_private_key, algorithm="RS256", headers={"kid": "staff-key-1"})
    with pytest.raises(StaffOIDCVerificationError):
        verifier.verify(forged_token)


def test_staff_oidc_missing_or_symmetric_configuration_fails_closed():
    verifier, _ = _oidc_fixture(algorithm="HS256")
    with pytest.raises(StaffOIDCConfigurationError, match="asymmetric"):
        verifier.verify("not-a-token")

    config = SimpleNamespace(
        STAFF_OIDC_ISSUER="", STAFF_OIDC_AUDIENCE="",
        STAFF_OIDC_JWKS_URL="", STAFF_OIDC_STAFF_ID_CLAIM="sub",
        STAFF_OIDC_ALGORITHM="RS256")
    with pytest.raises(StaffOIDCConfigurationError):
        StaffOIDCVerifier(config=config).verify("not-a-token")


def test_staff_approval_requires_active_tenant_grant_and_audits_verified_identity(tmp_path):
    manifest = _manifest(trigger="manual", approval_required=True)
    repository, audit, scheduler, _ = _setup(tmp_path, manifest)
    job = scheduler.enqueue_manual(
        "tenant-a", manifest.pack_id, "approved_write",
        actor_sub="requester", actor_role="CEO", request_key="staff-approval")

    with pytest.raises(PermissionError, match="active tenant reviewer grant"):
        scheduler.approve_job_as_staff("tenant-a", job.id, "staff-1842")

    scheduler.grant_sastrava_reviewer(
        "tenant-b", "staff-1842", "tenant-b-admin")
    with pytest.raises(PermissionError, match="active tenant reviewer grant"):
        scheduler.approve_job_as_staff("tenant-a", job.id, "staff-1842")

    scheduler.grant_sastrava_reviewer(
        "tenant-a", "staff-1842", "tenant-a-admin")
    approved = scheduler.approve_job_as_staff("tenant-a", job.id, "staff-1842")
    assert approved.status == "queued"
    decision = next(
        item["payload"] for item in audit.list_recent("tenant-a")
        if item["payload"].get("event") == "automation.approval_decision")
    assert decision["reviewer_type"] == "sastrava"
    assert decision["reviewer_id"] == "staff-1842"
    assert audit.verify("tenant-a")

    pending = scheduler.enqueue_manual(
        "tenant-a", manifest.pack_id, "approved_write",
        actor_sub="requester", actor_role="CEO", request_key="revoked-staff-approval")
    scheduler.revoke_sastrava_reviewer(
        "tenant-a", "staff-1842", "tenant-a-admin")
    with pytest.raises(PermissionError, match="active tenant reviewer grant"):
        scheduler.reject_job_as_staff("tenant-a", pending.id, "staff-1842")
    scheduler.grant_sastrava_reviewer(
        "tenant-a", "staff-1842", "tenant-a-admin")
    rejected = scheduler.reject_job_as_staff("tenant-a", pending.id, "staff-1842")
    assert rejected.status == "rejected"
    rejection = next(
        item["payload"] for item in audit.list_recent("tenant-a")
        if item["payload"].get("event") == "automation.approval_decision"
        and item["payload"].get("job_id") == pending.id)
    assert rejection["decision"] == "rejected"
    assert rejection["reviewer_type"] == "sastrava"
    assert rejection["reviewer_id"] == "staff-1842"
    assert audit.verify("tenant-a")


def test_staff_approval_endpoint_uses_verified_oidc_and_keeps_tenant_routes(tmp_path, monkeypatch):
    import engine.sales.router_v1 as sales_router

    manifest = _manifest(trigger="manual", approval_required=True)
    repository, _, scheduler, _ = _setup(tmp_path, manifest)
    scheduler.grant_sastrava_reviewer(
        "tenant-a", "staff-1842", "tenant-a-admin")
    job = scheduler.enqueue_manual(
        "tenant-a", manifest.pack_id, "approved_write",
        actor_sub="requester", actor_role="CEO", request_key="route-staff-review")
    monkeypatch.setattr(sales_router, "automation_scheduler", scheduler)
    monkeypatch.setattr(
        sales_router.staff_oidc_verifier, "verify",
        lambda value: "staff-1842" if value == "signed-staff-token" else
        (_ for _ in ()).throw(StaffOIDCVerificationError("bad token")))
    app = FastAPI()
    app.include_router(sales_router.router)

    with TestClient(app) as client:
        assert client.post(
            f"/api/v1/automations/staff/tenant-a/jobs/{job.id}/approve").status_code == 401
        assert client.post(
            f"/api/v1/automations/staff/tenant-a/jobs/{job.id}/approve",
            headers={"Authorization": "Bearer forged"}).status_code == 401
        monkeypatch.setattr(
            sales_router.staff_oidc_verifier, "verify",
            lambda _value: (_ for _ in ()).throw(
                StaffOIDCConfigurationError("missing config")))
        assert client.post(
            f"/api/v1/automations/staff/tenant-a/jobs/{job.id}/approve",
            headers={"Authorization": "Bearer signed-staff-token"}).status_code == 503
        monkeypatch.setattr(
            sales_router.staff_oidc_verifier, "verify",
            lambda value: "staff-1842" if value == "signed-staff-token" else
            (_ for _ in ()).throw(StaffOIDCVerificationError("bad token")))
        response = client.post(
            f"/api/v1/automations/staff/tenant-a/jobs/{job.id}/approve",
            headers={"Authorization": "Bearer signed-staff-token"})

    assert response.status_code == 200
    assert response.json()["approved_by"] == "staff-1842"
    assert repository.get("jobs", "tenant-b", job.id) is None


def test_reviewer_role_and_retry_limit_fail_closed(tmp_path):
    async def unauthorized():
        from engine.sales.router_v1 import approve_automation_job

        with pytest.raises(HTTPException) as error:
            await approve_automation_job("some-job", {
                "tenant_id": "tenant-a",
                "sub": "untrusted-staff",
                "role": "Research Analyst",
                "tier": 1,
                "sastrava_staff_id": "staff-1842",
            })
        assert error.value.status_code == 403

    asyncio.run(unauthorized())

    repository = PlatformStorage(str(tmp_path / "retry.db"))
    queue = JobQueue(repository)
    job = queue.enqueue(
        tenant_id="tenant-a", actor_sub="user-a", job_type="automation_run",
        payload={"pack_id": "worker_test"}, max_retries=1)
    first = queue.fail("tenant-a", job.id, "temporary", now=10)
    assert first.status == "queued"
    assert first.available_at == 15
    second = queue.fail("tenant-a", job.id, "temporary", now=15)
    assert second.status == "dead_letter"
