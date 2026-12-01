"""Host and encrypted-volume checks for the attached portable runtime."""
from __future__ import annotations

import json
import platform
import plistlib
import subprocess
from collections.abc import Callable
from pathlib import Path

from dotenv import dotenv_values


class PortablePreflightError(ValueError):
    """Portable host prerequisites are missing or could not be verified."""


def _run(command: list[str], runner: Callable) -> str:
    result = runner(command, check=False, capture_output=True, text=True)
    if result.returncode:
        return ""
    return result.stdout.strip()


def _windows_encryption(mount_root: Path, runner: Callable) -> bool:
    escaped = str(mount_root).replace("'", "''")
    command = [
        "powershell", "-NoProfile", "-NonInteractive", "-Command",
        f"Get-BitLockerVolume -MountPoint '{escaped}' | ConvertTo-Json -Compress",
    ]
    output = _run(command, runner)
    if not output:
        return False
    try:
        volume = json.loads(output)
    except json.JSONDecodeError:
        return False
    if isinstance(volume, list):
        return any(_bitlocker_enabled(item) for item in volume)
    return _bitlocker_enabled(volume)


def _bitlocker_enabled(volume: object) -> bool:
    return (
        isinstance(volume, dict)
        and str(volume.get("ProtectionStatus", "")).casefold() == "on"
        and str(volume.get("VolumeStatus", "")).casefold() == "fullyencrypted"
    )


def _linux_encryption(mount_root: Path, runner: Callable) -> bool:
    source = _run(
        ["findmnt", "--noheadings", "--output", "SOURCE", "--target", str(mount_root)],
        runner,
    )
    if not source or not source.startswith("/dev/mapper/"):
        return False
    mapper = Path(source).name
    return bool(_run(["cryptsetup", "status", mapper], runner))


def _macos_encryption(mount_root: Path, runner: Callable) -> bool:
    output = _run(["diskutil", "info", "-plist", str(mount_root)], runner)
    if not output:
        return False
    try:
        info = plistlib.loads(output.encode("utf-8"))
    except (ValueError, plistlib.InvalidFileException):
        return False
    encrypted = info.get("Encrypted", info.get("FileVault", False))
    return encrypted is True or str(encrypted).casefold() in {"yes", "true"}


def is_encrypted_mount(mount_root: str | Path, *,
                       system: str | None = None,
                       runner: Callable = subprocess.run) -> bool:
    """Detect supported host-managed encryption; vendor hardware status is not inferable."""
    root = Path(mount_root)
    operating_system = (system or platform.system()).casefold()
    if operating_system in {"nt", "windows"}:
        return _windows_encryption(root, runner)
    if operating_system in {"posix", "linux"}:
        return _linux_encryption(root, runner)
    if operating_system in {"darwin", "macos"}:
        return _macos_encryption(root, runner)
    return False


def validate_portable_preflight(
    *,
    project_root: str | Path,
    env_file: str | Path,
    compose_file: str | Path,
    encryption_checker: Callable[[Path], bool] | None = None,
    mount_checker: Callable[[Path], bool] | None = None,
    require_license: bool = True,
    verify_signed_license: bool = False,
    license_file: str | Path | None = None,
) -> Path:
    """Require the project on a mounted encrypted volume and complete portable config."""
    root = Path(project_root).resolve()
    env_path = Path(env_file).resolve()
    compose_path = Path(compose_file).resolve()
    if not env_path.is_file() or not compose_path.is_file():
        raise PortablePreflightError("portable env file and Compose file must exist")
    values = dotenv_values(env_path)
    for required in ("PORTABLE_TENANT_ID",):
        if not str(values.get(required, "") or "").strip():
            raise PortablePreflightError(f"{required} must be configured")
    if require_license:
        for public_key_name, keyring_name in (
                ("PORTABLE_LICENSE_PUBLIC_KEY", "PORTABLE_LICENSE_KEYRING"),
                ("PORTABLE_UPDATE_PUBLIC_KEY", "PORTABLE_UPDATE_KEYRING")):
            if not (str(values.get(public_key_name, "") or "").strip()
                    or str(values.get(keyring_name, "") or "").strip()):
                raise PortablePreflightError(
                    f"{public_key_name} or {keyring_name} must be configured")
        if str(values.get("PORTABLE_LICENSE_REQUIRED", "true")).casefold() not in {
                "1", "true", "yes", "on"}:
            raise PortablePreflightError("portable license enforcement must be enabled")
        if verify_signed_license:
            from .license_gate import parse_public_keyring, validate_portable_license

            license_path = Path(license_file) if license_file else (
                root / "portable-runtime" / "data" / "license.json")
            if not license_path.is_absolute():
                license_path = root / license_path
            try:
                validate_portable_license(
                    required=True,
                    license_file=license_path,
                    public_key=str(values.get("PORTABLE_LICENSE_PUBLIC_KEY", "") or ""),
                    keyring=parse_public_keyring(
                        str(values.get("PORTABLE_LICENSE_KEYRING", "") or "")),
                    tenant_id=str(values.get("PORTABLE_TENANT_ID", "") or ""),
                )
            except (OSError, ValueError, RuntimeError) as exc:
                raise PortablePreflightError(
                    f"signed portable license could not be verified: {exc}") from exc
    mount_value = str(values.get("FINESSE_SSD_ROOT", "") or "").strip()
    if not mount_value:
        raise PortablePreflightError("FINESSE_SSD_ROOT must identify the mounted SSD root")
    mount_root = Path(mount_value).resolve()
    try:
        root.relative_to(mount_root)
    except ValueError as exc:
        raise PortablePreflightError(
            "FINESSE project must be located beneath FINESSE_SSD_ROOT") from exc
    if not (mount_checker or Path.is_mount)(mount_root):
        raise PortablePreflightError("FINESSE_SSD_ROOT is not a mounted volume")
    checker = encryption_checker or (
        lambda path: is_encrypted_mount(path))
    if not checker(mount_root):
        raise PortablePreflightError(
            "host-managed volume encryption could not be verified; unlock an encrypted "
            "BitLocker, LUKS, or APFS volume before starting")
    return mount_root
