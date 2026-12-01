import base64
import hashlib
import json
import time

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from engine.portable.license_gate import (
    validate_license_pack_pin,
    validate_portable_license,
)
from engine.portable.preflight import (
    PortablePreflightError,
    validate_portable_preflight,
)
from engine.portable.signatures import (
    SignatureVerificationError,
    canonical_json,
    verify_license,
    verify_signed_bundle,
)


@pytest.fixture
def signer():
    private = Ed25519PrivateKey.generate()
    public = private.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    public_text = base64.b64encode(public).decode("ascii")

    def sign(claims):
        signature = private.sign(canonical_json(claims))
        return {"claims": claims, "signature": base64.b64encode(signature).decode("ascii")}

    return public_text, sign


def test_offline_license_is_verified_and_expiry_is_enforced(signer):
    public_key, sign = signer
    claims = {"product": "FINESSE", "license_id": "lic-1", "tenant_id": "tenant-1",
              "key_id": "primary", "pack_id": "starter_growth", "pack_version": "1.0.0",
              "manifest_sha256": "a" * 64, "tier": "starter", "features": ["offline"],
              "issued_at": 100, "not_before": 100,
              "expires_at": 500}
    assert verify_license(sign(claims), public_key, now=200) == claims

    with pytest.raises(SignatureVerificationError, match="currently valid"):
        verify_license(sign(claims), public_key, now=500)


def test_license_rejects_claim_tampering(signer):
    public_key, sign = signer
    claims = {"product": "FINESSE", "license_id": "lic-1", "tenant_id": "tenant-1",
              "key_id": "primary", "pack_id": "starter_growth", "pack_version": "1.0.0",
              "manifest_sha256": "a" * 64, "tier": "starter", "features": [],
              "issued_at": 100, "expires_at": 500}
    document = sign(claims)
    document["claims"]["tenant_id"] = "other-tenant"
    with pytest.raises(SignatureVerificationError, match="signature"):
        verify_license(document, public_key, now=200)


def test_signed_update_bundle_is_hashed_before_acceptance(tmp_path, signer):
    public_key, sign = signer
    bundle = tmp_path / "update.tar"
    bundle.write_bytes(b"signed update bytes")
    content = bundle.read_bytes()
    claims = {"product": "FINESSE", "bundle_id": "update-1", "key_id": "primary",
              "version": "1.0.1", "image_ref": "finesse-portable:local",
              "sha256": hashlib.sha256(content).hexdigest(), "size_bytes": len(content)}
    assert verify_signed_bundle(bundle, sign(claims), public_key) == claims

    bundle.write_bytes(b"tampered update")
    with pytest.raises(SignatureVerificationError, match="content"):
        verify_signed_bundle(bundle, sign(claims), public_key)


def test_runtime_license_gate_is_optional_then_enforces_signature_tenant_and_expiry(
        tmp_path, signer):
    public_key, sign = signer
    claims = {"product": "FINESSE", "license_id": "lic-1", "tenant_id": "tenant-1",
              "key_id": "primary", "pack_id": "starter_growth", "pack_version": "1.0.0",
              "manifest_sha256": "a" * 64, "tier": "starter", "features": ["offline"],
              "issued_at": 100, "not_before": 100,
              "expires_at": 500}
    license_file = tmp_path / "license.json"
    license_file.write_text(json.dumps(sign(claims)), encoding="utf-8")
    assert validate_portable_license(required=False, license_file="missing", public_key="",
                                     tenant_id="", now=200) is None
    assert validate_portable_license(required=True, license_file=license_file,
                                     public_key=public_key, tenant_id="tenant-1",
                                     now=200) == claims
    with pytest.raises(SignatureVerificationError, match="unavailable"):
        validate_portable_license(required=True, license_file=tmp_path / "missing.json",
                                  public_key=public_key, tenant_id="tenant-1", now=200)
    with pytest.raises(SignatureVerificationError, match="tenant"):
        validate_portable_license(required=True, license_file=license_file,
                                  public_key=public_key, tenant_id="other", now=200)


