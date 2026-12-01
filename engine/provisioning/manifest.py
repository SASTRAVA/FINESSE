"""Strict, tenant-scoped loading and version management for automation packs."""
from __future__ import annotations

import hashlib
import json
import math
import re
import threading
import time
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from ..db.storage import PlatformStorage, storage
from .models import SUPPORTED_CONNECTORS, AutomationPackManifest, TenantBusinessProfile

MAX_MANIFEST_BYTES = 256 * 1024
_EXECUTABLE_KEYS = {
    "code", "command", "entrypoint", "exec", "executable", "interpreter", "script", "shell",
}
_PACK_ID = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
_VERSION = re.compile(r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$")
_CAPABILITY_CONNECTORS = {"github_create_issue": "github"}
_CAPABILITY_SIDE_EFFECTS = {"github_create_issue": "github_issue_create"}


class ManifestRejected(ValueError):
    pass


def _canonical_json(value: dict) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                      allow_nan=False).encode("utf-8")


def _digest(value: dict) -> str:
    return hashlib.sha256(_canonical_json(value)).hexdigest()


def manifest_digest(manifest: AutomationPackManifest) -> str:
    """Return the version-pinned digest for a validated manifest model."""
    return _digest(manifest.model_dump(mode="json"))


def _registered_capabilities() -> tuple[set[str], set[str]]:
    from ..mcp import mcp

    tools = mcp.all()
    return ({tool.name for tool in tools}, {tool.name for tool in tools if tool.write})


def _reject_executable_inputs(value: Any) -> None:
    if isinstance(value, dict):
        for key, child in value.items():
            if not isinstance(key, str):
                raise ManifestRejected("manifest input keys must be strings")
            if key.casefold() in _EXECUTABLE_KEYS:
                raise ManifestRejected("manifest must not contain executable instructions")
            _reject_executable_inputs(child)
    elif isinstance(value, list):
        for child in value:
            _reject_executable_inputs(child)
    elif isinstance(value, float) and not math.isfinite(value):
        raise ManifestRejected("manifest numbers must be finite JSON values")
    elif not isinstance(value, (str, int, float, bool, type(None))):
        raise ManifestRejected("manifest inputs must contain JSON data only")


def validate_manifest(
    manifest: AutomationPackManifest,
    *,
    available_capabilities: set[str] | None = None,
    write_capabilities: set[str] | None = None,
) -> AutomationPackManifest:
    """Validate tool references and require approval for every consequential action."""
    if available_capabilities is None or write_capabilities is None:
        registered, writes = _registered_capabilities()
        if available_capabilities is None:
            available_capabilities = registered
        if write_capabilities is None:
            write_capabilities = writes

    if not set(manifest.required_connectors).issubset(SUPPORTED_CONNECTORS):
        raise ManifestRejected("manifest requires an unsupported connector")
    expected_connectors: set[str] = set()
    for automation in manifest.automations:
        capability_names = {step.capability for step in automation.steps}
        unknown = capability_names - available_capabilities
        if unknown:
            raise ManifestRejected(
                "automation references unregistered capabilities: "
                + ", ".join(sorted(unknown)))
        declared_permissions = set(automation.permissions)
        expected_permissions = {f"tool:{name}:invoke" for name in capability_names}
        if not expected_permissions.issubset(declared_permissions):
            raise ManifestRejected("each capability must have an explicit least-privilege permission")
        if declared_permissions - expected_permissions:
            raise ManifestRejected("automation permissions must match its declared capabilities")
        expected_side_effects = {
            _CAPABILITY_SIDE_EFFECTS[name]
            for name in capability_names if name in _CAPABILITY_SIDE_EFFECTS
        }
        if set(automation.external_side_effects) != expected_side_effects:
            raise ManifestRejected("external side effects must exactly match declared capabilities")
        expected_connectors.update(
            _CAPABILITY_CONNECTORS[name]
            for name in capability_names if name in _CAPABILITY_CONNECTORS
        )
        if (any(step.capability in write_capabilities for step in automation.steps)
                and not automation.approval_required):
            raise ManifestRejected("write capabilities require human approval")
        if automation.external_side_effects and not automation.approval_required:
            raise ManifestRejected("external side effects require human approval")
        for step in automation.steps:
            _reject_executable_inputs(step.inputs)
    if set(manifest.required_connectors) != expected_connectors:
        raise ManifestRejected("required connectors must exactly match declared capabilities")
    return manifest


