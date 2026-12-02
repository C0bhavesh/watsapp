"""Unauthenticated cold-start primer.

GET/HEAD /warmup warms the two cold-start costs so the first real request pays neither: it imports
litellm (the heavy LLM lib, lazily loaded on the webhook path) and runs a bare SELECT 1 through
the shared pg pool. It touches no secrets, no config, and no data; the litellm import is
guarded; a failing/slow SELECT 1 (3s cap) returns 503 ``{"ok": false, "db": "down"}``.
"""

import asyncio
import logging

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from app.deps import get_container

logger = logging.getLogger("app.warmup")

_DB_TIMEOUT_SECONDS = 3.0

router = APIRouter()


@router.api_route("/warmup", methods=["GET", "HEAD"])
async def warmup() -> JSONResponse:
    try:
        import litellm  # noqa: F401  -- imported to warm the module cache, not to use here
    except Exception:
        logger.warning("warmup: litellm import failed")

    pool = get_container().pool
    if pool is not None:
        try:
            async with asyncio.timeout(_DB_TIMEOUT_SECONDS), pool.acquire() as conn:
                await conn.execute("SELECT 1")
        except Exception as exc:  # noqa: BLE001 - includes TimeoutError; report db down, type only
            logger.warning("warmup: SELECT 1 failed: type=%s", type(exc).__name__)
            return JSONResponse({"ok": False, "db": "down"}, status_code=503)
    return JSONResponse({"ok": True})
