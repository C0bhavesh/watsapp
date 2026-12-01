"""Unauthenticated cold-start primer.

GET /warmup warms the two cold-start costs so the first real request pays neither: it imports
litellm (the heavy LLM lib, lazily loaded on the webhook path) and runs a bare SELECT 1 through
the shared pg pool. It touches no secrets, no config, and no data; each step is independently
guarded so warmup always returns ``{"ok": true}``.
"""

import logging

from fastapi import APIRouter

from app.deps import get_container

logger = logging.getLogger("app.warmup")

router = APIRouter()


@router.get("/warmup")
async def warmup() -> dict[str, bool]:
    try:
        import litellm  # noqa: F401  -- imported to warm the module cache, not to use here
    except Exception:
        logger.warning("warmup: litellm import failed")

    pool = get_container().pool
    if pool is not None:
        try:
            async with pool.acquire() as conn:
                await conn.execute("SELECT 1")
        except Exception:
            logger.warning("warmup: SELECT 1 failed")
    return {"ok": True}
