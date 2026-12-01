from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from engine.audit.pg_audit import HashChainedAuditLog
from engine.db.storage import PlatformStorage
from engine.mcp.base import ToolResult
from engine.orchestra.automation_worker import AutomationScheduler
from engine.orchestra.jobs import JobQueue
from engine.provisioning.manifest import AutomationPackRegistry, ManifestRejected
from engine.provisioning.models import AutomationPackManifest, TenantBusinessProfile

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


def test_write_job_waits_for_tenant_approval_and_never_retries_uncertain_side_effect(tmp_path):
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
    assert grant["usable"] is False
    assert scheduler.list_sastrava_reviewer_grants("tenant-a")[0]["staff_id"] == "staff-1842"
    grant_event = next(
        item["payload"] for item in audit.list_recent("tenant-a")
        if item["payload"].get("event") == "automation.sastrava_reviewer_granted")
    assert grant_event["staff_id"] == "staff-1842"
    revoked = scheduler.revoke_sastrava_reviewer(
        "tenant-a", "staff-1842", "tenant-ceo@example.test")
    assert revoked["status"] == "REVOKED"
    assert audit.verify("tenant-a")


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
