"""Tenant-scoped, best-effort delivery of worker failure alerts."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from urllib.parse import urlsplit

from ..db.storage import PlatformStorage, storage
from ..db.tenant_secrets import TenantSecretStore
from ..network_safety import validate_public_target_url
from .dispatcher import dispatch

_logger = logging.getLogger("finesse.webhooks.failure_alerts")
_INDEX_TENANT = "__failure_alert_dispatcher__"
_INDEX_PREFIX = "worker-failure-tenant:"
_OUTBOX_PREFIX = "worker-failure:"
_CONFIG_ID = "worker-failure-alert"
_SECRET_ID = "worker-failure-alert"
_MAX_ATTEMPTS = 5
_EVENT_TYPES = {
    "automation.dead_letter",
    "automation.needs_reconciliation",
    "connector.reauth_required",
    "connector.repeated_failure",
}


def _validate_target(url: str) -> None:
    if not isinstance(url, str):
        raise TypeError("alert target must be an HTTPS URL on the public web")
    parsed = urlsplit(url)
    if (len(url) > 2048 or parsed.scheme.lower() != "https"
            or not parsed.hostname or parsed.port not in (None, 443)
            or parsed.username or parsed.password or parsed.fragment):
        raise ValueError("alert target must be an HTTPS URL on the public web")
    validate_public_target_url(url)


class FailureAlertService:
    def __init__(self, repository: PlatformStorage = storage, *,
                 secret_store: TenantSecretStore | None = None,
                 sender=dispatch):
        self.repository = repository
        self._secrets = secret_store
        self.sender = sender

    def _secret_store(self) -> TenantSecretStore:
        return self._secrets or TenantSecretStore(self.repository)

    def _ensure_index(self, tenant_id: str) -> None:
        index_id = _INDEX_PREFIX + hashlib.sha256(tenant_id.encode()).hexdigest()
        self.repository.put(
            "webhook_deliveries", _INDEX_TENANT, index_id,
            {"target_tenant_id": tenant_id, "status": "ACTIVE"})

    def _outbox_records(self, tenant_id: str):
        after = ""
        while True:
            page = self.repository.list_items_page(
                "webhook_deliveries", tenant_id, after_record_id=after,
                record_prefix=_OUTBOX_PREFIX, limit=500)
            if not page:
                return
            yield from page
            after = page[-1][0]
            if len(page) < 500:
                return

    def _claim_delivery(self, tenant_id: str, record_id: str,
                        now: float) -> dict | None:
        with self.repository.transaction(tenant_id) as connection:
            suffix = " FOR UPDATE" if self.repository._is_postgres else ""
            row = connection.execute(self.repository._sql(
                'SELECT data_json FROM "webhook_deliveries" '
                "WHERE tenant_id=? AND record_id=?" + suffix),
                (tenant_id, record_id)).fetchone()
            if not row:
                return None
            record = self.repository._decode(row["data_json"])
            status = record.get("status")
            available_at = record.get("available_at", 0)
            lease_until = record.get("lease_until", 0)
            eligible = (
                status in {"pending", "retrying"} and available_at <= now
            ) or (status == "sending" and lease_until <= now)
            if not eligible:
                return None
            record.update({
                "status": "sending",
                "lease_until": now + 60,
                "updated_at": now,
            })
            statement = (
                'UPDATE "webhook_deliveries" SET data_json=?, updated_at=? '
                "WHERE tenant_id=? AND record_id=?")
            if self.repository._is_postgres:
                statement = statement.replace("data_json=?", "data_json=?::jsonb")
            connection.execute(self.repository._sql(statement), (
                json.dumps(record, separators=(",", ":")), now, tenant_id, record_id))
            return record

    def configure(self, tenant_id: str, url: str, secret: str,
                  actor_id: str) -> dict:
        if (not isinstance(tenant_id, str) or not tenant_id.strip()
                or tenant_id == _INDEX_TENANT
                or not isinstance(actor_id, str) or not actor_id.strip()):
            raise ValueError("tenant and actor identity are required")
        if not isinstance(secret, str) or len(secret.encode("utf-8")) < 32:
            raise ValueError("webhook signing secret must contain at least 32 bytes")
        _validate_target(url)
        store = self._secret_store()
        previous_config = self.repository.get(
            "outbound_webhooks", tenant_id, _CONFIG_ID)
        previous_secret = store.get(tenant_id, _SECRET_ID)
        encoded_secret = json.dumps({
            "url": url,
            "secret": secret,
        }, separators=(",", ":"))
        try:
            store.put(tenant_id, _SECRET_ID, encoded_secret)
            self.repository.put("outbound_webhooks", tenant_id, _CONFIG_ID, {
                "enabled": True,
                "event_types": [
                    "automation.dead_letter",
                    "automation.needs_reconciliation",
                    "connector.reauth_required",
                    "connector.repeated_failure",
                ],
                "configured_by": actor_id,
                "updated_at": time.time(),
            })
            self._ensure_index(tenant_id)
        except Exception:
            if previous_secret is None:
                store.delete(tenant_id, _SECRET_ID)
            else:
                store.put(tenant_id, _SECRET_ID, previous_secret)
            if previous_config is None:
                self.repository.delete("outbound_webhooks", tenant_id, _CONFIG_ID)
            else:
                self.repository.put("outbound_webhooks", tenant_id, _CONFIG_ID,
                                    previous_config)
            raise
        return {"enabled": True}

    def disable(self, tenant_id: str) -> dict:
        self.repository.delete("outbound_webhooks", tenant_id, _CONFIG_ID)
        self._secret_store().delete(tenant_id, _SECRET_ID)
        for record_id, record in self._outbox_records(tenant_id):
            if record.get("status") in {"pending", "retrying", "sending"}:
                record["status"] = "cancelled"
                record["lease_until"] = 0
                record["updated_at"] = time.time()
                self.repository.put("webhook_deliveries", tenant_id, record_id, record)
        index_id = _INDEX_PREFIX + hashlib.sha256(tenant_id.encode()).hexdigest()
        self.repository.delete("webhook_deliveries", _INDEX_TENANT, index_id)
        return {"enabled": False}

    def configured(self, tenant_id: str) -> bool:
        config = self.repository.get("outbound_webhooks", tenant_id, _CONFIG_ID)
        return bool(config and config.get("enabled") is True)

    def enqueue(self, tenant_id: str, event_type: str, subject_id: str, *,
                status: str, attempts: int = 0) -> str | None:
        if event_type not in _EVENT_TYPES:
            raise ValueError("unsupported failure alert event type")
        if not self.configured(tenant_id):
            return None
        dedupe = hashlib.sha256(
            f"{tenant_id}\0{event_type}\0{subject_id}\0{status}".encode()).hexdigest()
        delivery_id = dedupe[:32]
        record_id = _OUTBOX_PREFIX + dedupe
        event = {
            "id": delivery_id,
            "type": event_type,
            "occurred_at": int(time.time()),
            "status": status,
            "attempts": max(0, int(attempts)),
        }
        if event_type.startswith("automation.") and subject_id:
            event["job_id"] = subject_id
        self._ensure_index(tenant_id)
        self.repository.put_if_absent(
            "webhook_deliveries", tenant_id, record_id, {
                "delivery_id": delivery_id,
                "event": event,
                "status": "pending",
                "attempts": 0,
                "available_at": time.time(),
                "created_at": time.time(),
            })
        return delivery_id

    async def dispatch_due(self, tenant_id: str, *, now: float | None = None) -> int:
        current = time.time() if now is None else now
        config = self.repository.get("outbound_webhooks", tenant_id, _CONFIG_ID)
        if not config or config.get("enabled") is not True:
            return 0
        try:
            secret_record = self._secret_store().get(tenant_id, _SECRET_ID)
            if not secret_record:
                return 0
            credentials = json.loads(secret_record)
            url, secret = credentials["url"], credentials["secret"]
            if not isinstance(url, str) or not isinstance(secret, str):
                raise TypeError("invalid encrypted alert configuration")
            _validate_target(url)
        except (KeyError, TypeError, ValueError, RuntimeError):
            self._mark_pending(tenant_id, "blocked", "configuration_invalid", current)
            return 0

        processed = 0
        for record_id, record in self._outbox_records(tenant_id):
            claimed = self._claim_delivery(tenant_id, record_id, current)
            if not claimed:
                continue
            record = claimed
            processed += 1
            try:
                outcome = await self.sender(
                    url, record["event"], secret, retries=0,
                    delivery_id=record["delivery_id"])
            except ValueError:
                record.update({
                    "status": "blocked",
                    "last_error": "target_rejected",
                    "lease_until": 0,
                    "updated_at": current,
                })
                self.repository.put("webhook_deliveries", tenant_id, record_id, record)
                continue
            except Exception as exc:  # noqa: BLE001 - delivery failures stay non-blocking
                _logger.warning("Failure alert delivery failed: %s", type(exc).__name__)
                outcome = {"delivered": False}

            attempts = int(record.get("attempts", 0)) + 1
            code = outcome.get("status_code") if isinstance(outcome, dict) else None
            if isinstance(outcome, dict) and outcome.get("delivered") is True:
                record.update({"status": "delivered", "attempts": attempts})
            elif isinstance(code, int) and 300 <= code < 500 and code != 429:
                record.update({
                    "status": "blocked",
                    "attempts": attempts,
                    "last_error": "endpoint_rejected_delivery",
                })
            elif attempts >= _MAX_ATTEMPTS:
                record.update({
                    "status": "dead_letter",
                    "attempts": attempts,
                    "last_error": "delivery_attempts_exhausted",
                })
            else:
                record.update({
                    "status": "retrying",
                    "attempts": attempts,
                    "available_at": current + min(3600, 15 * (2 ** (attempts - 1))),
                    "last_error": "delivery_failed",
                })
            record["lease_until"] = 0
            record["updated_at"] = current
            self.repository.put("webhook_deliveries", tenant_id, record_id, record)
        return processed

    def _mark_pending(self, tenant_id: str, status: str, reason: str,
                      now: float) -> None:
        for record_id, record in self._outbox_records(tenant_id):
            if record.get("status") not in {"pending", "retrying"}:
                continue
            record.update({"status": status, "last_error": reason, "updated_at": now})
            self.repository.put("webhook_deliveries", tenant_id, record_id, record)


class FailureAlertScheduler:
    def __init__(self, service: FailureAlertService | None = None):
        self.service = service or FailureAlertService()
        self.repository = self.service.repository
        self._task: asyncio.Task | None = None
        self._last_heartbeat_at: float | None = None

    async def run_due(self) -> int:
        delivered = 0
        after = ""
        while True:
            page = self.repository.list_items_page(
                "webhook_deliveries", _INDEX_TENANT, after_record_id=after,
                record_prefix=_INDEX_PREFIX, limit=500)
            if not page:
                break
            for record_id, record in page:
                after = record_id
                tenant_id = record.get("target_tenant_id")
                if (not isinstance(tenant_id, str) or not tenant_id.strip()
                        or tenant_id == _INDEX_TENANT):
                    continue
                delivered += await self.service.dispatch_due(tenant_id)
            if len(page) < 500:
                break
        return delivered

    async def run_forever(self) -> None:
        while True:
            try:
                await self.run_due()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - scheduler failure must not stop API
                _logger.warning("Failure alert scheduler tick failed: %s",
                                type(exc).__name__)
            finally:
                self._last_heartbeat_at = time.monotonic()
            await asyncio.sleep(15)

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._last_heartbeat_at = time.monotonic()
            self._task = asyncio.create_task(self.run_forever())

    def health_status(self) -> dict[str, bool]:
        running = self._task is not None and not self._task.done()
        heartbeat = self._last_heartbeat_at
        fresh = heartbeat is not None and time.monotonic() - heartbeat <= 45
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


failure_alerts = FailureAlertService()
failure_alert_scheduler = FailureAlertScheduler(failure_alerts)
