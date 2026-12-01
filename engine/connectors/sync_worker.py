"""Durable tenant-targeted scheduler for connector delta sync."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time

from ..config import cfg
from ..db.storage import PlatformStorage, storage
from .delta_sync import ReauthorizationRequired

SCHEDULER_TENANT = "__connector_scheduler__"
_logger = logging.getLogger("finesse.connectors.scheduler")


def _enqueue_failure_alert(tenant_id: str, event_type: str, connector_id: str,
                           status: str, attempts: int) -> None:
    try:
        from ..webhooks.failure_alerts import failure_alerts

        failure_alerts.enqueue(
            tenant_id, event_type, connector_id, status=status, attempts=attempts)
    except Exception as exc:  # noqa: BLE001 - alerting must not interrupt connector work
        _logger.warning("Could not enqueue connector failure alert: %s",
                        type(exc).__name__)


class ConnectorSyncScheduler:
    def __init__(self, repository: PlatformStorage = storage):
        self.repository = repository
        self._task: asyncio.Task | None = None
        self._operation_locks: dict[tuple[str, str], asyncio.Lock] = {}
        self._last_heartbeat_at: float | None = None

    def operation_lock(self, tenant_id: str, connector_id: str) -> asyncio.Lock:
        key = (tenant_id, connector_id)
        if key not in self._operation_locks:
            self._operation_locks[key] = asyncio.Lock()
        return self._operation_locks[key]

    @staticmethod
    def _record_id(tenant_id: str, connector_id: str) -> str:
        return hashlib.sha256(f"{tenant_id}\0{connector_id}".encode()).hexdigest()

    def schedule(self, tenant_id: str, connector_id: str, provider: str) -> None:
        if not tenant_id or tenant_id == SCHEDULER_TENANT:
            raise ValueError("a client tenant ID is required for connector scheduling")
        self.repository.put("connector_sync_schedules", SCHEDULER_TENANT,
                            self._record_id(tenant_id, connector_id), {
            "target_tenant_id": tenant_id,
            "connector_id": connector_id,
            "provider": provider,
            "status": "ACTIVE",
            "attempts": 0,
            "next_run_at": time.time(),
            "lease_until": 0,
        })

    async def disable(self, tenant_id: str, connector_id: str) -> None:
        record_id = self._record_id(tenant_id, connector_id)
        record = self.repository.get(
            "connector_sync_schedules", SCHEDULER_TENANT, record_id)
        if record:
            record.update({"status": "DISABLED", "lease_until": 0})
            self.repository.put("connector_sync_schedules", SCHEDULER_TENANT,
                                record_id, record)

    def _claim(self, record_id: str, now: float) -> dict | None:
        with self.repository.transaction(SCHEDULER_TENANT) as connection:
            suffix = " FOR UPDATE" if self.repository._is_postgres else ""
            row = connection.execute(self.repository._sql(
                'SELECT data_json FROM "connector_sync_schedules" '
                "WHERE tenant_id=? AND record_id=?" + suffix),
                (SCHEDULER_TENANT, record_id)).fetchone()
            if not row:
                return None
            record = self.repository._decode(row["data_json"])
            if (record.get("status") != "ACTIVE"
                    or record.get("next_run_at", 0) > now
                    or record.get("lease_until", 0) > now):
                return None
            record["lease_until"] = now + 300
            record["last_attempt_at"] = now
            update = ('UPDATE "connector_sync_schedules" SET data_json=?, updated_at=? '
                      "WHERE tenant_id=? AND record_id=?")
            if self.repository._is_postgres:
                update = update.replace("data_json=?", "data_json=?::jsonb")
            connection.execute(self.repository._sql(update), (
                json.dumps(record, separators=(",", ":")), now,
                SCHEDULER_TENANT, record_id))
            return record

    def _save_outcome(self, record_id: str, *, error: str | None,
                      now: float, pause: bool = False) -> None:
        with self.repository.transaction(SCHEDULER_TENANT) as connection:
            suffix = " FOR UPDATE" if self.repository._is_postgres else ""
            row = connection.execute(self.repository._sql(
                'SELECT data_json FROM "connector_sync_schedules" '
                "WHERE tenant_id=? AND record_id=?" + suffix),
                (SCHEDULER_TENANT, record_id)).fetchone()
            if not row:
                return
            record = self.repository._decode(row["data_json"])
            if record.get("status") != "ACTIVE":
                return
            record["lease_until"] = 0
            if pause:
                record["status"] = "PAUSED_REAUTH"
                record["last_error"] = "reauth_required"
            elif error is None:
                record.update({"attempts": 0, "last_error": None,
                               "last_success_at": now,
                               "next_run_at": now + cfg.CONNECTOR_SYNC_INTERVAL_MIN * 60})
            else:
                attempts = int(record.get("attempts", 0)) + 1
                record.update({"attempts": attempts, "last_error": error,
                               "next_run_at": now + min(3600, 60 * (2 ** min(attempts, 6)))})
            update = ('UPDATE "connector_sync_schedules" SET data_json=?, updated_at=? '
                      "WHERE tenant_id=? AND record_id=?")
            if self.repository._is_postgres:
                update = update.replace("data_json=?", "data_json=?::jsonb")
            connection.execute(self.repository._sql(update), (
                json.dumps(record, separators=(",", ":")), now,
                SCHEDULER_TENANT, record_id))

    async def run_due(self, *, now: float | None = None) -> int:
        from .delta_sync import CONNECTOR_TYPES

        current_time = time.time() if now is None else now
        processed = 0
        after = ""
        while True:
            page = self.repository.list_items_page(
                "connector_sync_schedules", SCHEDULER_TENANT,
                after_record_id=after, limit=500)
            if not page:
                break
            for record_id, _ in page:
                after = record_id
                record = self._claim(record_id, current_time)
                if not record:
                    continue
                tenant_id = record["target_tenant_id"]
                connector_id = record["connector_id"]
                connector_type = CONNECTOR_TYPES.get(record["provider"])
                try:
                    if connector_type is None:
                        raise ValueError("unsupported scheduled connector provider")
                    connector = connector_type(repository=self.repository)
                    async with self.operation_lock(tenant_id, connector_id):
                        await connector.sync(tenant_id, connector_id)
                except ReauthorizationRequired:
                    self._save_outcome(record_id, error="reauth_required",
                                       now=current_time, pause=True)
                    _enqueue_failure_alert(
                        tenant_id, "connector.reauth_required", connector_id,
                        "reauth_required", int(record.get("attempts", 0)))
                except (KeyError, OSError, RuntimeError, ValueError) as exc:
                    _logger.warning(
                        "Connector sync failed for tenant-scoped schedule %s: %s",
                        record_id, type(exc).__name__)
                    self._save_outcome(record_id, error=type(exc).__name__,
                                       now=current_time)
                    attempts = int(record.get("attempts", 0)) + 1
                    if attempts >= 3 and attempts % 3 == 0:
                        _enqueue_failure_alert(
                            tenant_id, "connector.repeated_failure",
                            f"{connector_id}:{attempts}",
                            "sync_failed", attempts)
                else:
                    self._save_outcome(record_id, error=None, now=current_time)
                processed += 1
            if len(page) < 500:
                break
        return processed

    async def run_forever(self) -> None:
        while True:
            try:
                await self.run_due()
            except asyncio.CancelledError:
                raise
            except Exception:
                _logger.exception("Connector scheduler tick failed")
            finally:
                self._last_heartbeat_at = time.monotonic()
            await asyncio.sleep(30)

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._last_heartbeat_at = time.monotonic()
            self._task = asyncio.create_task(self.run_forever())

    def health_status(self) -> dict[str, bool]:
        running = self._task is not None and not self._task.done()
        heartbeat = self._last_heartbeat_at
        fresh = heartbeat is not None and time.monotonic() - heartbeat <= 90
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


connector_sync_scheduler = ConnectorSyncScheduler()