def load_manifest(
    path: str | Path,
    *,
    available_capabilities: set[str] | None = None,
    write_capabilities: set[str] | None = None,
) -> AutomationPackManifest:
    """Load a bounded JSON manifest; loading never evaluates or executes its content."""
    try:
        raw = Path(path).read_bytes()
    except OSError as exc:
        raise ManifestRejected("manifest file could not be read") from exc
    if len(raw) > MAX_MANIFEST_BYTES:
        raise ManifestRejected("manifest exceeds the 256 KiB size limit")
    try:
        parsed = json.loads(raw, parse_constant=_reject_json_constant)
        manifest = AutomationPackManifest.model_validate(parsed)
    except (UnicodeDecodeError, json.JSONDecodeError, ValidationError, TypeError, ValueError) as exc:
        raise ManifestRejected("manifest is invalid JSON or does not match schema version 1") from exc
    return validate_manifest(
        manifest,
        available_capabilities=available_capabilities,
        write_capabilities=write_capabilities,
    )


def _reject_json_constant(value: str):
    raise ValueError(f"non-standard JSON constant: {value}")


class AutomationPackRegistry:
    """Persists immutable reviewed versions and tenant-specific active-version pins."""

    def __init__(
        self,
        repository: PlatformStorage = storage,
        *,
        available_capabilities: set[str] | None = None,
        write_capabilities: set[str] | None = None,
    ):
        self.repository = repository
        self.available_capabilities = available_capabilities
        self.write_capabilities = write_capabilities
        self._lock = threading.RLock()

    @staticmethod
    def _tenant(tenant_id: str) -> None:
        if not isinstance(tenant_id, str) or not tenant_id.strip():
            raise ValueError("tenant_id is required")

    def save_profile(self, tenant_id: str, profile: TenantBusinessProfile) -> dict:
        self._tenant(tenant_id)
        return self.repository.put(
            "tenant_business_profiles", tenant_id, "profile",
            profile.model_dump(mode="json"),
        )

    def get_profile(self, tenant_id: str) -> TenantBusinessProfile | None:
        self._tenant(tenant_id)
        value = self.repository.get("tenant_business_profiles", tenant_id, "profile")
        if value is None:
            return None
        value.pop("tenant_id", None)
        return TenantBusinessProfile.model_validate(value)

    def register_reviewed_version(
        self,
        tenant_id: str,
        manifest: AutomationPackManifest,
        *,
        reviewed_by: str,
    ) -> str:
        self._tenant(tenant_id)
        if not reviewed_by or not reviewed_by.strip():
            raise ValueError("reviewed_by is required")
        validate_manifest(
            manifest,
            available_capabilities=self.available_capabilities,
            write_capabilities=self.write_capabilities,
        )
        value = manifest.model_dump(mode="json")
        digest = manifest_digest(manifest)
        record_id = f"{manifest.pack_id}:{manifest.version}"
        record = {
            "manifest": value,
            "manifest_sha256": digest,
            "reviewed_by": reviewed_by.strip(),
            "registered_at": time.time(),
        }
        with self._lock:
            existing = self.repository.get("tenant_automation_packs", tenant_id, record_id)
            if existing:
                if existing.get("manifest_sha256") != digest:
                    raise ManifestRejected("registered pack versions are immutable")
                return digest
            self.repository.put("tenant_automation_packs", tenant_id, record_id, record)
        return digest

    def activate(self, tenant_id: str, pack_id: str, version: str) -> dict:
        return self._set_active(tenant_id, pack_id, version)

    def rollback(self, tenant_id: str, pack_id: str) -> dict:
        self._tenant(tenant_id)
        self._validate_pack_reference(pack_id)
        with self._lock:
            pin = self.repository.get("tenant_automation_pack_pins", tenant_id, pack_id)
            if not pin or not pin.get("history"):
                raise ManifestRejected("no previous active version is available for rollback")
            history = list(pin["history"])
            previous_version = history.pop()
            return self._set_active(
                tenant_id, pack_id, previous_version, history=history, push_current=False)

    def get_active(self, tenant_id: str, pack_id: str) -> AutomationPackManifest | None:
        self._tenant(tenant_id)
        self._validate_pack_reference(pack_id)
        pin = self.repository.get("tenant_automation_pack_pins", tenant_id, pack_id)
        if not pin:
            return None
        active_version = pin.get("active_version")
        if not isinstance(active_version, str) or not _VERSION.fullmatch(active_version):
            raise ManifestRejected("active pack version pin is invalid")
        record = self.repository.get(
            "tenant_automation_packs", tenant_id, f"{pack_id}:{active_version}")
        if (not record
                or record.get("manifest_sha256") != _digest(record.get("manifest", {}))
                or pin.get("manifest_sha256") != record.get("manifest_sha256")):
            raise ManifestRejected("active manifest is missing or its content pin has changed")
        try:
            manifest = AutomationPackManifest.model_validate(record["manifest"])
        except ValidationError as exc:
            raise ManifestRejected("active manifest no longer matches its pinned schema") from exc
        if manifest.pack_id != pack_id or manifest.version != active_version:
            raise ManifestRejected("active manifest does not match its version pin")
        validate_manifest(
            manifest,
            available_capabilities=self.available_capabilities,
            write_capabilities=self.write_capabilities,
        )
        profile = self.get_profile(tenant_id)
        if profile is None or not set(manifest.required_connectors).issubset(
                profile.approved_connectors):
            raise ManifestRejected("active pack requires a connector not approved for this tenant")
        return manifest

    def _set_active(
        self,
        tenant_id: str,
        pack_id: str,
        version: str,
        *,
        history: list[str] | None = None,
        push_current: bool = True,
    ) -> dict:
        self._tenant(tenant_id)
        self._validate_pack_reference(pack_id, version)
        with self._lock:
            record_id = f"{pack_id}:{version}"
            record = self.repository.get("tenant_automation_packs", tenant_id, record_id)
            if not record:
                raise KeyError(record_id)
            if record.get("manifest_sha256") != _digest(record.get("manifest", {})):
                raise ManifestRejected("manifest content does not match its registered pin")
            try:
                manifest = AutomationPackManifest.model_validate(record["manifest"])
            except ValidationError as exc:
                raise ManifestRejected("registered manifest does not match its schema") from exc
            if manifest.pack_id != pack_id or manifest.version != version:
                raise ManifestRejected("registered manifest does not match its version key")
            validate_manifest(
                manifest,
                available_capabilities=self.available_capabilities,
                write_capabilities=self.write_capabilities,
            )
            profile = self.get_profile(tenant_id)
            if profile is None:
                raise ManifestRejected("tenant business profile must be configured before activation")
            missing_connectors = set(manifest.required_connectors) - set(profile.approved_connectors)
            if missing_connectors:
                raise ManifestRejected(
                    "pack requires connectors not approved for this tenant: "
                    + ", ".join(sorted(missing_connectors)))

            pin = self.repository.get("tenant_automation_pack_pins", tenant_id, pack_id) or {
                "pack_id": pack_id, "active_version": None, "history": [],
            }
            prior_version = pin.get("active_version")
            next_history = list(pin.get("history", [])) if history is None else list(history)
            if prior_version == version:
                from ..orchestra.automation_worker import AutomationScheduler
                AutomationScheduler(self.repository).register_pack(
                    tenant_id, pack_id, version, record["manifest_sha256"],
                    manifest.automations)
                return pin
            if prior_version and push_current:
                next_history.append(prior_version)
            updated = {
                "pack_id": pack_id,
                "active_version": version,
                "manifest_sha256": record["manifest_sha256"],
                "history": next_history,
                "updated_at": time.time(),
            }
            result = self.repository.put(
                "tenant_automation_pack_pins", tenant_id, pack_id, updated)
            from ..orchestra.automation_worker import AutomationScheduler
            AutomationScheduler(self.repository).register_pack(
                tenant_id, pack_id, version, record["manifest_sha256"],
                manifest.automations)
            return result

    @staticmethod
    def _validate_pack_reference(pack_id: str, version: str | None = None) -> None:
        if not isinstance(pack_id, str) or not _PACK_ID.fullmatch(pack_id):
            raise ValueError("pack_id must be a lowercase identifier")
        if version is not None and (
                not isinstance(version, str) or not _VERSION.fullmatch(version)):
            raise ValueError("version must be a three-part semantic version")
