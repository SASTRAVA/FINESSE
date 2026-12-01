"""Authenticated, tenant-only backup and restore for portable SQLite deployments."""
from __future__ import annotations

import hashlib
import json
import math
import os
import secrets
import sqlite3
import struct
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

from ..db.tables import TABLES

_MAGIC = b"FINESSE-TENANT-BACKUP\x00"
_ZERO_HASH = "0" * 64


class BackupRejected(ValueError):
    """A portable backup is malformed, unauthenticated, or unsafe to restore."""


def _canonical(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                      allow_nan=False).encode("utf-8")


def _derive_key(passphrase: str, salt: bytes) -> bytes:
    if not isinstance(passphrase, str) or len(passphrase) < 12:
        raise ValueError("backup passphrase must be at least 12 characters")
    return Scrypt(salt=salt, length=32, n=2**15, r=8, p=1).derive(
        passphrase.encode("utf-8"))


def _validate_tenant(tenant_id: str) -> None:
    if not isinstance(tenant_id, str) or not tenant_id.strip():
        raise ValueError("tenant_id is required")


def _valid_sql_number(value: object) -> bool:
    if type(value) is int:
        return -(2**63) <= value < 2**63
    return isinstance(value, float) and math.isfinite(value)


def _read_audit_state(connection: sqlite3.Connection, tenant_id: str) -> dict:
    rows = connection.execute(
        "SELECT sequence, event_id, previous_hash, event_hash, payload_json, created_at "
        "FROM audit_events WHERE tenant_id=? ORDER BY sequence", (tenant_id,)).fetchall()
    head_row = connection.execute(
        "SELECT sequence, current_hash FROM audit_heads WHERE tenant_id=?",
        (tenant_id,)).fetchone()
    events = [dict(row) for row in rows]
    head = dict(head_row) if head_row else None
    verify_audit_chain(tenant_id, events, head)
    return {"events": events, "head": head}


def verify_audit_chain(tenant_id: str, events: list[dict], head: dict | None) -> None:
    if head is not None and not isinstance(head, dict):
        raise BackupRejected("audit log chain head is invalid")
    if head is not None and (
            not isinstance(head.get("sequence"), int)
            or isinstance(head["sequence"], bool)
            or not isinstance(head.get("current_hash"), str)):
        raise BackupRejected("audit log chain head is invalid")
    previous_hash = _ZERO_HASH
    for sequence, event in enumerate(events, start=1):
        if not isinstance(event, dict):
            raise BackupRejected("audit log record is invalid")
        try:
            if (not isinstance(event.get("sequence"), int)
                    or isinstance(event["sequence"], bool)
                    or not isinstance(event.get("event_id"), str)
                    or not event["event_id"]
                    or not isinstance(event.get("previous_hash"), str)
                    or not isinstance(event.get("event_hash"), str)
                    or not _valid_sql_number(event.get("created_at"))):
                raise BackupRejected("audit log record is invalid")
            payload = json.loads(event["payload_json"])
            if not isinstance(payload, dict):
                raise BackupRejected("audit log payload must be an object")
            envelope = {
                "tenant_id": tenant_id,
                "sequence": sequence,
                "event_id": event["event_id"],
                "previous_hash": previous_hash,
                "created_at": event["created_at"],
                "payload": payload,
            }
            event_hash = hashlib.sha256(_canonical(envelope)).hexdigest()
        except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
            if isinstance(exc, BackupRejected):
                raise
            raise BackupRejected("audit log record is invalid") from exc
        if (event["sequence"] != sequence or event["previous_hash"] != previous_hash
                or event["event_hash"] != event_hash):
            raise BackupRejected("audit log hash chain verification failed")
        previous_hash = event_hash
    if not events:
        if head is not None and (head["sequence"] != 0
                                 or head["current_hash"] != _ZERO_HASH):
            raise BackupRejected("empty audit log has an invalid chain head")
    elif (head is None or head["sequence"] != len(events)
          or head["current_hash"] != previous_hash):
        raise BackupRejected("audit log chain head does not match its records")


