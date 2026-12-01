import json
from types import SimpleNamespace

import pytest

from engine.portable.preflight import (
    PortablePreflightError,
    is_encrypted_mount,
    validate_portable_preflight,
)


def test_windows_volume_encryption_requires_fully_encrypted_and_protected():
    def runner(_command, **_kwargs):
        return SimpleNamespace(
            returncode=0,
            stdout=json.dumps({
                "ProtectionStatus": "On",
                "VolumeStatus": "FullyEncrypted",
            }),
        )

    assert is_encrypted_mount("E:\\", system="Windows", runner=runner)


def test_linux_volume_encryption_requires_luks_mapper():
    def runner(command, **_kwargs):
        if command[0] == "findmnt":
            output = ("/dev/mapper/finesse_luks"
                      if str(command[-1]).replace("\\", "/").endswith("/ssd")
                      else "/dev/sdb1")
            return SimpleNamespace(returncode=0, stdout=output)
        return SimpleNamespace(returncode=0, stdout="crypt device finesse_luks is active")

    assert is_encrypted_mount("/mnt/ssd", system="Linux", runner=runner)
    assert not is_encrypted_mount("/mnt/plain", system="Linux", runner=runner)


def test_preflight_requires_mounted_encrypted_ssd_and_license_config(tmp_path):
    root = tmp_path / "ssd"
    project = root / "finesse"
    project.mkdir(parents=True)
    env_file = project / ".env.portable"
    env_file.write_text(
        "PORTABLE_TENANT_ID=tenant-a\n"
        "PORTABLE_LICENSE_REQUIRED=true\n"
        "PORTABLE_LICENSE_KEYRING={\"release-1\":\"key\"}\n"
        "PORTABLE_UPDATE_PUBLIC_KEY=update-key\n"
        f"FINESSE_SSD_ROOT={root}\n",
        encoding="utf-8",
    )
    compose_file = project / "compose.yaml"
    compose_file.write_text("services: {}\n", encoding="utf-8")

    result = validate_portable_preflight(
        project_root=project,
        env_file=env_file,
        compose_file=compose_file,
        mount_checker=lambda _path: True,
        encryption_checker=lambda _path: True,
    )
    assert result == root.resolve()

    with pytest.raises(PortablePreflightError, match="could not be verified"):
        validate_portable_preflight(
            project_root=project,
            env_file=env_file,
            compose_file=compose_file,
            mount_checker=lambda _path: True,
            encryption_checker=lambda _path: False,
        )


def test_preflight_rejects_project_outside_ssd_and_missing_update_trust(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    env_file = project / ".env.portable"
    env_file.write_text(
        "PORTABLE_TENANT_ID=tenant-a\n"
        "PORTABLE_LICENSE_PUBLIC_KEY=license-key\n"
        "PORTABLE_UPDATE_PUBLIC_KEY=update-key\n"
        f"FINESSE_SSD_ROOT={tmp_path / 'other'}\n",
        encoding="utf-8",
    )
    compose_file = project / "compose.yaml"
    compose_file.write_text("services: {}\n", encoding="utf-8")

    with pytest.raises(PortablePreflightError, match="beneath"):
        validate_portable_preflight(
            project_root=project,
            env_file=env_file,
            compose_file=compose_file,
            mount_checker=lambda _path: True,
            encryption_checker=lambda _path: True,
        )

    env_file.write_text(
        "PORTABLE_TENANT_ID=tenant-a\n"
        "PORTABLE_LICENSE_PUBLIC_KEY=license-key\n"
        f"FINESSE_SSD_ROOT={tmp_path}\n",
        encoding="utf-8",
    )
    with pytest.raises(PortablePreflightError, match="PORTABLE_UPDATE_PUBLIC_KEY"):
        validate_portable_preflight(
            project_root=project,
            env_file=env_file,
            compose_file=compose_file,
            mount_checker=lambda _path: True,
            encryption_checker=lambda _path: True,
        )


def test_data_recovery_preflight_does_not_require_current_license_keys(tmp_path):
    root = tmp_path / "ssd"
    project = root / "finesse"
    project.mkdir(parents=True)
    env_file = project / ".env.portable"
    env_file.write_text(
        f"PORTABLE_TENANT_ID=tenant-a\nFINESSE_SSD_ROOT={root}\n",
        encoding="utf-8",
    )
    compose_file = project / "compose.yaml"
    compose_file.write_text("services: {}\n", encoding="utf-8")

    assert validate_portable_preflight(
        project_root=project,
        env_file=env_file,
        compose_file=compose_file,
        mount_checker=lambda _path: True,
        encryption_checker=lambda _path: True,
        require_license=False,
    ) == root.resolve()
