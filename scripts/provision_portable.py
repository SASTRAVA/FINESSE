"""Provision a licensed tenant profile and exact reviewed automation-pack version."""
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
    parser.add_argument("--profile", required=True, type=Path,
                        help="TenantBusinessProfile JSON prepared during consultation")
    parser.add_argument("--manifest", required=True, type=Path,
                        help="Reviewed Phase 2 AutomationPackManifest JSON")
    parser.add_argument("--reviewed-by", required=True,
                        help="SASTRAVA reviewer identity recorded with the pinned version")
    parser.add_argument("--print-license-claims", action="store_true",
                        help="Print the exact entitlement claims to sign before provisioning")
    parser.add_argument("--license-id", default="<issued-license-id>")
    parser.add_argument("--key-id", default="primary")
    parser.add_argument("--env-file", type=Path, default=ROOT / ".env.portable")
    args = parser.parse_args()
    if not args.profile.is_file() or args.profile.stat().st_size > 64 * 1024:
        parser.error("profile JSON must exist and be at most 64 KiB")
    if not args.manifest.is_file() or args.manifest.stat().st_size > 256 * 1024:
        parser.error("manifest JSON must exist and be at most 256 KiB")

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
        from engine.provisioning.models import TenantBusinessProfile

        validate_portable_preflight(
            project_root=ROOT,
            env_file=args.env_file.resolve(),
            compose_file=ROOT / "deploy" / "compose.portable.yaml",
        )
        cfg.DATA.mkdir(parents=True, exist_ok=True)

        from engine.db.storage import storage
        from engine.portable.license_gate import (
            parse_public_keyring,
            validate_license_pack_pin,
            validate_portable_license,
        )
        from engine.provisioning.manifest import (
            AutomationPackRegistry,
            load_manifest,
            manifest_digest,
        )
        tenant_id = cfg.PORTABLE_TENANT_ID
        if not tenant_id:
            raise ValueError("PORTABLE_TENANT_ID must be configured")
        license_keyring = parse_public_keyring(cfg.PORTABLE_LICENSE_KEYRING) or {}
        if cfg.PORTABLE_LICENSE_PUBLIC_KEY:
            license_keyring.setdefault("primary", cfg.PORTABLE_LICENSE_PUBLIC_KEY)
        if args.key_id not in license_keyring:
            raise ValueError("license key ID is not in the configured public keyring")
        profile_data = json.loads(args.profile.read_text(encoding="utf-8"))
        profile = TenantBusinessProfile.model_validate(profile_data)
        manifest = load_manifest(args.manifest)
        digest = manifest_digest(manifest)
        if args.print_license_claims:
            print(json.dumps({
                "claims_template": {
                    "product": "FINESSE",
                    "license_id": args.license_id,
                    "key_id": args.key_id,
                    "tenant_id": tenant_id,
                    "pack_id": manifest.pack_id,
                    "pack_version": manifest.version,
                    "manifest_sha256": digest,
                    "tier": manifest.tier,
                    "features": ["portable"],
                    "issued_at": 0,
                    "not_before": 0,
                    "expires_at": 0,
                },
                "note": "Set license_id and Unix timestamps, sign canonical claims offline.",
            }, sort_keys=True))
            return 0

        license_claims = validate_portable_license(
            required=True,
            license_file=cfg.PORTABLE_LICENSE_FILE,
            public_key=cfg.PORTABLE_LICENSE_PUBLIC_KEY,
            keyring=license_keyring,
            tenant_id=tenant_id,
        )
        if (manifest.pack_id != license_claims["pack_id"]
                or manifest.version != license_claims["pack_version"]
                or manifest.tier != license_claims["tier"]
                or digest != license_claims["manifest_sha256"]):
            raise ValueError("reviewed manifest pin or tier does not match the signed license")

        registry = AutomationPackRegistry(storage)
        registry.save_profile(tenant_id, profile)
        manifest_digest = registry.register_reviewed_version(
            tenant_id, manifest, reviewed_by=args.reviewed_by)
        if manifest_digest != license_claims["manifest_sha256"]:
            raise ValueError("reviewed manifest digest does not match the signed license")
        registry.activate(tenant_id, manifest.pack_id, manifest.version)
        validate_license_pack_pin(license_claims, registry)
        print(json.dumps({
            "provisioned": True,
            "tenant_id": tenant_id,
            "pack_id": manifest.pack_id,
            "version": manifest.version,
            "tier": manifest.tier,
            "manifest_sha256": manifest_digest,
        }, sort_keys=True))
        return 0
    except (
        OSError,
        ValueError,
        RuntimeError,
        sqlite3.Error,
        json.JSONDecodeError,
    ) as exc:
        parser.exit(2, f"portable provisioning failed: {exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
