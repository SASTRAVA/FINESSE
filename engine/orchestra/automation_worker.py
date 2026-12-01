"""Tenant-scoped execution for reviewed automation-pack definitions."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from typing import Any

from ..audit.pg_audit import HashChainedAuditLog
from ..auth.rbac import role_of
from ..db.storage import PlatformStorage, storage
from ..mcp import mcp
from ..mcp.base import ToolRegistry
from ..provisioning.manifest import (
    AutomationPackRegistry,
    ManifestRejected,
)
from ..provisioning.models import AutomationDefinition
from .jobs import Job, JobQueue

SCHEDULER_TENANT = "__automation_scheduler__"
_logger = logging.getLogger("finesse.automation.worker")
_SCHEDULE_INTERVALS = {"daily": 24 * 60 * 60, "weekly": 7 * 24 * 60 * 60}


def _enqueue_failure_alert(tenant_id: str, event_type: str, job_id: str,
                           status: str, attempts: int) -> None:
    try:
        from ..webhooks.failure_alerts import failure_alerts

        failure_alerts.enqueue(
            tenant_id, event_type, job_id, status=status, attempts=attempts)
    except Exception as exc:  # noqa: BLE001 - alerting must not interrupt automation work
        _logger.warning("Could not enqueue automation failure alert: %s",
                        type(exc).__name__)


class AutomationWorkerError(RuntimeError):
    pass


class AutomationScheduler:
    def __init__(
        self,
        repository: PlatformStorage = storage,
        *,
        job_queue: JobQueue | None = None,
        tool_registry: ToolRegistry = mcp,
        audit: HashChainedAuditLog | None = None,
    ):
        self.repository = repository
        self.audit = audit or HashChainedAuditLog(repository)
        self.jobs = job_queue or JobQueue(repository, self.audit)
        self.tools = tool_registry
        self.registry = AutomationPackRegistry(repository)
        self._task: asyncio.Task | None = None
        self._last_heartbeat_at: float | None = None

    @staticmethod
    def _pack_index_id(tenant_id: str, pack_id: str) -> str:
        return hashlib.sha256(f"pack\0{tenant_id}\0{pack_id}".encode()).hexdigest()

    @staticmethod
    def _run_index_id(tenant_id: str, job_id: str) -> str:
        return hashlib.sha256(f"run\0{tenant_id}\0{job_id}".encode()).hexdigest()

    def register_pack(self, tenant_id: str, pack_id: str, version: str,
                      manifest_sha256: str, automations: list[AutomationDefinition],
                      *, now: float | None = None) -> None:
        if not tenant_id or tenant_id == SCHEDULER_TENANT:
            raise ValueError("a client tenant ID is required for automation scheduling")
        current_time = time.time() if now is None else now
        record_id = self._pack_index_id(tenant_id, pack_id)
        existing = self.repository.get(
            "automation_worker_index", SCHEDULER_TENANT, record_id)
        schedule_runs: dict[str, float] = {}
        if (existing and existing.get("active_version") == version
                and existing.get("manifest_sha256") == manifest_sha256):
            schedule_runs.update(existing.get("schedule_runs", {}))
        else:
            schedule_runs = {
                automation.automation_id: current_time + _SCHEDULE_INTERVALS[automation.trigger]
                for automation in automations
                if automation.trigger in _SCHEDULE_INTERVALS
            }
        self.repository.put("automation_worker_index", SCHEDULER_TENANT, record_id, {
            "kind": "pack_schedule",
            "target_tenant_id": tenant_id,
            "pack_id": pack_id,
            "active_version": version,
            "manifest_sha256": manifest_sha256,
            "schedule_runs": schedule_runs,
            "status": "ACTIVE",
            "lease_until": 0.0,
            "updated_at": current_time,
        })

    def enqueue_manual(self, tenant_id: str, pack_id: str, automation_id: str,
                       *, actor_sub: str, actor_role: str, request_key: str) -> Job:
        automation, manifest, digest = self._resolve_active(
            tenant_id, pack_id, automation_id)
        if automation.trigger != "manual":
            raise ValueError("automation is not configured for manual execution")
        return self._enqueue(
            tenant_id, pack_id, automation, manifest.version, digest,
            actor_sub=actor_sub, actor_role=actor_role, trigger="manual",
            request_key=request_key,
        )

    def register_connector_event(self, tenant_id: str, connector_id: str,
                                 provider: str, delta_cursor: str) -> str:
        if not all((tenant_id, connector_id, provider, delta_cursor)):
            raise ValueError("tenant, connector, provider, and delta cursor are required")
        event_id = hashlib.sha256(
            f"{tenant_id}\0{connector_id}\0{provider}\0{delta_cursor}".encode()
        ).hexdigest()
        self.repository.put_if_absent(
            "automation_worker_index", SCHEDULER_TENANT,
            hashlib.sha256(f"event\0{event_id}".encode()).hexdigest(), {
                "kind": "connector_event",
                "target_tenant_id": tenant_id,
                "event_id": event_id,
                "connector_id": connector_id,
                "provider": provider,
                "delta_cursor_sha256": hashlib.sha256(
                    delta_cursor.encode()).hexdigest(),
                "status": "ACTIVE",
                "next_run_at": 0.0,
                "lease_until": 0.0,
            })
        return event_id

    def approve_job(self, tenant_id: str, job_id: str, reviewer_id: str) -> Job:
        self._validate_pending_approval(tenant_id, job_id)
        job = self.jobs.approve(tenant_id, job_id, reviewer_id)
        self._register_run(job)
        self._audit(tenant_id, {
            "event": "automation.run_approved",
            "job_id": job.id,
            "reviewer_type": "tenant",
            "reviewer_id": reviewer_id,
            "approval_audit_hash": job.approval_audit_hash,
        })
        return job

    def approve_job_as_staff(self, tenant_id: str, job_id: str,
                             verified_staff_id: str) -> Job:
        self._validate_pending_approval(tenant_id, job_id)
        job = self.jobs.approve(
            tenant_id, job_id, verified_staff_id, reviewer_type="sastrava",
            required_staff_id=verified_staff_id)
        self._register_run(job)
        self._audit(tenant_id, {
            "event": "automation.run_approved",
            "job_id": job.id,
            "reviewer_type": "sastrava",
            "reviewer_id": verified_staff_id,
            "approval_audit_hash": job.approval_audit_hash,
        })
        return job

    def reject_job(self, tenant_id: str, job_id: str, reviewer_id: str) -> Job:
        self._validate_pending_approval(tenant_id, job_id, require_active=False)
        job = self.jobs.reject(tenant_id, job_id, reviewer_id)
        self._register_run(job)
        self._audit(tenant_id, {
            "event": "automation.run_rejected",
            "job_id": job.id,
            "reviewer_type": "tenant",
            "reviewer_id": reviewer_id,
            "rejection_audit_hash": job.rejection_audit_hash,
        })
        return job

    def reject_job_as_staff(self, tenant_id: str, job_id: str,
                            verified_staff_id: str) -> Job:
        self._validate_pending_approval(tenant_id, job_id, require_active=False)
        job = self.jobs.reject(
            tenant_id, job_id, verified_staff_id, reviewer_type="sastrava",
            required_staff_id=verified_staff_id)
        self._register_run(job)
        self._audit(tenant_id, {
            "event": "automation.run_rejected",
            "job_id": job.id,
            "reviewer_type": "sastrava",
            "reviewer_id": verified_staff_id,
            "rejection_audit_hash": job.rejection_audit_hash,
        })
        return job

    def _validate_pending_approval(self, tenant_id: str, job_id: str, *,
                                   require_active: bool = True) -> None:
        job = self.jobs.get(tenant_id, job_id)
        if job is None:
            raise KeyError("job not found")
        if job.job_type != "automation_run" or job.status != "PENDING_APPROVAL":
            raise ValueError("job is not a pending automation approval")
        if not require_active:
            return
        automation, manifest, digest = self._resolve_active(
            tenant_id, str(job.payload.get("pack_id", "")),
            str(job.payload.get("automation_id", "")))
        if (not automation.approval_required
                or manifest.version != job.payload.get("manifest_version")
                or digest != job.payload.get("manifest_sha256")):
            raise ManifestRejected("approval request no longer matches the active manifest")

    def grant_sastrava_reviewer(self, tenant_id: str, staff_id: str,
                                granted_by: str) -> dict:
        if (not staff_id or not staff_id.strip() or len(staff_id) > 256
                or any(ord(char) < 32 or ord(char) == 127 for char in staff_id)
                or not granted_by):
            raise ValueError("staff ID and tenant administrator are required")
        record_id = hashlib.sha256(staff_id.encode("utf-8")).hexdigest()
        current_time = time.time()
        with self.repository.transaction(tenant_id) as connection:
            suffix = " FOR UPDATE" if self.repository._is_postgres else ""
            row = connection.execute(self.repository._sql(
                'SELECT data_json FROM "automation_reviewer_grants" '
                "WHERE tenant_id=? AND record_id=?" + suffix),
                (tenant_id, record_id)).fetchone()
            current = self.repository._decode(row["data_json"]) if row else None
            if current and current.get("status") == "ACTIVE":
                return current
            audit = self.audit.append_in_transaction(tenant_id, {
                "event": "automation.sastrava_reviewer_granted",
                "staff_id": staff_id,
                "granted_by": granted_by,
                "approval_scope": ["approve_pending_runs", "reject_pending_runs"],
            }, connection)
            record = {
                "staff_id": staff_id,
                "status": "ACTIVE",
                "granted_by": granted_by,
                "granted_at": current_time,
                "revoked_by": "",
                "revoked_at": 0.0,
                "grant_audit_hash": audit["event_hash"],
            }
            self._write_record_locked(
                connection, "automation_reviewer_grants", tenant_id, record_id, record)
        return record

    def revoke_sastrava_reviewer(self, tenant_id: str, staff_id: str,
                                 revoked_by: str) -> dict:
        if (not staff_id or not staff_id.strip()
                or any(ord(char) < 32 or ord(char) == 127 for char in staff_id)
                or not revoked_by):
            raise ValueError("staff ID and tenant administrator are required")
        record_id = hashlib.sha256(staff_id.encode("utf-8")).hexdigest()
        with self.repository.transaction(tenant_id) as connection:
            suffix = " FOR UPDATE" if self.repository._is_postgres else ""
            row = connection.execute(self.repository._sql(
                'SELECT data_json FROM "automation_reviewer_grants" '
                "WHERE tenant_id=? AND record_id=?" + suffix),
                (tenant_id, record_id)).fetchone()
            record = self.repository._decode(row["data_json"]) if row else None
            if record is None or record.get("status") != "ACTIVE":
                raise KeyError("active reviewer grant not found")
            audit = self.audit.append_in_transaction(tenant_id, {
                "event": "automation.sastrava_reviewer_revoked",
                "staff_id": staff_id,
                "revoked_by": revoked_by,
                "approval_scope": ["approve_pending_runs", "reject_pending_runs"],
            }, connection)
            record.update({
                "status": "REVOKED",
                "revoked_by": revoked_by,
                "revoked_at": time.time(),
                "revocation_audit_hash": audit["event_hash"],
            })
            self._write_record_locked(
                connection, "automation_reviewer_grants", tenant_id, record_id, record)
        return record

    def list_sastrava_reviewer_grants(self, tenant_id: str) -> list[dict]:
        return self.repository.list("automation_reviewer_grants", tenant_id, limit=1000)

    async def run_due(self, *, now: float | None = None) -> int:
        current_time = time.time() if now is None else now
        processed = await self._run_due_schedules(current_time)
        processed += await self._run_due_events(current_time)
        after = ""
        while True:
            page = self.repository.list_items_page(
                "automation_worker_index", SCHEDULER_TENANT,
                after_record_id=after, limit=500)
            if not page:
                break
            for record_id, record in page:
                after = record_id
                if (record.get("kind") == "run"
                        and await self._run_indexed_job(record_id, current_time)):
                    processed += 1
            if len(page) < 500:
                break
        return processed

    async def _run_due_schedules(self, now: float) -> int:
        processed = 0
        after = ""
        while True:
            page = self.repository.list_items_page(
                "automation_worker_index", SCHEDULER_TENANT,
                after_record_id=after, limit=500)
            if not page:
                break
            for record_id, record in page:
                after = record_id
                if record.get("kind") == "pack_schedule":
                    processed += await self._run_schedule(record_id, now)
            if len(page) < 500:
                break
        return processed

    async def _run_due_events(self, now: float) -> int:
        processed = 0
        after = ""
        while True:
            page = self.repository.list_items_page(
                "automation_worker_index", SCHEDULER_TENANT,
                after_record_id=after, limit=500)
            if not page:
                break
            for record_id, record in page:
                after = record_id
                if record.get("kind") == "connector_event":
                    processed += await self._run_connector_event(record_id, now)
            if len(page) < 500:
                break
        return processed

    async def _run_connector_event(self, record_id: str, now: float) -> int:
        event = self._claim_index(record_id, now, kind="connector_event")
        if event is None:
            return 0
        tenant_id = event["target_tenant_id"]
        queued = 0
        try:
            after_pack = ""
            while True:
                page = self.repository.list_items_page(
                    "tenant_automation_pack_pins", tenant_id,
                    after_record_id=after_pack, limit=500)
                if not page:
                    break
                for pack_id, _ in page:
                    after_pack = pack_id
                    queued += self._enqueue_event_for_pack(tenant_id, pack_id, event)
                if len(page) < 500:
                    break
            event["status"] = "COMPLETE"
            event["lease_until"] = 0.0
            event["processed_at"] = now
            self.repository.put("automation_worker_index", SCHEDULER_TENANT,
                                record_id, event)
            self._audit(tenant_id, {
                "event": "automation.connector_event_processed",
                "event_id": event["event_id"],
                "connector_id": event["connector_id"],
                "provider": event["provider"],
                "jobs_enqueued": queued,
            })
            return queued
        except Exception:
            self._release_index(record_id, event, now)
            raise

    def _enqueue_event_for_pack(self, tenant_id: str, pack_id: str,
                                event: dict) -> int:
        try:
            manifest = self.registry.get_active(tenant_id, pack_id)
        except ManifestRejected as exc:
            self._audit(tenant_id, {
                "event": "automation.connector_event_skipped",
                "event_id": event["event_id"],
                "pack_id": pack_id,
                "reason": type(exc).__name__,
            })
            return 0
        if manifest is None:
            return 0
        pack_record = self.repository.get(
            "tenant_automation_packs", tenant_id,
            f"{pack_id}:{manifest.version}")
        if pack_record is None:
            return 0
        queued = 0
        for automation in manifest.automations:
            if automation.trigger != "connector_event":
                continue
            self._enqueue(
                tenant_id, pack_id, automation, manifest.version,
                pack_record["manifest_sha256"],
                actor_sub="automation-scheduler",
                actor_role="Research Analyst",
                trigger="connector_event",
                request_key=(
                    f"connector:{event['event_id']}:{pack_id}:"
                    f"{automation.automation_id}"),
                trigger_context={
                    "event_id": event["event_id"],
                    "connector_id": event["connector_id"],
                    "provider": event["provider"],
                    "delta_cursor_sha256": event["delta_cursor_sha256"],
                },
            )
            queued += 1
        return queued

    async def _run_schedule(self, record_id: str, now: float) -> int:
        index = self._claim_index(record_id, now, kind="pack_schedule")
        if index is None:
            return 0
        tenant_id = index["target_tenant_id"]
        pack_id = index["pack_id"]
        try:
            manifest = self.registry.get_active(tenant_id, pack_id)
            if manifest is None:
                self._pause_index(record_id, "active_manifest_missing", now)
                return 0
            pack_record = self.repository.get(
                "tenant_automation_packs", tenant_id,
                f"{pack_id}:{manifest.version}")
            if pack_record is None:
                self._pause_index(record_id, "active_manifest_missing", now)
                return 0
            if (manifest.version != index.get("active_version")
                    or pack_record["manifest_sha256"] != index.get("manifest_sha256")):
                self.register_pack(
                    tenant_id, pack_id, manifest.version, pack_record["manifest_sha256"],
                    manifest.automations, now=now)
                return 0
            schedule_runs = dict(index.get("schedule_runs", {}))
            by_id = {item.automation_id: item for item in manifest.automations}
            due_ids = sorted(
                item_id for item_id, due_at in schedule_runs.items()
                if float(due_at) <= now)
            queued = 0
            for automation_id in due_ids:
                automation = by_id.get(automation_id)
                if automation is None or automation.trigger not in _SCHEDULE_INTERVALS:
                    schedule_runs.pop(automation_id, None)
                    continue
                scheduled_at = float(schedule_runs[automation_id])
                self._enqueue(
                    tenant_id, pack_id, automation, manifest.version,
                    pack_record["manifest_sha256"],
                    actor_sub="automation-scheduler",
                    actor_role="Research Analyst",
                    trigger=automation.trigger,
                    request_key=(
                        f"schedule:{pack_id}:{automation_id}:{int(scheduled_at)}"),
                )
                schedule_runs[automation_id] = now + _SCHEDULE_INTERVALS[automation.trigger]
                queued += 1
            index["schedule_runs"] = schedule_runs
            index["lease_until"] = 0.0
            index["updated_at"] = now
            self.repository.put("automation_worker_index", SCHEDULER_TENANT,
                                record_id, index)
            return queued
        except ManifestRejected as exc:
            self._pause_index(record_id, type(exc).__name__, now)
            self._audit(tenant_id, {
                "event": "automation.schedule_paused",
                "pack_id": pack_id,
                "reason": type(exc).__name__,
            })
            return 0
        except Exception:
            self._release_index(record_id, index, now)
            raise

    async def _run_indexed_job(self, record_id: str, now: float) -> bool:
        index = self._claim_index(record_id, now, kind="run")
        if index is None:
            return False
        tenant_id, job_id = index["target_tenant_id"], index["job_id"]
        job = self.jobs.get(tenant_id, job_id)
        if job is None:
            self._pause_index(record_id, "job_record_missing", now)
            return False
        if job.status == "PENDING_APPROVAL":
            index["status"] = "WAITING_APPROVAL"
            index["lease_until"] = 0.0
            self.repository.put("automation_worker_index", SCHEDULER_TENANT,
                                record_id, index)
            return False
        if job.status not in {"queued", "running"}:
            index["status"] = "COMPLETE"
            index["lease_until"] = 0.0
            self.repository.put("automation_worker_index", SCHEDULER_TENANT,
                                record_id, index)
            return False
        if job.status == "running" and job.lease_until > now:
            self._release_index(record_id, index, now)
            return False
        claimed = self.jobs.claim(tenant_id, job_id, now=now, lease_seconds=900)
        if claimed is None:
            self._release_index(record_id, index, now)
            return False
        try:
            await self._execute(claimed)
        except ManifestRejected as exc:
            failed = self.jobs.fail(
                tenant_id, job_id, type(exc).__name__,
                policy_or_validation=True, now=now)
            self._audit(tenant_id, {
                "event": "automation.run_dead_lettered",
                "job_id": job_id,
                "reason": type(exc).__name__,
            })
            self._update_run_index(record_id, failed, now)
            _enqueue_failure_alert(
                tenant_id, "automation.dead_letter", job_id,
                failed.status, failed.attempts)
        except _AmbiguousSideEffect as exc:
            failed = self.jobs.require_reconciliation(
                tenant_id, job_id, str(exc), now=now)
            self._audit(tenant_id, {
                "event": "automation.run_needs_reconciliation",
                "job_id": job_id,
                "reason": type(exc).__name__,
            })
            self._update_run_index(record_id, failed, now)
            _enqueue_failure_alert(
                tenant_id, "automation.needs_reconciliation", job_id,
                failed.status, failed.attempts)
        except AutomationWorkerError as exc:
            failed = self.jobs.fail(
                tenant_id, job_id, "read-only automation capability failed", now=now)
            self._audit(tenant_id, {
                "event": "automation.run_retry_scheduled"
                if failed.status == "queued" else "automation.run_dead_lettered",
                "job_id": job_id,
                "attempt": failed.attempts,
                "available_at": failed.available_at,
                "reason": type(exc).__name__,
            })
            self._update_run_index(record_id, failed, now)
            if failed.status == "dead_letter":
                _enqueue_failure_alert(
                    tenant_id, "automation.dead_letter", job_id,
                    failed.status, failed.attempts)
        except Exception as exc:
            _logger.exception("Automation run failed unexpectedly for job %s", job_id)
            if self._has_uncertain_write(claimed):
                failed = self.jobs.require_reconciliation(
                    tenant_id, job_id, "worker failure after a write dispatch may have begun",
                    now=now)
                self._audit(tenant_id, {
                    "event": "automation.run_needs_reconciliation",
                    "job_id": job_id,
                    "reason": type(exc).__name__,
                })
                _enqueue_failure_alert(
                    tenant_id, "automation.needs_reconciliation", job_id,
                    failed.status, failed.attempts)
            else:
                failed = self.jobs.fail(
                    tenant_id, job_id, "worker execution failed", now=now)
                self._audit(tenant_id, {
                    "event": "automation.run_retry_scheduled"
                    if failed.status == "queued" else "automation.run_dead_lettered",
                    "job_id": job_id,
                    "attempt": failed.attempts,
                    "available_at": failed.available_at,
                    "reason": type(exc).__name__,
                })
                if failed.status == "dead_letter":
                    _enqueue_failure_alert(
                        tenant_id, "automation.dead_letter", job_id,
                        failed.status, failed.attempts)
            self._update_run_index(record_id, failed, now)
        else:
            completed = self.jobs.complete(tenant_id, job_id, now=now)
            self._update_run_index(record_id, completed, now)
        return True

    async def _execute(self, job: Job) -> None:
        tenant_id = job.tenant_id
        payload = job.payload
        pack_id = str(payload.get("pack_id", ""))
        automation_id = str(payload.get("automation_id", ""))
        manifest = self.registry.get_active(tenant_id, pack_id)
        if manifest is None:
            raise ManifestRejected("active automation pack is missing")
        pack_record = self.repository.get(
            "tenant_automation_packs", tenant_id, f"{pack_id}:{manifest.version}")
        if (pack_record is None
                or manifest.version != payload.get("manifest_version")
                or pack_record.get("manifest_sha256") != payload.get("manifest_sha256")):
            raise ManifestRejected("automation pack changed after this run was queued")
        automation = next(
            (item for item in manifest.automations
             if item.automation_id == automation_id), None)
        if automation is None or automation.trigger != payload.get("trigger"):
            raise ManifestRejected("automation is not in the active manifest")
        if automation.approval_required and (
                not job.approved_by or not job.approval_audit_hash):
            raise ManifestRejected("approval is missing or not audit-confirmed")
        if not automation.approval_required and job.approved_by:
            raise ManifestRejected("unexpected approval metadata")
        self._audit(tenant_id, {
            "event": "automation.run_started",
            "job_id": job.id,
            "pack_id": pack_id,
            "manifest_version": manifest.version,
            "manifest_sha256": pack_record["manifest_sha256"],
            "automation_id": automation_id,
            "actor_id": job.actor_sub,
            "approved_by": job.approved_by or None,
        })
        actor_role = str(payload.get("actor_role", ""))
        lane = role_of(actor_role).lane
        for step_number, step in enumerate(automation.steps):
            tool = self.tools.get(step.capability)
            if tool is None:
                raise ManifestRejected("automation capability is no longer registered")
            if tool.write and not automation.approval_required:
                raise ManifestRejected("write capability is missing an approval gate")
            effect_id = hashlib.sha256(
                f"{tenant_id}\0{job.id}\0{step_number}".encode()).hexdigest()
            effect = self.repository.get("automation_effects", tenant_id, effect_id)
            if effect and effect.get("status") == "COMPLETED":
                continue
            if effect and effect.get("status") == "STARTED" and tool.write:
                raise _AmbiguousSideEffect(
                    "write step outcome is unknown; automatic retry is disabled")
            self.repository.put("automation_effects", tenant_id, effect_id, {
                "job_id": job.id,
                "step_number": step_number,
                "capability": step.capability,
                "idempotency_key": effect_id,
                "status": "STARTED",
                "started_at": time.time(),
            })
            actor = job.approved_by if tool.write else job.actor_sub
            try:
                result = await self.tools.dispatch(
                    step.capability,
                    dict(step.inputs),
                    lane=lane,
                    actor=actor,
                    approve_writes=bool(tool.write and job.approved_by),
                    user_id=job.actor_sub,
                    user_role=actor_role,
                    tenant_id=tenant_id,
                    idempotency_key=effect_id,
                )
            except Exception as exc:
                if tool.write:
                    self._mark_effect(effect_id, tenant_id, "UNKNOWN", exc)
                    raise _AmbiguousSideEffect(
                        "write step raised after dispatch; manual reconciliation required") from exc
                self._mark_effect(effect_id, tenant_id, "FAILED", exc)
                raise AutomationWorkerError("read-only capability failed") from exc
            if not result.ok or result.needs_human:
                if tool.write:
                    self._mark_effect(effect_id, tenant_id, "UNKNOWN", result.error)
                    raise _AmbiguousSideEffect(
                        "write step returned an uncertain outcome; automatic retry is disabled")
                self._mark_effect(effect_id, tenant_id, "FAILED", result.error)
                raise AutomationWorkerError(
                    result.error or "read-only capability failed")
            result_digest = hashlib.sha256(json.dumps(
                result.data, sort_keys=True, default=str, separators=(",", ":")
            ).encode()).hexdigest()
            try:
                self._audit(tenant_id, {
                    "event": "automation.step_completed",
                    "job_id": job.id,
                    "step_number": step_number,
                    "capability": step.capability,
                    "result_sha256": result_digest,
                    "idempotency_key": effect_id,
                })
            except Exception:
                self._mark_effect(effect_id, tenant_id, "UNKNOWN",
                                  "audit persistence failed after dispatch")
                raise
            self.repository.put("automation_effects", tenant_id, effect_id, {
                "job_id": job.id,
                "step_number": step_number,
                "capability": step.capability,
                "idempotency_key": effect_id,
                "status": "COMPLETED",
                "result_sha256": result_digest,
                "completed_at": time.time(),
            })

    def _enqueue(self, tenant_id: str, pack_id: str,
                 automation: AutomationDefinition, version: str, digest: str, *,
                 actor_sub: str, actor_role: str, trigger: str,
                 request_key: str, trigger_context: dict | None = None) -> Job:
        payload = {
            "pack_id": pack_id,
            "automation_id": automation.automation_id,
            "manifest_version": version,
            "manifest_sha256": digest,
            "actor_role": actor_role,
            "trigger": trigger,
        }
        if trigger_context is not None:
            payload["event"] = dict(trigger_context)
        job = self.jobs.enqueue(
            tenant_id=tenant_id,
            actor_sub=actor_sub,
            job_type="automation_run",
            payload=payload,
            request_key=request_key,
            status="PENDING_APPROVAL" if automation.approval_required else "queued",
        )
        self._audit(tenant_id, {
            "event": "automation.run_enqueued",
            "job_id": job.id,
            "pack_id": pack_id,
            "automation_id": automation.automation_id,
            "trigger": trigger,
            "actor_id": actor_sub,
        })
        self._register_run(job)
        return job

    def _resolve_active(self, tenant_id: str, pack_id: str,
                        automation_id: str):
        manifest = self.registry.get_active(tenant_id, pack_id)
        if manifest is None:
            raise KeyError("active automation pack not found")
        automation = next(
            (item for item in manifest.automations
             if item.automation_id == automation_id), None)
        if automation is None:
            raise KeyError("automation not found in the active manifest")
        pack_record = self.repository.get(
            "tenant_automation_packs", tenant_id, f"{pack_id}:{manifest.version}")
        if pack_record is None:
            raise ManifestRejected("active automation pack disappeared")
        return automation, manifest, pack_record["manifest_sha256"]

    def _register_run(self, job: Job) -> None:
        record_id = self._run_index_id(job.tenant_id, job.id)
        prior = self.repository.get(
            "automation_worker_index", SCHEDULER_TENANT, record_id) or {}
        if job.status == "PENDING_APPROVAL":
            status = "WAITING_APPROVAL"
        elif job.status in {"queued", "running"} or prior.get("status") == "ACTIVE":
            status = "ACTIVE"
        else:
            status = "COMPLETE"
        self.repository.put("automation_worker_index", SCHEDULER_TENANT, record_id, {
            "kind": "run",
            "target_tenant_id": job.tenant_id,
            "job_id": job.id,
            "status": status,
            "next_run_at": job.available_at,
            "lease_until": 0.0,
        })

    def _claim_index(self, record_id: str, now: float, *, kind: str) -> dict | None:
        with self.repository.transaction(SCHEDULER_TENANT) as connection:
            suffix = " FOR UPDATE" if self.repository._is_postgres else ""
            row = connection.execute(self.repository._sql(
                'SELECT data_json FROM "automation_worker_index" '
                "WHERE tenant_id=? AND record_id=?" + suffix),
                (SCHEDULER_TENANT, record_id)).fetchone()
            if row is None:
                return None
            record = self.repository._decode(row["data_json"])
            if record.get("kind") != kind or record.get("status") != "ACTIVE":
                return None
            due = (
                any(float(value) <= now for value in record.get("schedule_runs", {}).values())
                if kind == "pack_schedule"
                else record.get("next_run_at", 0) <= now
            )
            if not due or record.get("lease_until", 0) > now:
                return None
            record["lease_until"] = now + 900
            update = ('UPDATE "automation_worker_index" SET data_json=?, updated_at=? '
                      "WHERE tenant_id=? AND record_id=?")
            if self.repository._is_postgres:
                update = update.replace("data_json=?", "data_json=?::jsonb")
            connection.execute(self.repository._sql(update), (
                json.dumps(record, separators=(",", ":")), now,
                SCHEDULER_TENANT, record_id))
            return record

    def _release_index(self, record_id: str, record: dict, now: float) -> None:
        record["lease_until"] = 0.0
        record["updated_at"] = now
        self.repository.put("automation_worker_index", SCHEDULER_TENANT,
                            record_id, record)

    def _pause_index(self, record_id: str, reason: str, now: float) -> None:
        record = self.repository.get(
            "automation_worker_index", SCHEDULER_TENANT, record_id)
        if record is None:
            return
        record.update({
            "status": "PAUSED_ERROR",
            "last_error": reason,
            "lease_until": 0.0,
            "updated_at": now,
        })
        self.repository.put("automation_worker_index", SCHEDULER_TENANT,
                            record_id, record)

    def _update_run_index(self, record_id: str, job: Job, now: float) -> None:
        record = self.repository.get(
            "automation_worker_index", SCHEDULER_TENANT, record_id)
        if record is None:
            return
        active = job.status == "queued"
        record.update({
            "status": "ACTIVE" if active else "COMPLETE",
            "next_run_at": job.available_at,
            "lease_until": 0.0,
            "last_error": job.error or None,
            "updated_at": now,
        })
        self.repository.put("automation_worker_index", SCHEDULER_TENANT,
                            record_id, record)

    def _mark_effect(self, effect_id: str, tenant_id: str,
                     status: str, error: Any) -> None:
        record = self.repository.get("automation_effects", tenant_id, effect_id) or {}
        record.update({
            "status": status,
            "error_type": type(error).__name__ if error is not None else "unknown",
            "updated_at": time.time(),
        })
        self.repository.put("automation_effects", tenant_id, effect_id, record)

    def _has_uncertain_write(self, job: Job) -> bool:
        try:
            manifest = self.registry.get_active(
                job.tenant_id, str(job.payload.get("pack_id", "")))
            if manifest is None:
                return False
            automation = next(
                item for item in manifest.automations
                if item.automation_id == job.payload.get("automation_id"))
            for step_number, step in enumerate(automation.steps):
                tool = self.tools.get(step.capability)
                if tool is None or not tool.write:
                    continue
                effect_id = hashlib.sha256(
                    f"{job.tenant_id}\0{job.id}\0{step_number}".encode()).hexdigest()
                effect = self.repository.get(
                    "automation_effects", job.tenant_id, effect_id)
                if effect and effect.get("status") in {"STARTED", "UNKNOWN"}:
                    return True
        except (ManifestRejected, StopIteration):
            return False
        return False

    def _audit(self, tenant_id: str, payload: dict) -> dict:
        return self.audit.append(tenant_id, payload)

    def _write_record_locked(self, connection, table: str, tenant_id: str,
                             record_id: str, value: dict) -> None:
        now = time.time()
        payload = dict(value)
        payload["tenant_id"] = tenant_id
        statement = (
            f'INSERT INTO "{table}" '
            "(tenant_id, record_id, data_json, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?) ON CONFLICT(tenant_id, record_id) "
            "DO UPDATE SET data_json=excluded.data_json, updated_at=excluded.updated_at"
        )
        if self.repository._is_postgres:
            statement = statement.replace("VALUES (?, ?, ?, ?, ?)",
                                          "VALUES (?, ?, ?::jsonb, ?, ?)")
        connection.execute(self.repository._sql(statement), (
            tenant_id, record_id, json.dumps(payload, separators=(",", ":")), now, now))

    async def run_forever(self) -> None:
        while True:
            try:
                await self.run_due()
            except asyncio.CancelledError:
                raise
            except Exception:
                _logger.exception("Automation worker tick failed")
            finally:
                self._last_heartbeat_at = time.monotonic()
            await asyncio.sleep(10)

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._last_heartbeat_at = time.monotonic()
            self._task = asyncio.create_task(self.run_forever())

    def health_status(self) -> dict[str, bool]:
        running = self._task is not None and not self._task.done()
        heartbeat = self._last_heartbeat_at
        fresh = heartbeat is not None and time.monotonic() - heartbeat <= 30
        return {"running": running, "heartbeat_fresh": fresh}

    async def stop(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            pass
        self._task = None
        self._last_heartbeat_at = None


class _AmbiguousSideEffect(AutomationWorkerError):
    pass


automation_scheduler = AutomationScheduler()