def _tenant_payload(database: Path, tenant_id: str) -> dict:
    connection = sqlite3.connect(database, timeout=30)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("BEGIN")
        tables = {}
        for table in TABLES:
            rows = connection.execute(
                f'SELECT tenant_id, record_id, data_json, created_at, updated_at '
                f'FROM "{table}" WHERE tenant_id=? ORDER BY record_id',
                (tenant_id,)).fetchall()
            tables[table] = [dict(row) for row in rows]
        audit = _read_audit_state(connection, tenant_id)
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()
    return {
        "format": "FINESSE-TENANT-BACKUP",
        "version": 1,
        "tenant_id": tenant_id,
        "tables": tables,
        "audit": audit,
    }


def create_encrypted_backup(database: str | Path, destination: str | Path, *,
                            tenant_id: str, passphrase: str) -> Path:
    """Export a tenant snapshot, validate its audit chain, and encrypt it with AES-GCM."""
    _validate_tenant(tenant_id)
    database_path = Path(database)
    destination_path = Path(destination)
    if destination_path.exists():
        raise FileExistsError("refusing to overwrite an existing backup")
    payload = _canonical(_tenant_payload(database_path, tenant_id))
    salt = secrets.token_bytes(16)
    nonce = secrets.token_bytes(12)
    header = _canonical({
        "format": "FINESSE-TENANT-BACKUP",
        "version": 1,
        "kdf": "scrypt-n32768-r8-p1",
        "salt": salt.hex(),
        "nonce": nonce.hex(),
    })
    ciphertext = AESGCM(_derive_key(passphrase, salt)).encrypt(
        nonce, payload, _MAGIC + header)
    destination_path.parent.mkdir(parents=True, exist_ok=True)
    created = False
    try:
        with destination_path.open("xb") as output:
            created = True
            output.write(_MAGIC)
            output.write(struct.pack(">I", len(header)))
            output.write(header)
            output.write(ciphertext)
            output.flush()
            os.fsync(output.fileno())
    except Exception:
        if created:
            destination_path.unlink(missing_ok=True)
        raise
    return destination_path


def _decrypt_backup(source: str | Path, passphrase: str) -> dict:
    raw = Path(source).read_bytes()
    if not raw.startswith(_MAGIC) or len(raw) < len(_MAGIC) + 4:
        raise BackupRejected("backup header is invalid")
    offset = len(_MAGIC)
    header_size = struct.unpack(">I", raw[offset:offset + 4])[0]
    offset += 4
    if not 1 <= header_size <= 4096 or len(raw) <= offset + header_size:
        raise BackupRejected("backup header length is invalid")
    header_bytes = raw[offset:offset + header_size]
    try:
        header = json.loads(header_bytes)
        if (header.get("format") != "FINESSE-TENANT-BACKUP"
                or header.get("version") != 1
                or header.get("kdf") != "scrypt-n32768-r8-p1"):
            raise BackupRejected("backup format or key derivation parameters are unsupported")
        salt = bytes.fromhex(header["salt"])
        nonce = bytes.fromhex(header["nonce"])
        if len(salt) != 16 or len(nonce) != 12:
            raise BackupRejected("backup cryptographic parameters are invalid")
        plaintext = AESGCM(_derive_key(passphrase, salt)).decrypt(
            nonce, raw[offset + header_size:], _MAGIC + header_bytes)
        payload = json.loads(plaintext)
    except BackupRejected:
        raise
    except Exception as exc:
        raise BackupRejected("backup authentication or decoding failed") from exc
    if (not isinstance(payload, dict)
            or payload.get("format") != "FINESSE-TENANT-BACKUP"
            or payload.get("version") != 1):
        raise BackupRejected("backup payload schema is invalid")
    return payload


