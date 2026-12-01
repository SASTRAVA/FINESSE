"""Verify a signed FINESSE update bundle without extracting or installing it."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

def main() -> int:
    from engine.portable.signatures import SignatureVerificationError, verify_signed_bundle
    from engine.portable.license_gate import parse_public_keyring

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bundle", type=Path)
    parser.add_argument("manifest", type=Path,
                        help="Detached signed JSON manifest for the bundle")
    parser.add_argument("--public-key",
                        help="Trusted Ed25519 public key in PEM or base64 raw form")
    parser.add_argument("--keyring",
                        help="JSON object mapping trusted key IDs to PEM/base64 public keys")
    args = parser.parse_args()
    try:
        if args.manifest.stat().st_size > 64 * 1024:
            raise SignatureVerificationError("bundle manifest exceeds the 64 KiB size limit")
        manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
        keyring = parse_public_keyring(args.keyring or "")
        keys = keyring or ({"primary": args.public_key} if args.public_key else {})
        if not keys:
            raise SignatureVerificationError("supply --public-key or --keyring")
        claims = verify_signed_bundle(args.bundle, manifest, keys)
    except (OSError, UnicodeError, json.JSONDecodeError, SignatureVerificationError) as exc:
        parser.error(f"bundle verification failed: {exc}")
    print(json.dumps({"verified": True, "bundle_id": claims["bundle_id"],
                      "sha256": claims["sha256"], "size_bytes": claims["size_bytes"]},
                     sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
