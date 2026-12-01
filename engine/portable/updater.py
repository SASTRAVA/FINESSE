"""Transactional application of verified offline FINESSE OCI image bundles."""
from __future__ import annotations

import json
import secrets
import subprocess
import time
from pathlib import Path
from typing import Callable
from urllib.error import URLError
from urllib.request import urlopen

from .signatures import SignatureVerificationError, verify_signed_bundle


class UpdateApplyError(RuntimeError):
    """A signed update failed to apply or its rollback did not complete."""


def _run(command: list[str], runner: Callable = subprocess.run) -> str:
    result = runner(command, check=False, capture_output=True, text=True)
    if result.returncode:
        detail = (result.stderr or result.stdout or "").strip()[-1000:]
        raise UpdateApplyError(f"command failed ({result.returncode}): {detail}")
    return (result.stdout or "").strip()


def _ready(url: str, timeout_seconds: int) -> bool:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        try:
            with urlopen(url, timeout=3) as response:
                body = json.loads(response.read(4096))
            if isinstance(body, dict) and body.get("status") == "ready":
                return True
        except (OSError, URLError, ValueError, json.JSONDecodeError):
            time.sleep(2)
    return False


def apply_signed_image_update(
    bundle_path: str | Path,
    manifest: dict,
    trusted_update_keys: dict[str, str] | str,
    *,
    env_file: str | Path,
    compose_file: str | Path,
    readiness_url: str,
    timeout_seconds: int = 180,
    runner: Callable = subprocess.run,
    readiness_check: Callable[[str, int], bool] = _ready,
) -> dict:
    """Verify before loading; preserve the prior image and restore it on failed health checks."""
    bundle = Path(bundle_path).resolve()
    env_path = Path(env_file).resolve()
    compose_path = Path(compose_file).resolve()
    if not bundle.is_file() or not env_path.is_file() or not compose_path.is_file():
        raise UpdateApplyError("bundle, portable env file, and Compose file must exist")
    if not 1 <= timeout_seconds <= 1800:
        raise ValueError("update readiness timeout must be between 1 and 1800 seconds")
    try:
        claims = verify_signed_bundle(bundle, manifest, trusted_update_keys)
    except SignatureVerificationError:
        raise

    image_ref = claims["image_ref"]
    rollback_ref = (
        f"finesse-portable:rollback-{claims['bundle_id']}-{secrets.token_hex(4)}")
    compose_prefix = [
        "docker", "compose", "--env-file", str(env_path),
        "-f", str(compose_path),
    ]
    previous_id = _run(
        ["docker", "image", "inspect", "--format={{.Id}}", image_ref], runner)
    _run(["docker", "image", "tag", previous_id, rollback_ref], runner)
    try:
        _run(["docker", "image", "load", "--input", str(bundle)], runner)
        updated_id = _run(
            ["docker", "image", "inspect", "--format={{.Id}}", image_ref], runner)
        if updated_id == previous_id:
            raise UpdateApplyError("bundle did not install a new image under the signed image tag")
        _run(compose_prefix + ["up", "--no-build", "-d", "api"], runner)
        if not readiness_check(readiness_url, timeout_seconds):
            raise UpdateApplyError("updated FINESSE API did not become ready")
    except Exception as update_error:
        try:
            _run(["docker", "image", "tag", rollback_ref, image_ref], runner)
            _run(compose_prefix + ["up", "--no-build", "-d", "api"], runner)
            if not readiness_check(readiness_url, timeout_seconds):
                raise UpdateApplyError("previous FINESSE image did not become ready after rollback")
        except Exception as rollback_error:
            raise UpdateApplyError(
                f"update failed ({update_error}); rollback failed ({rollback_error})") from (
                    rollback_error)
        raise
    return claims
