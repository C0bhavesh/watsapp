"""Best-effort operational event recording for the health checker.

record_event NEVER raises: it must be safe to call from webhook failure paths and turn error
handlers. If the store is unavailable (the database may BE the problem) the event is held in a
small per-instance buffer and flushed on the next successful write. Task cancellation
(asyncio.CancelledError) is not swallowed: it still propagates.
"""

import asyncio
import logging
import re
from collections import deque
from datetime import UTC, datetime

from app.deps import Container

logger = logging.getLogger("app.core.health")

KIND_WEBHOOK_5XX = "webhook_5xx"
KIND_DB_ERROR = "db_error"
KIND_TURN_TIMEOUT = "turn_timeout"
KIND_TURN_FALLBACK = "turn_fallback"
KIND_SLOW_TURN = "slow_turn"
# The open-return reverse-rule read was denied for a MISSING read_returns scope, so the surface
# FAILED CLOSED (refused the exchange / size change). Deliberately NOT one of
# health_rules.TURN_KINDS: it is an owner-visible/traceable scope-loss signal, not a turn failure,
# so it must never count toward the turn_degraded alert (security M1/M5). Recorded by all three
# reverse-rule surfaces (admin exchange, customer exchange, size-change tap) when scope is denied.
KIND_RETURN_SCOPE_DENIED = "return_scope_denied"

_MAX_DETAIL = 200
_RECORD_TIMEOUT_SECONDS = 1.0
_BUFFER_MAX = 50

_TOKEN_RE = re.compile(r"(?:EAA|shpat_|shpss_|sk-|AIza)[A-Za-z0-9_-]*")
# 7+ digits, optionally split by single spaces/hyphens (+91 99254 91610, 99254-91610).
_PHONE_RE = re.compile(r"\+?\d(?:[ -]?\d){6,}")

_Event = tuple[str, str, str, datetime]
# Per-instance operational buffer (not per-request data): lost if the instance is recycled.
_pending: deque[_Event] = deque(maxlen=_BUFFER_MAX)


def safe_detail(text: str) -> str:
    """Strip token- and phone-shaped substrings, collapse whitespace, cap length."""
    cleaned = _TOKEN_RE.sub("[redacted]", text)
    cleaned = _PHONE_RE.sub("[redacted]", cleaned)
    return " ".join(cleaned.split())[:_MAX_DETAIL]


def classify_failure(exc: BaseException) -> str:
    """db_error for database/connection failures, else webhook_5xx. Name-based so core/ never
    imports asyncpg."""
    if isinstance(exc, OSError) or type(exc).__module__.startswith("asyncpg"):
        return KIND_DB_ERROR
    return KIND_WEBHOOK_5XX


async def _flush(c: Container) -> None:
    # Pop BEFORE writing so two concurrent flushes can never write the same event or hit an
    # empty deque; on any failure (incl. timeout cancellation) put it back at the head.
    while _pending:
        event = _pending.popleft()
        try:
            await c.health.add_event(*event)
        except BaseException:
            _pending.appendleft(event)
            raise


async def record_event(c: Container, kind: str, detail: str = "", severity: str = "error") -> None:
    event: _Event = (kind, severity, safe_detail(detail), datetime.now(UTC))
    try:
        async with asyncio.timeout(_RECORD_TIMEOUT_SECONDS):
            await _flush(c)
            await c.health.add_event(*event)
    except Exception:  # noqa: BLE001 - recording must never break the caller
        _pending.append(event)
        logger.warning("health event buffered (store unavailable): kind=%s", kind)
