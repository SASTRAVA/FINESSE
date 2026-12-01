"""Fail-closed runtime gate for signed portable deployments."""
from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path

from .signatures import SignatureVerificationError, verify_license


def parse_public_keyring(encoded: str) -> dict[str, str] | None:
    if not encoded.strip():
        return None
    try:
        keyring = json.loads(encoded)
    except json.JSONDecodeError as exc:
        raise SignatureVerificationError("portable license keyring is invalid JSON") from exc
    if (not isinstance(keyring, dict) or not keyring
            or any(not isinstance(key_id, str) or not isinstance(key, str)
                   for key_id, key in keyring.items())):
        raise SignatureVerificationError("portable license keyring must map key IDs to keys")
    return keyring


def validate_portable_license(*, required: bool, license_file: str | Path,
                              public_key: str = "", keyring: Mapping[str, str] | None = None,
                              tenant_id: str,
                              now: int | None = None) -> dict | None:
    """Validate an offline license against trusted keys and its tenant identity."""
    if not required:
        return None
    if not tenant_id.strip():
        raise SignatureVerificationError(
            "portable license tenant identity is not configured")
    trusted_keys = dict(keyring or {})
    if public_key.strip():
        trusted_keys.setdefault("primary", public_key)
    if not trusted_keys:
        raise SignatureVerificationError("portable license trust keys are not configured")
    if any(not isinstance(key_id, str) or not key_id.strip()
           or not isinstance(value, str) or not value.strip()
           for key_id, value in trusted_keys.items()):
        raise SignatureVerificationError("portable license trust keyring is invalid")
    try:
        path = Path(license_file)
        if path.stat().st_size > 64 * 1024:
            raise SignatureVerificationError("portable license document exceeds the size limit")
        document = json.loads(path.read_text(encoding="utf-8"))
    except SignatureVerificationError:
        raise
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise SignatureVerificationError("portable license document is unavailable or invalid") from exc
    claims = verify_license(document, trusted_keys, now=now)
    if claims["tenant_id"] != tenant_id:
        raise SignatureVerificationError("portable license tenant does not match this installation")
    return claims


def validate_license_pack_pin(claims: dict, registry) -> None:
    """Require the registered active pack to match the signed license entitlement."""
    from ..provisioning.manifest import ManifestRejected

    try:
        manifest = registry.get_active(claims["tenant_id"], claims["pack_id"])
    except (KeyError, ValueError, ManifestRejected) as exc:
        raise SignatureVerificationError(
            "licensed automation pack is unavailable or invalid") from exc
    if (manifest is None
            or manifest.version != claims["pack_version"]
            or manifest.tier != claims["tier"]):
        raise SignatureVerificationError(
            "active automation pack or tier does not match the signed license")
    pin = registry.repository.get(
        "tenant_automation_pack_pins", claims["tenant_id"], claims["pack_id"])
    record = registry.repository.get(
        "tenant_automation_packs", claims["tenant_id"],
        f"{claims['pack_id']}:{claims['pack_version']}")
    if (not pin or not record
            or pin.get("manifest_sha256") != claims["manifest_sha256"]
            or record.get("manifest_sha256") != claims["manifest_sha256"]):
        raise SignatureVerificationError(
            "active automation manifest digest does not match the signed license")
