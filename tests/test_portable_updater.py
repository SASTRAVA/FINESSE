import base64
import hashlib
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from engine.portable.signatures import (
    SignatureVerificationError,
    canonical_json,
)
from engine.portable.updater import apply_signed_image_update


@pytest.fixture
def signed_bundle(tmp_path):
    private = Ed25519PrivateKey.generate()
    public = base64.b64encode(private.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw)).decode("ascii")
    bundle = tmp_path / "oci-images.tar"
    bundle.write_bytes(b"synthetic signed OCI image archive")
    claims = {
        "product": "FINESSE",
        "bundle_id": "release-1",
        "key_id": "update-2026",
        "version": "1.2.0",
        "image_ref": "finesse-portable:local",
        "sha256": hashlib.sha256(bundle.read_bytes()).hexdigest(),
        "size_bytes": bundle.stat().st_size,
    }
    manifest = {
        "claims": claims,
        "signature": base64.b64encode(
            private.sign(canonical_json(claims))).decode("ascii"),
    }
    env_file = tmp_path / ".env.portable"
    env_file.write_text("FINESSE_PORT=8600\n", encoding="utf-8")
    compose_file = tmp_path / "compose.yaml"
    compose_file.write_text("services: {}\n", encoding="utf-8")
    return bundle, manifest, {"update-2026": public}, env_file, compose_file


def test_signed_update_loads_image_and_reaches_ready(signed_bundle):
    bundle, manifest, keys, env_file, compose_file = signed_bundle
    image = {"id": "sha256:old"}
    calls = []

    def runner(command, **_kwargs):
        calls.append(command)
        if command[:4] == ["docker", "image", "inspect", "--format={{.Id}}"]:
            return SimpleNamespace(returncode=0, stdout=image["id"], stderr="")
        if command[:3] == ["docker", "image", "load"]:
            image["id"] = "sha256:new"
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    ready_calls = []

    def ready(url, timeout):
        ready_calls.append((url, timeout))
        return True

    claims = apply_signed_image_update(
        bundle, manifest, keys, env_file=env_file, compose_file=compose_file,
        readiness_url="http://127.0.0.1:8600/readyz", runner=runner,
        readiness_check=ready)
    assert claims["version"] == "1.2.0"
    assert image["id"] == "sha256:new"
    assert len(ready_calls) == 1
    assert any(
        "rollback-release-1" in argument
        for command in calls for argument in command
    )


def test_failed_update_restores_previous_image(signed_bundle):
    bundle, manifest, keys, env_file, compose_file = signed_bundle
    image = {"id": "sha256:old"}
    calls = []

    def runner(command, **_kwargs):
        calls.append(command)
        if command[:4] == ["docker", "image", "inspect", "--format={{.Id}}"]:
            return SimpleNamespace(returncode=0, stdout=image["id"], stderr="")
        if command[:3] == ["docker", "image", "load"]:
            image["id"] = "sha256:new"
        if (command[:3] == ["docker", "image", "tag"]
                and command[3].startswith("finesse-portable:rollback-release-1-")):
            image["id"] = "sha256:old"
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    readiness_results = iter([False, True])
    with pytest.raises(RuntimeError, match="did not become ready"):
        apply_signed_image_update(
            bundle, manifest, keys, env_file=env_file, compose_file=compose_file,
            readiness_url="http://127.0.0.1:8600/readyz", runner=runner,
            readiness_check=lambda _url, _timeout: next(readiness_results))
    assert image["id"] == "sha256:old"
    assert any(command[-4:] == ["up", "--no-build", "-d", "api"] for command in calls)
    assert calls[-2][:3] == ["docker", "image", "tag"]


def test_update_rejects_bundle_tampering_before_running_docker(signed_bundle):
    bundle, manifest, keys, env_file, compose_file = signed_bundle
    bundle.write_bytes(b"tampered archive")
    calls = []
    with pytest.raises(SignatureVerificationError, match="content"):
        apply_signed_image_update(
            bundle, manifest, keys, env_file=env_file, compose_file=compose_file,
            readiness_url="http://127.0.0.1:8600/readyz",
            runner=lambda command, **_kwargs: calls.append(command))
    assert calls == []
