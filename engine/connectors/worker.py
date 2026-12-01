"""Run the durable connector scheduler as a dedicated worker process."""
from __future__ import annotations

import asyncio


async def main() -> None:
    from ..config import cfg, validate_runtime_security
    from ..rag.store import store
    from .sync_worker import connector_sync_scheduler

    if cfg.DEPLOYMENT_MODE == "portable_ssd":
        raise RuntimeError("cloud connector sync is disabled in portable SSD mode")
    validate_runtime_security()
    await store.init()
    await connector_sync_scheduler.run_forever()


if __name__ == "__main__":
    asyncio.run(main())
