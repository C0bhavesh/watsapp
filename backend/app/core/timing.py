"""Tiny reusable step-timer for the WhatsApp text-turn path.

``timed(label)`` is an async context manager that logs the wall-clock duration of the wrapped
step at INFO as ``turn_timing step=<label> ms=<int>``. It carries ONLY the caller-supplied
static label and an integer millisecond count -- never message text, phone numbers, or any
other PII -- so the timing logs are safe to emit on every turn.
"""

import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

logger = logging.getLogger("app.core.timing")


@asynccontextmanager
async def timed(label: str) -> AsyncIterator[None]:
    start = time.monotonic()
    try:
        yield
    finally:
        elapsed_ms = int((time.monotonic() - start) * 1000)
        logger.info("turn_timing step=%s ms=%d", label, elapsed_ms)
