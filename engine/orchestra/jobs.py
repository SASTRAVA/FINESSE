"""Deterministic idempotent job records with bounded retry and DLQ semantics."""
from __future__ import annotations

import hashlib
import json
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field

from ..db.storage import PlatformStorage, storage


def _canonical_hash(value: dict) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


@dataclass
class Job:
    id: str
    tenant_id: str
    actor_sub: str
    job_type: str
    idempotency_key: str
    payload: dict
    status: str = "queued"
    progress: float = 0.0
    attempts: int = 0
    max_retries: int = 3
    error: str = ""
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    available_at: float = field(default_factory=time.time)
    lease_until: float = 0.0
    approved_by: str = ""
    approved_at: float = 0.0
    approval_audit_hash: str = ""
    rejected_by: str = ""
    rejected_at: float = 0.0
    rejection_audit_hash: str = ""
    completion_audit_hash: str = ""


class JobQueue:
    def __init__(self, repository: PlatformStorage = storage, audit_log=None):
        self.repository = repository
        if audit_log is None:
            from ..audit.pg_audit import HashChainedAuditLog
            audit_log = HashChainedAuditLog(repository)
        self.audit_log = audit_log
        self._lock = threading.RLock()

    @staticmethod
    def idempotency_key(tenant_id: str, actor_sub: str, job_type: str,
                        payload: dict, request_key: str | None = None) -> str:
        material = json.dumps(
            [tenant_id, actor_sub, job_type, request_key, _canonical_hash(payload)],
            separators=(",", ":"), ensure_ascii=True)
        return hashlib.sha256(material.encode("utf-8")).hexdigest()

    def enqueue(self, *, tenant_id: str, actor_sub: str, job_type: str,
                payload: dict, max_retries: int = 3, request_key: str | None = None,
                status: str = "queued", available_at: float | None = None) -> Job:
        from ..telemetry import span
        if not all((tenant_id, actor_sub, job_type)):
            raise ValueError("tenant_id, actor_sub, and job_type are required")
        if not 0 <= max_retries <= 3:
            raise ValueError("max_retries must be between 0 and 3")
        if status not in {"queued", "PENDING_APPROVAL"}:
            raise ValueError("new jobs must be queued or pending approval")
        if request_key is not None and (
                not isinstance(request_key, str) or not request_key.strip()
                or len(request_key) > 256):
            raise ValueError("request_key must be a non-empty string of at most 256 characters")
        key = self.idempotency_key(
            tenant_id, actor_sub, job_type, payload, request_key=request_key)
        with span("finesse.job.enqueue", tenant_id=tenant_id, job_type=job_type), self._lock:
            job_id = uuid.uuid5(uuid.NAMESPACE_URL, f"finesse:{tenant_id}:{key}").hex
            existing = self.repository.get("jobs", tenant_id, job_id)
            if existing is not None:
                return Job(**existing)
            job = Job(
                job_id, tenant_id, actor_sub, job_type, key, dict(payload),
                status=status, max_retries=max_retries,
                available_at=time.time() if available_at is None else available_at)
            if not self.repository.put_if_absent(
                    "jobs", tenant_id, job.id, asdict(job)):
                existing = self.repository.get("jobs", tenant_id, job.id)
                if existing is None:
                    raise RuntimeError("idempotent job reservation disappeared")
                return Job(**existing)
            return job

    def get(self, tenant_id: str, job_id: str) -> Job | None:
        record = self.repository.get("jobs", tenant_id, job_id)
        return Job(**record) if record else None

    def update_progress(self, tenant_id: str, job_id: str, progress: float) -> Job:
        if not 0 <= progress <= 1:
            raise ValueError("progress must be between 0 and 1")
        job = self.get(tenant_id, job_id)
        if job is None:
            raise KeyError("job not found")
        if job.status in {"cancelled", "dead_letter", "completed"}:
            raise ValueError(f"cannot update a {job.status} job")
        job.progress = progress
        job.status = "running"
        job.updated_at = time.time()
        self.repository.put("jobs", tenant_id, job.id, asdict(job))
        return job

    def claim(self, tenant_id: str, job_id: str, *, now: float | None = None,
              lease_seconds: int = 300) -> Job | None:
        if lease_seconds < 1 or lease_seconds > 3600:
            raise ValueError("lease_seconds must be between 1 and 3600")
        current_time = time.time() if now is None else now
        with self.repository.transaction(tenant_id) as connection:
            suffix = " FOR UPDATE" if self.repository._is_postgres else ""
            row = connection.execute(self.repository._sql(
                'SELECT data_json FROM "jobs" WHERE tenant_id=? AND record_id=?' + suffix),
                (tenant_id, job_id)).fetchone()
            if row is None:
                return None
            job = Job(**self.repository._decode(row["data_json"]))
            eligible = (job.status == "queued" and job.available_at <= current_time)
            expired = (job.status == "running" and job.lease_until <= current_time)
            if (not (eligible or expired) or job.lease_until > current_time):
                return None
            job.status = "running"
            job.lease_until = current_time + lease_seconds
            job.updated_at = current_time
            self._write_locked(connection, job)
        return job

    def complete(self, tenant_id: str, job_id: str, *, now: float | None = None) -> Job:
        current_time = time.time() if now is None else now
        with self.repository.transaction(tenant_id) as connection:
            suffix = " FOR UPDATE" if self.repository._is_postgres else ""
            row = connection.execute(self.repository._sql(
                'SELECT data_json FROM "jobs" WHERE tenant_id=? AND record_id=?' + suffix),
                (tenant_id, job_id)).fetchone()
            if row is None:
                raise KeyError("job not found")
            job = Job(**self.repository._decode(row["data_json"]))
            if job.status not in {"running", "queued"}:
                raise ValueError(f"cannot complete a {job.status} job")
            audit = self.audit_log.append_in_transaction(
                tenant_id, {
                    "event": "automation.run_completed",
                    "job_id": job.id,
                    "pack_id": job.payload.get("pack_id"),
                    "automation_id": job.payload.get("automation_id"),
                }, connection)
            job.status = "completed"
            job.progress = 1.0
            job.lease_until = 0
            job.completion_audit_hash = audit["event_hash"]
            job.updated_at = current_time
            self._write_locked(connection, job)
        return job

    def require_reconciliation(self, tenant_id: str, job_id: str, error: str,
                               *, now: float | None = None) -> Job:
        job = self.get(tenant_id, job_id)
        if job is None:
            raise KeyError("job not found")
        job.status = "needs_reconciliation"
        job.error = error[:500]
        job.lease_until = 0
        job.updated_at = time.time() if now is None else now
        self.repository.put("jobs", tenant_id, job.id, asdict(job))
        return job

    def approve(self, tenant_id: str, job_id: str, reviewer_id: str, *,
                reviewer_type: str = "tenant", required_staff_id: str | None = None,
                now: float | None = None) -> Job:
        if not reviewer_id.strip():
            raise ValueError("reviewer identity is required")
        current_time = time.time() if now is None else now
        with self.repository.transaction(tenant_id) as connection:
            suffix = " FOR UPDATE" if self.repository._is_postgres else ""
            if required_staff_id is not None:
                self._require_active_staff_grant(
                    connection, tenant_id, required_staff_id, suffix)
            row = connection.execute(self.repository._sql(
                'SELECT data_json FROM "jobs" WHERE tenant_id=? AND record_id=?' + suffix),
                (tenant_id, job_id)).fetchone()
            if row is None:
                raise KeyError("job not found")
            job = Job(**self.repository._decode(row["data_json"]))
            if job.status != "PENDING_APPROVAL":
                raise ValueError("job is not pending approval")
            audit = self.audit_log.append_in_transaction(
                tenant_id, {
                    "event": "automation.approval_decision",
                    "job_id": job.id,
                    "decision": "approved",
                    "reviewer_type": reviewer_type,
                    "reviewer_id": reviewer_id,
                }, connection)
            job.status = "queued"
            job.approved_by = reviewer_id
            job.approved_at = current_time
            job.approval_audit_hash = audit["event_hash"]
            job.available_at = current_time
            job.updated_at = current_time
            self._write_locked(connection, job)
        return job

    def reject(self, tenant_id: str, job_id: str, reviewer_id: str, *,
               reviewer_type: str = "tenant", required_staff_id: str | None = None,
               now: float | None = None) -> Job:
        if not reviewer_id.strip():
            raise ValueError("reviewer identity is required")
        current_time = time.time() if now is None else now
        with self.repository.transaction(tenant_id) as connection:
            suffix = " FOR UPDATE" if self.repository._is_postgres else ""
            if required_staff_id is not None:
                self._require_active_staff_grant(
                    connection, tenant_id, required_staff_id, suffix)
            row = connection.execute(self.repository._sql(
                'SELECT data_json FROM "jobs" WHERE tenant_id=? AND record_id=?' + suffix),
                (tenant_id, job_id)).fetchone()
            if row is None:
                raise KeyError("job not found")
            job = Job(**self.repository._decode(row["data_json"]))
            if job.status != "PENDING_APPROVAL":
                raise ValueError("job is not pending approval")
            audit = self.audit_log.append_in_transaction(
                tenant_id, {
                    "event": "automation.approval_decision",
                    "job_id": job.id,
                    "decision": "rejected",
                    "reviewer_type": reviewer_type,
                    "reviewer_id": reviewer_id,
                }, connection)
            job.status = "rejected"
            job.rejected_by = reviewer_id
            job.rejected_at = current_time
            job.rejection_audit_hash = audit["event_hash"]
            job.updated_at = current_time
            self._write_locked(connection, job)
        return job

    def _require_active_staff_grant(self, connection, tenant_id: str,
                                    staff_id: str, suffix: str) -> None:
        if (not staff_id or not staff_id.strip() or len(staff_id) > 256
                or any(ord(char) < 32 or ord(char) == 127 for char in staff_id)):
            raise PermissionError("verified staff identity is invalid")
        grant_id = hashlib.sha256(staff_id.encode("utf-8")).hexdigest()
        row = connection.execute(self.repository._sql(
            'SELECT data_json FROM "automation_reviewer_grants" '
            "WHERE tenant_id=? AND record_id=?" + suffix),
            (tenant_id, grant_id)).fetchone()
        grant = self.repository._decode(row["data_json"]) if row else None
        if (not grant or grant.get("status") != "ACTIVE"
                or grant.get("staff_id") != staff_id):
            raise PermissionError(
                "verified SASTRAVA staff identity has no active tenant reviewer grant")

    def _write_locked(self, connection, job: Job) -> None:
        query = ('UPDATE "jobs" SET data_json=?, updated_at=? '
                 "WHERE tenant_id=? AND record_id=?")
        if self.repository._is_postgres:
            query = query.replace("data_json=?", "data_json=?::jsonb")
        connection.execute(self.repository._sql(query), (
            json.dumps(asdict(job), separators=(",", ":")), job.updated_at,
            job.tenant_id, job.id))

    def pause(self, tenant_id: str, job_id: str) -> Job:
        return self._set_status(tenant_id, job_id, "paused")

    def cancel(self, tenant_id: str, job_id: str) -> Job:
        return self._set_status(tenant_id, job_id, "cancelled")

    def _set_status(self, tenant_id: str, job_id: str, status: str) -> Job:
        job = self.get(tenant_id, job_id)
        if job is None:
            raise KeyError("job not found")
        if job.status in {"completed", "dead_letter", "cancelled"}:
            raise ValueError(f"cannot change a {job.status} job")
        job.status = status
        job.updated_at = time.time()
        self.repository.put("jobs", tenant_id, job.id, asdict(job))
        return job

    def fail(self, tenant_id: str, job_id: str, error: str, *,
             policy_or_validation: bool = False, uncertain_effect: bool = False,
             now: float | None = None, base_delay_seconds: int = 5) -> Job:
        job = self.get(tenant_id, job_id)
        if job is None:
            raise KeyError("job not found")
        job.attempts += 1
        job.error = error[:500]
        if uncertain_effect:
            job.status = "needs_reconciliation"
        elif policy_or_validation or job.attempts > job.max_retries:
            job.status = "dead_letter"
        else:
            job.status = "queued"
            delay = min(3600, base_delay_seconds * (2 ** max(0, job.attempts - 1)))
            job.available_at = (time.time() if now is None else now) + delay
        job.lease_until = 0
        job.updated_at = time.time() if now is None else now
        self.repository.put("jobs", tenant_id, job.id, asdict(job))
        return job


jobs = JobQueue()