def test_license_keyring_and_pack_pin_are_enforced(tmp_path, signer):
    import json
    from types import SimpleNamespace

    public_key, sign = signer
    claims = {"product": "FINESSE", "license_id": "lic-1", "tenant_id": "tenant-1",
              "key_id": "signing-2026", "pack_id": "starter_growth",
              "pack_version": "1.0.0", "manifest_sha256": "a" * 64, "tier": "starter",
              "features": ["offline"],
              "issued_at": 100, "not_before": 100, "expires_at": 500}
    license_file = tmp_path / "license.json"
    license_file.write_text(json.dumps(sign(claims)), encoding="utf-8")
    verified = validate_portable_license(
        required=True, license_file=license_file, tenant_id="tenant-1",
        keyring={"signing-2026": public_key}, now=200)

    manifest = SimpleNamespace(
        pack_id="starter_growth", version="1.0.0", tier="starter")

    class Registry:
        class Repository:
            digest = "a" * 64

            def get(self, table, tenant_id, record_id):
                if table == "tenant_automation_pack_pins":
                    return {"manifest_sha256": self.digest}
                if table == "tenant_automation_packs":
                    return {"manifest_sha256": self.digest}
                return None

        repository = Repository()

        def get_active(self, tenant_id, pack_id):
            assert tenant_id == "tenant-1"
            assert pack_id == "starter_growth"
            return manifest

    validate_license_pack_pin(verified, Registry())
    manifest.version = "1.0.1"
    with pytest.raises(SignatureVerificationError, match="does not match"):
        validate_license_pack_pin(verified, Registry())
    manifest.version = "1.0.0"
    Registry.repository.digest = "b" * 64
    with pytest.raises(SignatureVerificationError, match="digest"):
        validate_license_pack_pin(verified, Registry())

    with pytest.raises(SignatureVerificationError, match="key ID is not trusted"):
        validate_portable_license(
            required=True, license_file=license_file, tenant_id="tenant-1",
            keyring={"other-key": public_key}, now=200)


def test_host_preflight_checks_signed_license_and_tenant(tmp_path, signer):
    public_key, sign = signer
    root = tmp_path / "ssd"
    project = root / "finesse"
    project.mkdir(parents=True)
    env_file = project / ".env.portable"
    env_file.write_text(
        "PORTABLE_TENANT_ID=tenant-1\n"
        "PORTABLE_LICENSE_REQUIRED=true\n"
        f"PORTABLE_LICENSE_PUBLIC_KEY={public_key}\n"
        "PORTABLE_UPDATE_PUBLIC_KEY=update-key\n"
        f"FINESSE_SSD_ROOT={root}\n",
        encoding="utf-8",
    )
    compose_file = project / "compose.yaml"
    compose_file.write_text("services: {}\n", encoding="utf-8")
    license_file = root / "license.json"
    now = int(time.time())
    claims = {
        "product": "FINESSE", "license_id": "pilot-1",
        "tenant_id": "tenant-1", "key_id": "primary",
        "pack_id": "starter_growth", "pack_version": "1.0.0",
        "manifest_sha256": "a" * 64, "tier": "starter", "features": [],
        "issued_at": now - 1, "not_before": now - 1, "expires_at": now + 3600,
    }
    license_file.write_text(json.dumps(sign(claims)), encoding="utf-8")

    validate_portable_preflight(
        project_root=project, env_file=env_file, compose_file=compose_file,
        mount_checker=lambda _path: True,
        encryption_checker=lambda _path: True,
        verify_signed_license=True, license_file=license_file)

    claims["tenant_id"] = "tenant-2"
    license_file.write_text(json.dumps(sign(claims)), encoding="utf-8")
    with pytest.raises(PortablePreflightError, match="tenant does not match"):
        validate_portable_preflight(
            project_root=project, env_file=env_file, compose_file=compose_file,
            mount_checker=lambda _path: True,
            encryption_checker=lambda _path: True,
            verify_signed_license=True, license_file=license_file)