def _validate_payload(payload: dict, expected_tenant_id: str) -> None:
    _validate_tenant(expected_tenant_id)
    tenant_id = payload.get("tenant_id")
    if tenant_id != expected_tenant_id:
        raise BackupRejected("backup tenant does not match the requested restore tenant")
    tables = payload.get("tables")
    if not isinstance(tables, dict) or set(tables) != set(TABLES):
        raise BackupRejected("backup table set does not match this FINESSE version")
    for table, rows in tables.items():
        if not isinstance(rows, list):
            raise BackupRejected(f"backup records for {table} are invalid")
        record_ids = set()
        for row in rows:
            if (not isinstance(row, dict) or row.get("tenant_id") != tenant_id
                    or not isinstance(row.get("record_id"), str)
                    or not row["record_id"]
                    or not isinstance(row.get("data_json"), str)
                    or any(not _valid_sql_number(row.get(field))
                           for field in ("created_at", "updated_at"))):
                raise BackupRejected(f"backup contains invalid or cross-tenant {table} data")
            if row["record_id"] in record_ids:
                raise BackupRejected(f"backup contains duplicate records in {table}")
            record_ids.add(row["record_id"])
            try:
                data = json.loads(row["data_json"])
            except json.JSONDecodeError as exc:
                raise BackupRejected(f"backup contains malformed {table} JSON") from exc
            if not isinstance(data, dict) or data.get("tenant_id") != tenant_id:
                raise BackupRejected(f"backup contains cross-tenant payload in {table}")
    audit = payload.get("audit")
    if not isinstance(audit, dict) or not isinstance(audit.get("events"), list):
        raise BackupRejected("backup audit log is invalid")
    verify_audit_chain(tenant_id, audit["events"], audit.get("head"))


def restore_encrypted_backup(database: str | Path, source: str | Path, *,
                             tenant_id: str, passphrase: str) -> int:
    """Restore only into an empty tenant; all records and audit rows commit atomically."""
    payload = _decrypt_backup(source, passphrase)
    _validate_payload(payload, tenant_id)
    connection = sqlite3.connect(database, timeout=30)
    try:
        connection.execute("BEGIN IMMEDIATE")
        for table in TABLES:
            existing = connection.execute(
                f'SELECT 1 FROM "{table}" WHERE tenant_id=? LIMIT 1', (tenant_id,)).fetchone()
            if existing:
                raise BackupRejected(
                    "restore target tenant is not empty; refusing to overwrite existing state")
        if connection.execute(
                "SELECT 1 FROM audit_events WHERE tenant_id=? LIMIT 1",
                (tenant_id,)).fetchone():
            raise BackupRejected("restore target tenant has existing audit events")
        if connection.execute(
                "SELECT 1 FROM audit_heads WHERE tenant_id=? LIMIT 1",
                (tenant_id,)).fetchone():
            raise BackupRejected("restore target tenant has an existing audit head")
        count = 0
        for table in TABLES:
            for row in payload["tables"][table]:
                connection.execute(
                    f'INSERT INTO "{table}" '
                    "(tenant_id, record_id, data_json, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (row["tenant_id"], row["record_id"], row["data_json"],
                     row["created_at"], row["updated_at"]))
                count += 1
        for event in payload["audit"]["events"]:
            connection.execute(
                "INSERT INTO audit_events "
                "(tenant_id, sequence, event_id, previous_hash, event_hash, payload_json, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (tenant_id, event["sequence"], event["event_id"], event["previous_hash"],
                 event["event_hash"], event["payload_json"], event["created_at"]))
            count += 1
        head = payload["audit"].get("head")
        if head is not None:
            connection.execute(
                "INSERT INTO audit_heads (tenant_id, sequence, current_hash) VALUES (?, ?, ?)",
                (tenant_id, head["sequence"], head["current_hash"]))
        connection.commit()
        return count
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def backup_digest(path: str | Path) -> str:
    """Return a SHA-256 checksum for operator-side backup verification."""
    digest = hashlib.sha256()
    with Path(path).open("rb") as source:
        while chunk := source.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()
