"""Run durable tenant automation jobs as a dedicated worker process."""
from __future__ import annotations

import asyncio


async def main() -> None:
    from ..config import cfg, validate_runtime_security
    from ..db.storage import storage
    from ..rag.store import store
    from .automation_worker import automation_scheduler

    validate_runtime_security()
    portable_license = None
    if cfg.DEPLOYMENT_MODE == "portable_ssd":
        from ..portable.license_gate import (
            parse_public_keyring,
            validate_portable_license,
        )
        if not cfg.PORTABLE_LICENSE_REQUIRED:
            raise RuntimeError("portable license enforcement cannot be disabled")
        portable_license = validate_portable_license(
            required=True,
            license_file=cfg.PORTABLE_LICENSE_FILE,
            public_key=cfg.PORTABLE_LICENSE_PUBLIC_KEY,
            keyring=parse_public_keyring(cfg.PORTABLE_LICENSE_KEYRING),
            tenant_id=cfg.PORTABLE_TENANT_ID)
    await store.init()
    if portable_license is not None:
        from ..portable.license_gate import validate_license_pack_pin
        from ..provisioning.manifest import AutomationPackRegistry
        validate_license_pack_pin(portable_license, AutomationPackRegistry(storage))
    await automation_scheduler.run_forever()


if __name__ == "__main__":
    asyncio.run(main())
