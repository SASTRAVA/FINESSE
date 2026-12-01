"""Verify and transactionally apply a signed offline FINESSE OCI image bundle."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sqlite3
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bundle", type=Path)
    parser.add_argument("manifest", type=Path,
                        help="detached Ed25519-signed JSON metadata for this OCI image tar")
    parser.add_argument("--env-file", type=Path, default=ROOT / ".env.portable")
    parser.add_argument("--compose-file", type=Path,
                        default=ROOT / "deploy" / "compose.portable.yaml")
    parser.add_argument("--timeout-seconds", type=int, default=180)
    args = parser.parse_args()
    if not 1 <= args.timeout_seconds <= 1800:
        parser.error("--timeout-seconds must be between 1 and 1800")
    if not args.manifest.is_file() or args.manifest.stat().st_size > 64 * 1024:
        parser.error("signed update manifest must exist and be at most 64 KiB")

    try:
        from dotenv import load_dotenv

        if not args.env_file.is_file():
            raise ValueError("portable environment file does not exist")
        load_dotenv(args.env_file.resolve(), override=True)
        os.environ["DEPLOYMENT_MODE"] = "portable_ssd"
        os.environ.setdefault("FINESSE_ENV", "production")
        os.environ.setdefault("FINESSE_DATA_DIR", str(ROOT / "portable-runtime" / "data"))

        from engine.config import cfg
        from engine.portable.preflight import validate_portable_preflight

        validate_portable_preflight(
            project_root=ROOT,
            env_file=args.env_file.resolve(),
            compose_file=args.compose_file.resolve(),
        )
        cfg.DATA.mkdir(parents=True, exist_ok=True)

        from engine.db.storage import storage
        from engine.portable.license_gate import (
            parse_public_keyring,
            validate_license_pack_pin,
            validate_portable_license,
        )
        from engine.portable.updater import apply_signed_image_update
        from engine.provisioning.manifest import AutomationPackRegistry

        tenant_id = cfg.PORTABLE_TENANT_ID
        if not tenant_id:
            raise ValueError("PORTABLE_TENANT_ID must be configured")
        license_claims = validate_portable_license(
            required=True,
            license_file=cfg.PORTABLE_LICENSE_FILE,
            public_key=cfg.PORTABLE_LICENSE_PUBLIC_KEY,
            keyring=parse_public_keyring(cfg.PORTABLE_LICENSE_KEYRING),
            tenant_id=tenant_id,
        )
        validate_license_pack_pin(license_claims, AutomationPackRegistry(storage))

        if not cfg.PORTABLE_UPDATE_PUBLIC_KEY and not cfg.PORTABLE_UPDATE_KEYRING:
            raise ValueError("portable update signing keys are not configured")
        trusted_keys = parse_public_keyring(cfg.PORTABLE_UPDATE_KEYRING)
        if trusted_keys is None:
            trusted_keys = {"primary": cfg.PORTABLE_UPDATE_PUBLIC_KEY}
        manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
        port = os.environ.get("FINESSE_PORT", "8600")
        claims = apply_signed_image_update(
            args.bundle,
            manifest,
            trusted_keys,
            env_file=args.env_file,
            compose_file=args.compose_file,
            readiness_url=f"http://127.0.0.1:{port}/readyz",
            timeout_seconds=args.timeout_seconds,
        )
        print(json.dumps({
            "updated": True,
            "bundle_id": claims["bundle_id"],
            "version": claims["version"],
            "sha256": claims["sha256"],
        }, sort_keys=True))
        return 0
    except (
        OSError,
        ValueError,
        RuntimeError,
        sqlite3.Error,
        json.JSONDecodeError,
    ) as exc:
        parser.exit(2, f"portable update failed: {exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
