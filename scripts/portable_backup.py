"""Create or restore an encrypted, tenant-scoped portable FINESSE backup."""
from __future__ import annotations

import argparse
import getpass
import os
from pathlib import Path
import sqlite3
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _configured_runtime(env_file: Path):
    from dotenv import load_dotenv

    if not env_file.is_file():
        raise ValueError(f"portable environment file not found: {env_file}")
    load_dotenv(env_file, override=True)
    os.environ["DEPLOYMENT_MODE"] = "portable_ssd"
    os.environ.setdefault("FINESSE_ENV", "production")
    os.environ.setdefault("FINESSE_DATA_DIR", str(ROOT / "portable-runtime" / "data"))
    from engine.config import cfg
    from engine.portable.preflight import validate_portable_preflight

    validate_portable_preflight(
        project_root=ROOT,
        env_file=env_file,
        compose_file=ROOT / "deploy" / "compose.portable.yaml",
        require_license=False,
    )
    cfg.DATA.mkdir(parents=True, exist_ok=True)

    from engine.db.storage import PlatformStorage

    tenant_id = cfg.PORTABLE_TENANT_ID
    if not tenant_id:
        raise ValueError("PORTABLE_TENANT_ID must be configured")
    repository = PlatformStorage(path=str(cfg.DATA / "platform.db"))
    return cfg, repository, tenant_id


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("create", "restore"))
    parser.add_argument("path", type=Path,
                        help="destination file for create; encrypted backup file for restore")
    parser.add_argument("--env-file", type=Path, default=ROOT / ".env.portable")
    args = parser.parse_args()
    repository = None
    try:
        cfg, repository, tenant_id = _configured_runtime(args.env_file.resolve())
        from engine.portable.backup import (
            backup_digest,
            create_encrypted_backup,
            restore_encrypted_backup,
        )

        if args.operation == "create":
            passphrase = getpass.getpass("Backup passphrase (minimum 12 characters): ")
            confirmation = getpass.getpass("Confirm backup passphrase: ")
            if passphrase != confirmation:
                raise ValueError("backup passphrases do not match")
            output = create_encrypted_backup(
                cfg.DATA / "platform.db", args.path.resolve(),
                tenant_id=tenant_id, passphrase=passphrase)
            print(f"Encrypted tenant backup created: {output}")
            print(f"SHA-256: {backup_digest(output)}")
        else:
            passphrase = getpass.getpass("Backup passphrase: ")
            restored = restore_encrypted_backup(
                cfg.DATA / "platform.db", args.path.resolve(),
                tenant_id=tenant_id, passphrase=passphrase)
            print(f"Restored {restored} tenant records into {tenant_id}.")
        return 0
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        parser.exit(2, f"portable backup {args.operation} failed: {exc}\n")
    finally:
        if repository is not None:
            repository.close()


if __name__ == "__main__":
    raise SystemExit(main())
