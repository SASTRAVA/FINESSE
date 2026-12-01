import sqlite3

import pytest

from engine.audit.pg_audit import HashChainedAuditLog
from engine.db.storage import PlatformStorage
from engine.portable.backup import (
    BackupRejected,
    create_encrypted_backup,
    restore_encrypted_backup,
)


PASSPHRASE = "a-long-test-backup-passphrase"


def _seed(repository):
    repository.put("tenant_business_profiles", "tenant-a", "profile", {
        "industry": "manufacturing", "tenant_id": "tenant-a"})
    repository.put("tenant_automation_packs", "tenant-a", "starter:1.0.0", {
        "manifest": {"pack_id": "starter", "tenant_id": "tenant-a"},
        "tenant_id": "tenant-a"})
    repository.put("audit_logs", "tenant-a", "event-1", {
        "tenant_id": "tenant-a", "event": "approved"})
    repository.put("tenant_business_profiles", "tenant-b", "profile", {
        "industry": "finance", "tenant_id": "tenant-b"})
    HashChainedAuditLog(repository).append(
        "tenant-a", {"action": "pack-activated", "pack_id": "starter"})
    HashChainedAuditLog(repository).append(
        "tenant-b", {"action": "private-event"})


def test_encrypted_backup_restores_only_tenant_records_and_audit_chain(tmp_path):
    source = PlatformStorage(str(tmp_path / "source.db"))
    _seed(source)
    backup = create_encrypted_backup(
        tmp_path / "source.db", tmp_path / "backups" / "tenant.fbackup",
        tenant_id="tenant-a", passphrase=PASSPHRASE)
    source.close()

    encrypted_bytes = backup.read_bytes()
    assert b"manufacturing" not in encrypted_bytes
    assert b"private-event" not in encrypted_bytes

    destination_path = tmp_path / "restore.db"
    destination = PlatformStorage(str(destination_path))
    restored_count = restore_encrypted_backup(
        destination_path, backup, tenant_id="tenant-a", passphrase=PASSPHRASE)
    assert restored_count > 0
    assert destination.get("tenant_business_profiles", "tenant-a", "profile")["industry"] == (
        "manufacturing")
    assert destination.get("tenant_business_profiles", "tenant-b", "profile") is None
    assert HashChainedAuditLog(destination).verify("tenant-a")
    assert HashChainedAuditLog(destination).list_recent("tenant-a")
    destination.close()


def test_encrypted_backup_rejects_wrong_key_tampering_and_cross_tenant_restore(tmp_path):
    source_path = tmp_path / "source.db"
    source = PlatformStorage(str(source_path))
    _seed(source)
    backup = create_encrypted_backup(
        source_path, tmp_path / "tenant.fbackup",
        tenant_id="tenant-a", passphrase=PASSPHRASE)
    source.close()

    target_path = tmp_path / "restore.db"
    target = PlatformStorage(str(target_path))
    with pytest.raises(BackupRejected, match="authentication"):
        restore_encrypted_backup(
            target_path, backup, tenant_id="tenant-a", passphrase="wrong-test-passphrase")
    with pytest.raises(BackupRejected, match="tenant"):
        restore_encrypted_backup(
            target_path, backup, tenant_id="tenant-b", passphrase=PASSPHRASE)
    target.close()

    tampered = tmp_path / "tampered.fbackup"
    tampered.write_bytes(backup.read_bytes()[:-1] + bytes([backup.read_bytes()[-1] ^ 1]))
    with pytest.raises(BackupRejected, match="authentication"):
        restore_encrypted_backup(
            target_path, tampered, tenant_id="tenant-a", passphrase=PASSPHRASE)


def test_restore_refuses_existing_tenant_state_without_overwriting(tmp_path):
    source_path = tmp_path / "source.db"
    source = PlatformStorage(str(source_path))
    _seed(source)
    backup = create_encrypted_backup(
        source_path, tmp_path / "tenant.fbackup",
        tenant_id="tenant-a", passphrase=PASSPHRASE)
    source.close()

    destination_path = tmp_path / "restore.db"
    destination = PlatformStorage(str(destination_path))
    destination.put("tenant_business_profiles", "tenant-a", "profile", {
        "industry": "existing", "tenant_id": "tenant-a"})
    with pytest.raises(BackupRejected, match="not empty"):
        restore_encrypted_backup(
            destination_path, backup, tenant_id="tenant-a", passphrase=PASSPHRASE)
    assert destination.get("tenant_business_profiles", "tenant-a", "profile")["industry"] == (
        "existing")
    destination.close()


def test_backup_refuses_a_tampered_source_audit_chain(tmp_path):
    source_path = tmp_path / "source.db"
    source = PlatformStorage(str(source_path))
    _seed(source)
    source.close()
    with sqlite3.connect(source_path) as connection:
        connection.execute("DROP TRIGGER audit_events_immutable_update")
        connection.execute(
            "UPDATE audit_events SET payload_json='{}' WHERE tenant_id='tenant-a'")

    with pytest.raises(BackupRejected, match="audit log hash chain"):
        create_encrypted_backup(
            source_path, tmp_path / "tampered.fbackup",
            tenant_id="tenant-a", passphrase=PASSPHRASE)


def test_backup_refuses_to_overwrite_an_existing_file(tmp_path):
    source_path = tmp_path / "source.db"
    source = PlatformStorage(str(source_path))
    _seed(source)
    source.close()
    destination = tmp_path / "existing.fbackup"
    destination.write_bytes(b"keep this backup")

    with pytest.raises(FileExistsError):
        create_encrypted_backup(
            source_path, destination, tenant_id="tenant-a", passphrase=PASSPHRASE)
    assert destination.read_bytes() == b"keep this backup"
