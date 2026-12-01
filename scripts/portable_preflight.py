"""Verify host encryption and portable configuration before starting FINESSE."""
from __future__ import annotations

import argparse
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def main() -> int:
    from engine.portable.preflight import (
        PortablePreflightError,
        validate_portable_preflight,
    )

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", type=Path, default=ROOT / ".env.portable")
    parser.add_argument("--compose-file", type=Path,
                        default=ROOT / "deploy" / "compose.portable.yaml")
    args = parser.parse_args()
    try:
        mount_root = validate_portable_preflight(
            project_root=ROOT,
            env_file=args.env_file,
            compose_file=args.compose_file,
        )
    except (OSError, PortablePreflightError) as exc:
        parser.exit(2, f"portable preflight failed: {exc}\n")
    print(f"Portable host configuration and encrypted volume verified: {mount_root}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
