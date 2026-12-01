from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from engine.db.storage import PlatformStorage
from engine.provisioning.manifest import (
    AutomationPackRegistry,
    ManifestRejected,
    load_manifest,
    manifest_digest,
    validate_manifest,
)
from engine.provisioning.models import AutomationPackManifest, TenantBusinessProfile

PACK_PATH = Path(__file__).resolve().parents[1] / "packs" / "starter_growth" / "manifest.json"
CAPABILITIES = {"vault_search", "web_search", "github_create_issue"}
WRITE_CAPABILITIES = {"github_create_issue"}


def _profile(*, connectors: list[str] | None = None) -> TenantBusinessProfile:
    return TenantBusinessProfile(
        industry="professional services",
        goals=["Improve qualified lead conversion"],
        constraints=["No unapproved external communication"],
        approved_connectors=connectors or [],
        llm_preference="local",
    )


def _manifest(path: Path = PACK_PATH) -> AutomationPackManifest:
    return load_manifest(
        path,
        available_capabilities=CAPABILITIES,
        write_capabilities=WRITE_CAPABILITIES,
    )


def _registry(tmp_path: Path) -> AutomationPackRegistry:
    return AutomationPackRegistry(
        PlatformStorage(str(tmp_path / "provisioning.db")),
        available_capabilities=CAPABILITIES,
        write_capabilities=WRITE_CAPABILITIES,
    )


def test_starter_manifest_is_valid_and_has_three_approval_gated_definitions():
    manifest = _manifest()

    assert len(manifest.automations) == 3
    assert manifest.required_connectors == ["github"]
    assert manifest.automations[-1].approval_required is True
    assert manifest.automations[-1].external_side_effects == ["github_issue_create"]


def test_loader_rejects_unknown_fields_and_executable_inputs(tmp_path):
    payload = json.loads(PACK_PATH.read_text(encoding="utf-8"))
    payload["automations"][0]["script"] = "arbitrary code"
    unknown_path = tmp_path / "unknown.json"
    unknown_path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(ManifestRejected, match="schema version"):
        load_manifest(
            unknown_path,
            available_capabilities=CAPABILITIES,
            write_capabilities=WRITE_CAPABILITIES,
        )

    payload = json.loads(PACK_PATH.read_text(encoding="utf-8"))
    payload["automations"][0]["steps"][0]["inputs"]["script"] = "arbitrary code"
    executable_path = tmp_path / "executable.json"
    executable_path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(ManifestRejected, match="executable"):
        load_manifest(
            executable_path,
            available_capabilities=CAPABILITIES,
            write_capabilities=WRITE_CAPABILITIES,
        )


def test_manifest_rejects_unregistered_tools_and_unapproved_side_effects():
    payload = json.loads(PACK_PATH.read_text(encoding="utf-8"))
    payload["automations"][0]["steps"][0]["capability"] = "unknown_tool"
    payload["automations"][0]["permissions"] = ["tool:unknown_tool:invoke"]
    with pytest.raises(ManifestRejected, match="unregistered"):
        validate_manifest(
            AutomationPackManifest.model_validate(payload),
            available_capabilities=CAPABILITIES,
            write_capabilities=WRITE_CAPABILITIES,
        )

    payload = json.loads(PACK_PATH.read_text(encoding="utf-8"))
    payload["automations"][-1]["approval_required"] = False
    with pytest.raises(ManifestRejected, match="approval"):
        validate_manifest(
            AutomationPackManifest.model_validate(payload),
            available_capabilities=CAPABILITIES,
            write_capabilities=WRITE_CAPABILITIES,
        )


def test_tenant_profile_pins_activation_and_rollback_are_isolated(tmp_path):
    registry = _registry(tmp_path)
    manifest_v1 = _manifest()
    manifest_v2_data = json.loads(PACK_PATH.read_text(encoding="utf-8"))
    manifest_v2_data["version"] = "1.1.0"
    manifest_v2 = AutomationPackManifest.model_validate(manifest_v2_data)
    registry.save_profile("tenant-a", _profile(connectors=["github"]))
    registry.save_profile("tenant-b", _profile())

    assert manifest_v1.tier == "starter"
    digest_v1 = registry.register_reviewed_version(
        "tenant-a", manifest_v1, reviewed_by="consultant-a")
    assert digest_v1 == manifest_digest(manifest_v1)
    registry.register_reviewed_version("tenant-a", manifest_v2, reviewed_by="consultant-a")
    registry.activate("tenant-a", "starter_growth", "1.0.0")
    registry.activate("tenant-a", "starter_growth", "1.1.0")

    assert registry.get_active("tenant-a", "starter_growth").version == "1.1.0"
    assert registry.rollback("tenant-a", "starter_growth")["active_version"] == "1.0.0"
    assert registry.get_active("tenant-a", "starter_growth").version == "1.0.0"
    assert registry.get_active("tenant-b", "starter_growth") is None
    assert registry.get_profile("tenant-b").approved_connectors == []
    with pytest.raises(KeyError):
        registry.activate("tenant-b", "starter_growth", "1.0.0")


def test_activation_fails_when_tenant_has_not_approved_required_connectors(tmp_path):
    registry = _registry(tmp_path)
    registry.save_profile("tenant-a", _profile())
    registry.register_reviewed_version(
        "tenant-a", _manifest(), reviewed_by="consultant-a")

    with pytest.raises(ManifestRejected, match="not approved"):
        registry.activate("tenant-a", "starter_growth", "1.0.0")


def test_active_pack_stops_resolving_after_required_connector_is_revoked(tmp_path):
    registry = _registry(tmp_path)
    registry.save_profile("tenant-a", _profile(connectors=["github"]))
    registry.register_reviewed_version(
        "tenant-a", _manifest(), reviewed_by="consultant-a")
    registry.activate("tenant-a", "starter_growth", "1.0.0")
    registry.save_profile("tenant-a", _profile())

    with pytest.raises(ManifestRejected, match="not approved"):
        registry.get_active("tenant-a", "starter_growth")


def test_tenant_id_is_not_accepted_as_client_profile_data():
    profile = _profile().model_dump()
    profile["tenant_id"] = "tenant-a"

    with pytest.raises(ValidationError, match="Extra inputs"):
        TenantBusinessProfile.model_validate(profile)


def test_registered_pack_versions_are_immutable(tmp_path):
    registry = _registry(tmp_path)
    original = _manifest()
    registry.register_reviewed_version("tenant-a", original, reviewed_by="consultant-a")

    altered_data = json.loads(PACK_PATH.read_text(encoding="utf-8"))
    altered_data["automations"][0]["description"] = "Changed without a version bump."
    altered = AutomationPackManifest.model_validate(altered_data)
    with pytest.raises(ManifestRejected, match="immutable"):
        registry.register_reviewed_version(
            "tenant-a", altered, reviewed_by="consultant-a")
