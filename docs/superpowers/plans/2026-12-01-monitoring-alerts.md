# Monitoring and Owner Alerts Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** The app records operational problems and a 5-minute checker job WhatsApps the owner (template `ops_alert`) when any of four problem classes fires, with hourly rate limiting and an all-clear.

**Architecture:** A `HealthStore` port (Postgres + in-memory) holds `health_events` and `alert_state`. `core/health.py` records events best-effort; `core/health_rules.py` holds pure rule evaluation; `jobs/health_check.py` orchestrates rules, alert state and the WhatsApp send; one HTTP middleware records webhook failures; `run_turn` records timeouts/fallbacks/slow turns.

**Tech Stack:** Python 3.12+ (dev machine runs 3.14: use `python` on PATH), FastAPI, asyncpg via `LazyPool`, pytest + pytest-asyncio (auto mode), ruff, mypy.

**Spec:** `docs/superpowers/specs/2026-12-01-monitoring-alerts-design.md`

## Global Constraints

- Run from `backend/`: `python -m pytest -q -p no:warnings`, `python -m ruff check .`, `python -m mypy app` must be green before every commit.
- Full type hints; no `print`; no bare `except:`; `logging` only; Pydantic/dataclasses for models; `async def` for I/O.
- Layering: `core/` must not import `asyncpg`; Postgres code lives only in `app/store/`. New store lives in its own file `app/store/health.py` (do not grow `postgres.py`, 2000+ lines).
- No secrets, tokens, phone numbers, message text or order data in `health_events.detail`, logs or alert text.
- Never `git push`. Never change Vercel/env/deploy config. Do NOT apply DB migrations or `pg_cron` schedules (the owner-side controller does that in Task 7).
- Commit trailer on every commit: `Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>`
- Thresholds are named constants in `app/core/health_rules.py`: webhook/db 3 in 10 min; stuck outbound older than 15 min; delivery failures 5 in 30 min; turn degraded 3 in 15 min; slow turn over 20 s; job silence 30 min; alert cooldown 1 hour; event retention 14 days.
- Alert text is a single line (no newlines/tabs, no run of more than 4 spaces), at most 300 chars.
- Out of scope (deferred, do not build): `llm_error` events, health dashboard, email alerts, scheduling `outbox_drain`.

## File Structure

| File | Responsibility |
|---|---|
| `backend/app/store/schema.sql` (modify) | Source-of-truth DDL for the two new tables |
| `backend/app/store/health.py` (create) | `HealthStore` Protocol, `InMemoryHealthStore`, `PostgresHealthStore`, `AlertState`, `HealthSourceUnavailable` |
| `backend/app/deps.py` (modify) | `Container.health` wiring |
| `backend/app/core/health.py` (create) | Event kinds, `safe_detail`, `classify_failure`, `record_event` + bounded buffer |
| `backend/app/core/health_rules.py` (create) | Thresholds, `RuleResult`, `evaluate_rules`, `alert_text`, `clear_text` |
| `backend/app/channels/whatsapp_sender.py` (modify) | `send_ops_alert` |
| `backend/app/jobs/health_check.py` (create) | `run_health_check` |
| `backend/app/jobs/router.py` (modify) | Register job `health_check` |
| `backend/app/health_middleware.py` (create) | `WebhookHealthMiddleware` |
| `backend/app/main.py` (modify) | Add the middleware |
| `backend/app/core/conversation.py` (modify) | Record turn timeout / fallback / slow turn |

Test files: `tests/store/test_health_store.py`, `tests/store/test_health_store_pg.py`, `tests/core/test_health.py`, `tests/core/test_health_rules.py`, `tests/test_whatsapp_sender.py` (append), `tests/test_health_check_job.py`, `tests/test_health_middleware.py`, `tests/core/test_turn_health_events.py`.

---

### Task 1: Schema and HealthStore (in-memory + Postgres)

**Files:**
- Modify: `backend/app/store/schema.sql` (append at end)
- Create: `backend/app/store/health.py`
- Modify: `backend/app/deps.py` (Container field + get_container wiring)
- Test: `backend/tests/store/test_health_store.py`, `backend/tests/store/test_health_store_pg.py`

**Interfaces:**
- Produces (exact):
  - `class HealthSourceUnavailable(Exception)`
  - `@dataclass(frozen=True) class AlertState: rule_key: str; state: str; last_alerted_at: datetime | None; last_changed_at: datetime`
  - `HealthStore` methods (all `async`):
    - `add_event(kind: str, severity: str, detail: str, created_at: datetime | None = None) -> None`
    - `count_events(kinds: Sequence[str], since: datetime) -> int`
    - `purge_events_before(cutoff: datetime) -> int`
    - `count_stuck_outbound(older_than: datetime, created_after: datetime) -> int`
    - `count_outbound_failures(since: datetime) -> int`
    - `last_job_success(jobname: str) -> datetime | None` (raises `HealthSourceUnavailable`)
    - `ensure_golive(now: datetime) -> datetime`
    - `get_alert_state(rule_key: str) -> AlertState` (creates an `ok` row if missing)
    - `set_state(rule_key: str, expected: str, new: str, now: datetime) -> bool` (conditional; entering `firing` clears `last_alerted_at`)
    - `claim_alert(rule_key: str, now: datetime, cooldown: timedelta) -> bool` (atomic: only when state is `firing` and never alerted or last alert older than cooldown; sets `last_alerted_at = now`)
    - `release_alert(rule_key: str) -> None` (sets `last_alerted_at` NULL so the next run retries)
  - `InMemoryHealthStore` extra test knobs: `stuck_outbound: int`, `outbound_failures: int`, `job_last_success: datetime | None`, `job_unavailable: bool`.
  - `Container.health: HealthStore` (default `InMemoryHealthStore()`).

- [ ] **Step 1: Append the DDL to `schema.sql`**

```sql
-- Monitoring (2026-12-01): operational events + per-rule alert state. RLS on, no policies: the
-- server connects with a privileged role. NOTE: an OWNER-RUN migration; nothing in the app runs it.
CREATE TABLE IF NOT EXISTS health_events (
    id         bigserial PRIMARY KEY,
    kind       text NOT NULL,
    severity   text NOT NULL DEFAULT 'error',
    detail     text NOT NULL DEFAULT '',
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_health_events_kind_created ON health_events (kind, created_at);
ALTER TABLE health_events ENABLE ROW LEVEL SECURITY;

CREATE TABLE IF NOT EXISTS alert_state (
    rule_key        text PRIMARY KEY,
    state           text NOT NULL DEFAULT 'ok',
    last_alerted_at timestamptz,
    last_changed_at timestamptz NOT NULL DEFAULT now(),
    created_at      timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE alert_state ENABLE ROW LEVEL SECURITY;
```

- [ ] **Step 2: Write the failing in-memory store tests** (`tests/store/test_health_store.py`)

```python
from datetime import UTC, datetime, timedelta

from app.store.health import InMemoryHealthStore

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


async def test_count_events_filters_kind_and_window() -> None:
    s = InMemoryHealthStore()
    await s.add_event("webhook_5xx", "error", "a", created_at=NOW - timedelta(minutes=5))
    await s.add_event("db_error", "error", "b", created_at=NOW - timedelta(minutes=20))
    await s.add_event("slow_turn", "warning", "c", created_at=NOW - timedelta(minutes=1))
    since = NOW - timedelta(minutes=10)
    assert await s.count_events(["webhook_5xx", "db_error"], since) == 1


async def test_purge_events_before_returns_deleted_count() -> None:
    s = InMemoryHealthStore()
    await s.add_event("db_error", "error", "old", created_at=NOW - timedelta(days=20))
    await s.add_event("db_error", "error", "new", created_at=NOW)
    assert await s.purge_events_before(NOW - timedelta(days=14)) == 1
    assert await s.count_events(["db_error"], NOW - timedelta(days=30)) == 1


async def test_ensure_golive_is_idempotent() -> None:
    s = InMemoryHealthStore()
    first = await s.ensure_golive(NOW)
    second = await s.ensure_golive(NOW + timedelta(hours=1))
    assert first == second == NOW


async def test_get_alert_state_defaults_to_ok() -> None:
    s = InMemoryHealthStore()
    st = await s.get_alert_state("r")
    assert st.state == "ok" and st.last_alerted_at is None


async def test_set_state_is_conditional_and_entering_firing_clears_last_alert() -> None:
    s = InMemoryHealthStore()
    await s.get_alert_state("r")
    assert await s.set_state("r", "ok", "firing", NOW) is True
    assert await s.set_state("r", "ok", "firing", NOW) is False  # already firing


async def test_claim_alert_respects_cooldown_and_release() -> None:
    s = InMemoryHealthStore()
    cooldown = timedelta(hours=1)
    await s.get_alert_state("r")
    assert await s.claim_alert("r", NOW, cooldown) is False  # state ok, not firing
    await s.set_state("r", "ok", "firing", NOW)
    assert await s.claim_alert("r", NOW, cooldown) is True
    assert await s.claim_alert("r", NOW + timedelta(minutes=30), cooldown) is False
    assert await s.claim_alert("r", NOW + timedelta(minutes=61), cooldown) is True
    await s.release_alert("r")
    assert await s.claim_alert("r", NOW + timedelta(minutes=62), cooldown) is True
```

- [ ] **Step 3: Run it, expect failure**

Run: `python -m pytest tests/store/test_health_store.py -q -p no:warnings`
Expected: FAIL (`ModuleNotFoundError: app.store.health`).

- [ ] **Step 4: Create `app/store/health.py`**

```python
"""Health events + per-rule alert state (monitoring). Own file: postgres.py is already huge."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Protocol

import asyncpg

from app.store.pg_factory import LazyPool


class HealthSourceUnavailable(Exception):
    """A health data source (e.g. cron.job_run_details) cannot be read right now."""


@dataclass(frozen=True)
class AlertState:
    rule_key: str
    state: str
    last_alerted_at: datetime | None
    last_changed_at: datetime


class HealthStore(Protocol):
    async def add_event(
        self, kind: str, severity: str, detail: str, created_at: datetime | None = None
    ) -> None: ...
    async def count_events(self, kinds: Sequence[str], since: datetime) -> int: ...
    async def purge_events_before(self, cutoff: datetime) -> int: ...
    async def count_stuck_outbound(self, older_than: datetime, created_after: datetime) -> int: ...
    async def count_outbound_failures(self, since: datetime) -> int: ...
    async def last_job_success(self, jobname: str) -> datetime | None: ...
    async def ensure_golive(self, now: datetime) -> datetime: ...
    async def get_alert_state(self, rule_key: str) -> AlertState: ...
    async def set_state(self, rule_key: str, expected: str, new: str, now: datetime) -> bool: ...
    async def claim_alert(self, rule_key: str, now: datetime, cooldown: timedelta) -> bool: ...
    async def release_alert(self, rule_key: str) -> None: ...


class InMemoryHealthStore:
    def __init__(self) -> None:
        self._events: list[tuple[str, str, str, datetime]] = []
        self._alerts: dict[str, AlertState] = {}
        self._golive: datetime | None = None
        # Test knobs: the Postgres impl reads these from other tables / the cron schema.
        self.stuck_outbound = 0
        self.outbound_failures = 0
        self.job_last_success: datetime | None = None
        self.job_unavailable = False

    async def add_event(
        self, kind: str, severity: str, detail: str, created_at: datetime | None = None
    ) -> None:
        self._events.append((kind, severity, detail, created_at or datetime.now(UTC)))

    async def count_events(self, kinds: Sequence[str], since: datetime) -> int:
        return sum(1 for k, _s, _d, at in self._events if k in kinds and at >= since)

    async def purge_events_before(self, cutoff: datetime) -> int:
        before = len(self._events)
        self._events = [e for e in self._events if e[3] >= cutoff]
        return before - len(self._events)

    async def count_stuck_outbound(self, older_than: datetime, created_after: datetime) -> int:
        return self.stuck_outbound

    async def count_outbound_failures(self, since: datetime) -> int:
        return self.outbound_failures

    async def last_job_success(self, jobname: str) -> datetime | None:
        if self.job_unavailable:
            raise HealthSourceUnavailable(jobname)
        return self.job_last_success

    async def ensure_golive(self, now: datetime) -> datetime:
        if self._golive is None:
            self._golive = now
        return self._golive

    async def get_alert_state(self, rule_key: str) -> AlertState:
        if rule_key not in self._alerts:
            now = datetime.now(UTC)
            self._alerts[rule_key] = AlertState(rule_key, "ok", None, now)
        return self._alerts[rule_key]

    async def set_state(self, rule_key: str, expected: str, new: str, now: datetime) -> bool:
        cur = await self.get_alert_state(rule_key)
        if cur.state != expected:
            return False
        alerted = None if new == "firing" else cur.last_alerted_at
        self._alerts[rule_key] = AlertState(rule_key, new, alerted, now)
        return True

    async def claim_alert(self, rule_key: str, now: datetime, cooldown: timedelta) -> bool:
        cur = await self.get_alert_state(rule_key)
        if cur.state != "firing":
            return False
        if cur.last_alerted_at is not None and cur.last_alerted_at > now - cooldown:
            return False
        self._alerts[rule_key] = AlertState(rule_key, cur.state, now, cur.last_changed_at)
        return True

    async def release_alert(self, rule_key: str) -> None:
        cur = await self.get_alert_state(rule_key)
        self._alerts[rule_key] = AlertState(rule_key, cur.state, None, cur.last_changed_at)


class PostgresHealthStore:
    def __init__(self, pool: LazyPool) -> None:
        self._pool = pool

    async def add_event(
        self, kind: str, severity: str, detail: str, created_at: datetime | None = None
    ) -> None:
        async with self._pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO health_events (kind, severity, detail, created_at) "
                "VALUES ($1, $2, $3, COALESCE($4, now()))",
                kind, severity, detail, created_at,
            )

    async def count_events(self, kinds: Sequence[str], since: datetime) -> int:
        async with self._pool.acquire() as conn:
            value = await conn.fetchval(
                "SELECT count(*) FROM health_events WHERE kind = ANY($1::text[]) "
                "AND created_at >= $2",
                list(kinds), since,
            )
        return int(value or 0)

    async def purge_events_before(self, cutoff: datetime) -> int:
        async with self._pool.acquire() as conn:
            status = await conn.execute("DELETE FROM health_events WHERE created_at < $1", cutoff)
        return int(status.split()[-1])

    async def count_stuck_outbound(self, older_than: datetime, created_after: datetime) -> int:
        async with self._pool.acquire() as conn:
            value = await conn.fetchval(
                "SELECT count(*) FROM outbound_messages "
                "WHERE state IN ('queued', 'processing') AND created_at < $1 AND created_at >= $2",
                older_than, created_after,
            )
        return int(value or 0)

    async def count_outbound_failures(self, since: datetime) -> int:
        async with self._pool.acquire() as conn:
            value = await conn.fetchval(
                "SELECT count(*) FROM outbound_messages WHERE updated_at >= $1 "
                "AND (state IN ('failed', 'undeliverable') OR delivery_status = 'failed') "
                "AND COALESCE(last_error_code, '') <> 'never_sent_expired'",
                since,
            )
        return int(value or 0)

    async def last_job_success(self, jobname: str) -> datetime | None:
        try:
            async with self._pool.acquire() as conn:
                value = await conn.fetchval(
                    "SELECT max(d.end_time) FROM cron.job_run_details d "
                    "JOIN cron.job j ON j.jobid = d.jobid "
                    "WHERE j.jobname = $1 AND d.status = 'succeeded'",
                    jobname,
                )
        except asyncpg.PostgresError as exc:
            raise HealthSourceUnavailable(jobname) from exc
        return value  # type: ignore[no-any-return]

    async def ensure_golive(self, now: datetime) -> datetime:
        async with self._pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO alert_state (rule_key, created_at, last_changed_at) "
                "VALUES ('_golive', $1, $1) ON CONFLICT (rule_key) DO NOTHING",
                now,
            )
            value = await conn.fetchval(
                "SELECT created_at FROM alert_state WHERE rule_key = '_golive'"
            )
        return value  # type: ignore[no-any-return]

    async def get_alert_state(self, rule_key: str) -> AlertState:
        async with self._pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO alert_state (rule_key) VALUES ($1) ON CONFLICT (rule_key) DO NOTHING",
                rule_key,
            )
            row = await conn.fetchrow(
                "SELECT rule_key, state, last_alerted_at, last_changed_at "
                "FROM alert_state WHERE rule_key = $1",
                rule_key,
            )
        return AlertState(
            row["rule_key"], row["state"], row["last_alerted_at"], row["last_changed_at"]
        )

    async def set_state(self, rule_key: str, expected: str, new: str, now: datetime) -> bool:
        async with self._pool.acquire() as conn:
            status = await conn.execute(
                "UPDATE alert_state SET state = $3::text, last_changed_at = $4, "
                "last_alerted_at = CASE WHEN $3::text = 'firing' THEN NULL ELSE last_alerted_at END "
                "WHERE rule_key = $1 AND state = $2",
                rule_key, expected, new, now,
            )
        return status == "UPDATE 1"

    async def claim_alert(self, rule_key: str, now: datetime, cooldown: timedelta) -> bool:
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "UPDATE alert_state SET last_alerted_at = $2 "
                "WHERE rule_key = $1 AND state = 'firing' "
                "AND (last_alerted_at IS NULL OR last_alerted_at <= $2 - $3::interval) "
                "RETURNING rule_key",
                rule_key, now, cooldown,
            )
        return row is not None

    async def release_alert(self, rule_key: str) -> None:
        async with self._pool.acquire() as conn:
            await conn.execute(
                "UPDATE alert_state SET last_alerted_at = NULL WHERE rule_key = $1", rule_key
            )
```

- [ ] **Step 5: Wire into the container** (`app/deps.py`)

Add imports `from dataclasses import dataclass, field` and `from app.store.health import HealthStore, InMemoryHealthStore, PostgresHealthStore`. Add to `Container` after `pool`:

```python
    health: HealthStore = field(default_factory=InMemoryHealthStore)
```

In `get_container`, in the Postgres branch add `health: HealthStore = PostgresHealthStore(pool)`; in the in-memory branch add `health = InMemoryHealthStore()`; pass `health=health` to `Container(...)`.

- [ ] **Step 6: Run store tests, then the full gate**

Run: `python -m pytest tests/store/test_health_store.py -q -p no:warnings` (PASS), then ruff, mypy, full pytest.

- [ ] **Step 7: Postgres parity test (gated)** (`tests/store/test_health_store_pg.py`)

First read `tests/store/test_reminders_pg.py` and copy its `TEST_DATABASE_URL` skip guard, pool fixture and table-setup pattern exactly. Add the two tables' DDL from Step 1 to that setup. Tests (same behaviours as Step 2, against `PostgresHealthStore`): `count_events` window, `purge_events_before`, `ensure_golive` idempotent, `set_state` conditional, `claim_alert` cooldown + release, and `claim_alert` race (two concurrent `asyncio.gather` claims -> exactly one True). They skip without `TEST_DATABASE_URL`.

- [ ] **Step 8: Commit**

```bash
git add backend/app/store/schema.sql backend/app/store/health.py backend/app/deps.py backend/tests/store/test_health_store.py backend/tests/store/test_health_store_pg.py
git commit -m "feat(health): HealthStore with health_events and alert_state"
```

---

### Task 2: Event recording (core/health.py)

**Files:**
- Create: `backend/app/core/health.py`
- Test: `backend/tests/core/test_health.py`

**Interfaces:**
- Consumes: `Container.health` (Task 1).
- Produces (exact): constants `KIND_WEBHOOK_5XX="webhook_5xx"`, `KIND_DB_ERROR="db_error"`, `KIND_TURN_TIMEOUT="turn_timeout"`, `KIND_TURN_FALLBACK="turn_fallback"`, `KIND_SLOW_TURN="slow_turn"`; `safe_detail(text: str) -> str`; `classify_failure(exc: BaseException) -> str`; `async record_event(c: Container, kind: str, detail: str = "", severity: str = "error") -> None` (never raises; buffers when the store fails); module attribute `_pending` (a `deque`, cleared by tests).

- [ ] **Step 1: Write the failing tests** (`tests/core/test_health.py`)

```python
from datetime import UTC, datetime, timedelta

import pytest

from app.core import health
from app.core.health import (
    KIND_DB_ERROR,
    KIND_WEBHOOK_5XX,
    classify_failure,
    record_event,
    safe_detail,
)
from app.deps import get_container, reset_container


@pytest.fixture(autouse=True)
def _fresh(master_key: str, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("APP_MASTER_KEY", master_key)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    reset_container()
    health._pending.clear()
    yield
    health._pending.clear()
    reset_container()


def test_safe_detail_strips_phones_tokens_and_truncates() -> None:
    raw = "call +919925491610 token EAAabc123 shpat_abcdef0123456789 " + "x" * 400
    out = safe_detail(raw)
    assert "9925491610" not in out
    assert "EAAabc123" not in out
    assert "shpat_" not in out
    assert len(out) <= 200


def test_safe_detail_collapses_whitespace() -> None:
    assert safe_detail("a\n\tb   c") == "a b c"


def test_classify_failure_db_vs_other() -> None:
    class FakePgError(Exception):
        pass

    FakePgError.__module__ = "asyncpg.exceptions"
    assert classify_failure(FakePgError()) == KIND_DB_ERROR
    assert classify_failure(OSError("down")) == KIND_DB_ERROR
    assert classify_failure(ValueError("x")) == KIND_WEBHOOK_5XX


async def test_record_event_writes_sanitized_row() -> None:
    c = get_container()
    await record_event(c, KIND_WEBHOOK_5XX, "status=500 phone +919925491610")
    since = datetime.now(UTC) - timedelta(minutes=1)
    assert await c.health.count_events([KIND_WEBHOOK_5XX], since) == 1


async def test_record_event_never_raises_buffers_then_flushes(monkeypatch: pytest.MonkeyPatch) -> None:
    c = get_container()
    real_add = c.health.add_event

    async def boom(*a: object, **k: object) -> None:
        raise RuntimeError("db down")

    monkeypatch.setattr(c.health, "add_event", boom)
    await record_event(c, KIND_DB_ERROR, "first")  # must not raise
    assert len(health._pending) == 1

    monkeypatch.setattr(c.health, "add_event", real_add)
    await record_event(c, KIND_DB_ERROR, "second")  # flushes buffer, then writes
    assert len(health._pending) == 0
    since = datetime.now(UTC) - timedelta(minutes=1)
    assert await c.health.count_events([KIND_DB_ERROR], since) == 2


async def test_buffer_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    c = get_container()

    async def boom(*a: object, **k: object) -> None:
        raise RuntimeError("db down")

    monkeypatch.setattr(c.health, "add_event", boom)
    for i in range(health._BUFFER_MAX + 20):
        await record_event(c, KIND_DB_ERROR, f"e{i}")
    assert len(health._pending) == health._BUFFER_MAX
```

- [ ] **Step 2: Run, expect failure** (`ImportError: app.core.health`).

- [ ] **Step 3: Create `app/core/health.py`**

```python
"""Best-effort operational event recording for the health checker.

record_event NEVER raises: it must be safe to call from webhook failure paths and turn error
handlers. If the store is unavailable (the database may BE the problem) the event is held in a
small per-instance buffer and flushed on the next successful write.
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

_MAX_DETAIL = 200
_RECORD_TIMEOUT_SECONDS = 2.0
_BUFFER_MAX = 50

_TOKEN_RE = re.compile(r"(?:EAA|shpat_|shpss_|sk-|AIza)[A-Za-z0-9_-]*")
_PHONE_RE = re.compile(r"\+?\d{7,}")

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
    while _pending:
        kind, severity, detail, created_at = _pending[0]
        await c.health.add_event(kind, severity, detail, created_at)
        _pending.popleft()


async def record_event(
    c: Container, kind: str, detail: str = "", severity: str = "error"
) -> None:
    event: _Event = (kind, severity, safe_detail(detail), datetime.now(UTC))
    try:
        async with asyncio.timeout(_RECORD_TIMEOUT_SECONDS):
            await _flush(c)
            await c.health.add_event(*event)
    except Exception:  # noqa: BLE001 - recording must never break the caller
        _pending.append(event)
        logger.warning("health event buffered (store unavailable): kind=%s", kind)
```

- [ ] **Step 4: Run tests, ruff, mypy, full pytest** (all green).

- [ ] **Step 5: Commit**

```bash
git add backend/app/core/health.py backend/tests/core/test_health.py
git commit -m "feat(health): best-effort event recording with sanitizer and buffer"
```

---

### Task 3: Rules (core/health_rules.py)

**Files:**
- Create: `backend/app/core/health_rules.py`
- Test: `backend/tests/core/test_health_rules.py`

**Interfaces:**
- Consumes: `HealthStore`, `HealthSourceUnavailable` (Task 1); kind constants (Task 2).
- Produces (exact): constants `RULE_WEBHOOK_DB = "webhook_db_errors"`, `RULE_OUTBOUND = "outbound_stuck"`, `RULE_TURN = "turn_degraded"`, `RULE_JOB = "job_not_running"`; `@dataclass(frozen=True) class RuleResult: key: str; firing: bool; summary: str; unknown: bool = False`; `async evaluate_rules(store: HealthStore, now: datetime, golive: datetime) -> list[RuleResult]`; `alert_text(result: RuleResult) -> str`; `clear_text(key: str) -> str`.

- [ ] **Step 1: Write the failing tests** (`tests/core/test_health_rules.py`)

```python
from datetime import UTC, datetime, timedelta

from app.core.health_rules import (
    RULE_JOB,
    RULE_OUTBOUND,
    RULE_TURN,
    RULE_WEBHOOK_DB,
    alert_text,
    clear_text,
    evaluate_rules,
)
from app.store.health import InMemoryHealthStore

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
GOLIVE = NOW - timedelta(days=1)


async def _events(store: InMemoryHealthStore, kind: str, n: int, minutes_ago: int) -> None:
    for _ in range(n):
        await store.add_event(kind, "error", "x", created_at=NOW - timedelta(minutes=minutes_ago))


def _by_key(results):
    return {r.key: r for r in results}


async def test_webhook_db_fires_at_three_in_ten_minutes() -> None:
    s = InMemoryHealthStore()
    s.job_last_success = NOW
    await _events(s, "webhook_5xx", 2, 5)
    assert _by_key(await evaluate_rules(s, NOW, GOLIVE))[RULE_WEBHOOK_DB].firing is False
    await _events(s, "db_error", 1, 9)
    assert _by_key(await evaluate_rules(s, NOW, GOLIVE))[RULE_WEBHOOK_DB].firing is True


async def test_webhook_db_ignores_events_outside_window() -> None:
    s = InMemoryHealthStore()
    s.job_last_success = NOW
    await _events(s, "webhook_5xx", 5, 11)
    assert _by_key(await evaluate_rules(s, NOW, GOLIVE))[RULE_WEBHOOK_DB].firing is False


async def test_outbound_fires_on_stuck_or_failure_spike() -> None:
    s = InMemoryHealthStore()
    s.job_last_success = NOW
    assert _by_key(await evaluate_rules(s, NOW, GOLIVE))[RULE_OUTBOUND].firing is False
    s.stuck_outbound = 1
    assert _by_key(await evaluate_rules(s, NOW, GOLIVE))[RULE_OUTBOUND].firing is True
    s.stuck_outbound = 0
    s.outbound_failures = 4
    assert _by_key(await evaluate_rules(s, NOW, GOLIVE))[RULE_OUTBOUND].firing is False
    s.outbound_failures = 5
    assert _by_key(await evaluate_rules(s, NOW, GOLIVE))[RULE_OUTBOUND].firing is True


async def test_turn_degraded_counts_three_kinds_in_fifteen_minutes() -> None:
    s = InMemoryHealthStore()
    s.job_last_success = NOW
    await _events(s, "turn_timeout", 1, 3)
    await _events(s, "turn_fallback", 1, 3)
    assert _by_key(await evaluate_rules(s, NOW, GOLIVE))[RULE_TURN].firing is False
    await _events(s, "slow_turn", 1, 14)
    assert _by_key(await evaluate_rules(s, NOW, GOLIVE))[RULE_TURN].firing is True


async def test_job_rule_fires_after_thirty_minutes_silence() -> None:
    s = InMemoryHealthStore()
    s.job_last_success = NOW - timedelta(minutes=29)
    assert _by_key(await evaluate_rules(s, NOW, GOLIVE))[RULE_JOB].firing is False
    s.job_last_success = NOW - timedelta(minutes=31)
    assert _by_key(await evaluate_rules(s, NOW, GOLIVE))[RULE_JOB].firing is True


async def test_job_rule_never_succeeded_only_fires_after_golive_grace() -> None:
    s = InMemoryHealthStore()
    s.job_last_success = None
    assert _by_key(await evaluate_rules(s, NOW, NOW - timedelta(minutes=10)))[RULE_JOB].firing is False
    assert _by_key(await evaluate_rules(s, NOW, NOW - timedelta(minutes=40)))[RULE_JOB].firing is True


async def test_job_rule_unknown_when_source_unavailable_and_does_not_fire() -> None:
    s = InMemoryHealthStore()
    s.job_unavailable = True
    r = _by_key(await evaluate_rules(s, NOW, GOLIVE))[RULE_JOB]
    assert r.unknown is True and r.firing is False


async def test_one_failing_rule_does_not_block_others(monkeypatch) -> None:
    s = InMemoryHealthStore()
    s.job_last_success = NOW

    async def boom(*a, **k):
        raise RuntimeError("x")

    monkeypatch.setattr(s, "count_outbound_failures", boom)
    results = _by_key(await evaluate_rules(s, NOW, GOLIVE))
    assert results[RULE_OUTBOUND].unknown is True
    assert results[RULE_WEBHOOK_DB].unknown is False


def test_alert_text_is_single_line_and_bounded() -> None:
    from app.core.health_rules import RuleResult

    text = alert_text(RuleResult(RULE_WEBHOOK_DB, True, "Webhook or database errors: 5 in the last 10 minutes"))
    assert "\n" not in text and "\t" not in text and len(text) <= 300
    assert "5 in the last 10 minutes" in text


def test_clear_text_names_the_problem() -> None:
    assert "Resolved" in clear_text(RULE_JOB)
```

- [ ] **Step 2: Run, expect failure** (`ImportError`).

- [ ] **Step 3: Create `app/core/health_rules.py`**

```python
"""Pure health-rule evaluation. Reads counts from a HealthStore; decides firing/not."""

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

from app.core.health import (
    KIND_DB_ERROR,
    KIND_SLOW_TURN,
    KIND_TURN_FALLBACK,
    KIND_TURN_TIMEOUT,
    KIND_WEBHOOK_5XX,
)
from app.store.health import HealthSourceUnavailable, HealthStore

logger = logging.getLogger("app.core.health_rules")

RULE_WEBHOOK_DB = "webhook_db_errors"
RULE_OUTBOUND = "outbound_stuck"
RULE_TURN = "turn_degraded"
RULE_JOB = "job_not_running"

WEBHOOK_DB_KINDS = (KIND_WEBHOOK_5XX, KIND_DB_ERROR)
TURN_KINDS = (KIND_TURN_TIMEOUT, KIND_TURN_FALLBACK, KIND_SLOW_TURN)

WEBHOOK_DB_THRESHOLD = 3
WEBHOOK_DB_WINDOW = timedelta(minutes=10)
STUCK_AFTER = timedelta(minutes=15)
DELIVERY_FAIL_THRESHOLD = 5
DELIVERY_FAIL_WINDOW = timedelta(minutes=30)
TURN_THRESHOLD = 3
TURN_WINDOW = timedelta(minutes=15)
JOB_NAME = "delivery-confirm-sweep"
JOB_MAX_SILENCE = timedelta(minutes=30)

_LABELS = {
    RULE_WEBHOOK_DB: "Webhook or database errors",
    RULE_OUTBOUND: "Outbound messages stuck or failing",
    RULE_TURN: "Customer replies slow or failing",
    RULE_JOB: "Scheduled delivery job not running",
}


@dataclass(frozen=True)
class RuleResult:
    key: str
    firing: bool
    summary: str
    unknown: bool = False


async def _webhook_db(store: HealthStore, now: datetime, golive: datetime) -> RuleResult:
    n = await store.count_events(WEBHOOK_DB_KINDS, now - WEBHOOK_DB_WINDOW)
    return RuleResult(
        RULE_WEBHOOK_DB,
        n >= WEBHOOK_DB_THRESHOLD,
        f"{_LABELS[RULE_WEBHOOK_DB]}: {n} in the last 10 minutes",
    )


async def _outbound(store: HealthStore, now: datetime, golive: datetime) -> RuleResult:
    stuck = await store.count_stuck_outbound(now - STUCK_AFTER, golive)
    failures = await store.count_outbound_failures(now - DELIVERY_FAIL_WINDOW)
    firing = stuck > 0 or failures >= DELIVERY_FAIL_THRESHOLD
    return RuleResult(
        RULE_OUTBOUND,
        firing,
        f"{_LABELS[RULE_OUTBOUND]}: {stuck} stuck over 15 minutes, {failures} failed in 30 minutes",
    )


async def _turn(store: HealthStore, now: datetime, golive: datetime) -> RuleResult:
    n = await store.count_events(TURN_KINDS, now - TURN_WINDOW)
    return RuleResult(
        RULE_TURN,
        n >= TURN_THRESHOLD,
        f"{_LABELS[RULE_TURN]}: {n} in the last 15 minutes",
    )


async def _job(store: HealthStore, now: datetime, golive: datetime) -> RuleResult:
    try:
        last = await store.last_job_success(JOB_NAME)
    except HealthSourceUnavailable:
        logger.warning("health rule %s: cron history unavailable", RULE_JOB)
        return RuleResult(RULE_JOB, False, "", unknown=True)
    if last is None:
        firing = now - golive > JOB_MAX_SILENCE
    else:
        firing = now - last > JOB_MAX_SILENCE
    return RuleResult(RULE_JOB, firing, f"{_LABELS[RULE_JOB]}: no success in 30 minutes")


_RuleFn = Callable[[HealthStore, datetime, datetime], Awaitable[RuleResult]]
_RULES: tuple[tuple[str, _RuleFn], ...] = (
    (RULE_WEBHOOK_DB, _webhook_db),
    (RULE_OUTBOUND, _outbound),
    (RULE_TURN, _turn),
    (RULE_JOB, _job),
)


async def evaluate_rules(store: HealthStore, now: datetime, golive: datetime) -> list[RuleResult]:
    """Evaluate every rule independently: one failing rule never blocks the others."""
    results: list[RuleResult] = []
    for key, fn in _RULES:
        try:
            results.append(await fn(store, now, golive))
        except Exception:  # noqa: BLE001 - isolate rule failures
            logger.exception("health rule %s failed", key)
            results.append(RuleResult(key, False, "", unknown=True))
    return results


def _one_line(text: str) -> str:
    return " ".join(text.split())[:300]


def alert_text(result: RuleResult) -> str:
    return _one_line(result.summary)


def clear_text(key: str) -> str:
    return _one_line(f"Resolved: {_LABELS.get(key, key)}")
```

- [ ] **Step 4: Run tests, ruff, mypy, full pytest** (green).

- [ ] **Step 5: Commit**

```bash
git add backend/app/core/health_rules.py backend/tests/core/test_health_rules.py
git commit -m "feat(health): pure rule evaluation with named thresholds"
```

---

### Task 4: WhatsApp ops-alert sender

**Files:**
- Modify: `backend/app/channels/whatsapp_sender.py` (append after `send_template`)
- Test: `backend/tests/test_whatsapp_sender.py` (append; reuse its `CFG` and `client_with`)

**Interfaces:**
- Consumes: `send_template` (existing).
- Produces (exact): `OPS_ALERT_TEMPLATE = "ops_alert"`, `OPS_ALERT_LANGUAGE = "en"`, `async def send_ops_alert(http: httpx.AsyncClient, cfg: WhatsAppConfig, to: str, text: str, timeout: float = 10.0) -> SendResult`.

- [ ] **Step 1: Write the failing test** (append to `tests/test_whatsapp_sender.py`)

```python
import json as _json

from app.channels.whatsapp_sender import OPS_ALERT_TEMPLATE, send_ops_alert


async def test_send_ops_alert_sends_one_positional_param_as_template() -> None:
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = _json.loads(request.content)
        return httpx.Response(200, json={"messages": [{"id": "wamid.OPS"}]})

    async with client_with(handler) as http:
        result = await send_ops_alert(http, CFG, "+919925491610", "Webhook errors:\n 5 in\t10 min")

    assert result.ok and result.wamid == "wamid.OPS"
    body = seen["body"]
    assert body["type"] == "template"
    assert body["template"]["name"] == OPS_ALERT_TEMPLATE == "ops_alert"
    assert body["template"]["language"] == {"code": "en"}
    params = body["template"]["components"][0]["parameters"]
    assert params == [{"type": "text", "text": "Webhook errors: 5 in 10 min"}]
```

- [ ] **Step 2: Run, expect failure** (`ImportError: send_ops_alert`).

- [ ] **Step 3: Add to `whatsapp_sender.py`**

```python
OPS_ALERT_TEMPLATE = "ops_alert"
OPS_ALERT_LANGUAGE = "en"


async def send_ops_alert(
    http: httpx.AsyncClient, cfg: WhatsAppConfig, to: str, text: str, timeout: float = 10.0
) -> SendResult:
    """Owner-facing ops alert via the approved ``ops_alert`` utility template (body has ONE
    positional variable). Meta rejects newlines/tabs/long space runs in a variable, so the text is
    collapsed to a single line. Callable outside the 24h customer-service window by design."""
    single_line = " ".join(text.split())[:300]
    return await send_template(
        http, cfg, to, OPS_ALERT_TEMPLATE, OPS_ALERT_LANGUAGE, [single_line], timeout=timeout
    )
```

- [ ] **Step 4: Run test, ruff, mypy, full pytest** (green).

- [ ] **Step 5: Commit**

```bash
git add backend/app/channels/whatsapp_sender.py backend/tests/test_whatsapp_sender.py
git commit -m "feat(health): send_ops_alert via the ops_alert template"
```

---

### Task 5: Health-check job and registration

**Files:**
- Create: `backend/app/jobs/health_check.py`
- Modify: `backend/app/jobs/router.py` (import + `JOBS["health_check"]`)
- Test: `backend/tests/test_health_check_job.py`

**Interfaces:**
- Consumes: `evaluate_rules`, `alert_text`, `clear_text`, `RuleResult` (Task 3); `send_ops_alert`, `WhatsAppSendError`, `SendResult` (Task 4); `HealthStore` methods (Task 1); `load_controls`, `load_whatsapp_config`.
- Produces: `async def run_health_check(c: Container) -> dict[str, Any]`; module constants `ALERT_COOLDOWN = timedelta(hours=1)`, `EVENT_RETENTION = timedelta(days=14)`. Return keys: `firing: list[str]`, `unknown: list[str]`, `purged: int`, `alerting: "enabled"|"disabled"`, `messages_sent: int` (only when enabled).

- [ ] **Step 1: Write the failing tests** (`tests/test_health_check_job.py`)

```python
from datetime import UTC, datetime, timedelta

import pytest

from app.admin.controls import AdminControls, save_controls
from app.channels.whatsapp_sender import SendResult, WhatsAppSendError
from app.core.health_rules import RULE_OUTBOUND
from app.deps import get_container, reset_container
from app.jobs import health_check
from app.jobs.health_check import run_health_check

OWNER = "+919925491610"


class FakeOps:
    def __init__(self, ok: bool = True, raises: bool = False) -> None:
        self.calls: list[tuple[str, str]] = []
        self.ok = ok
        self.raises = raises

    async def __call__(self, http, cfg, to, text, timeout=10.0) -> SendResult:
        self.calls.append((to, text))
        if self.raises:
            raise WhatsAppSendError("down")
        return SendResult(ok=self.ok, status_code=200 if self.ok else 400, wamid="w", error=None)


@pytest.fixture(autouse=True)
async def _fresh(master_key: str, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("APP_MASTER_KEY", master_key)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    reset_container()
    c = get_container()
    await c.config.set_secret("whatsapp:access_token", "tok")
    await c.config.set_secret("whatsapp:app_secret", "sec")
    await c.config.set_secret("whatsapp:verify_token", "ver")
    await c.config.set_plain("whatsapp:phone_number_id", "1")
    await c.config.set_plain("whatsapp:waba_id", "2")
    await c.config.set_plain("whatsapp:api_version", "v23.0")
    await save_controls(c.config, AdminControls(send_mode="off", owner_alert_number=OWNER))
    c.health.job_last_success = datetime.now(UTC)  # type: ignore[attr-defined]
    yield
    reset_container()


def _install(monkeypatch: pytest.MonkeyPatch, ops: FakeOps) -> None:
    monkeypatch.setattr(health_check, "send_ops_alert", ops)


async def test_healthy_system_sends_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    ops = FakeOps()
    _install(monkeypatch, ops)
    out = await run_health_check(get_container())
    assert out["firing"] == [] and out["messages_sent"] == 0 and ops.calls == []


async def test_firing_rule_alerts_once_and_is_sent_even_when_send_mode_off(monkeypatch) -> None:
    ops = FakeOps()
    _install(monkeypatch, ops)
    c = get_container()
    c.health.stuck_outbound = 2  # type: ignore[attr-defined]
    c.health.job_last_success = datetime.now(UTC)  # type: ignore[attr-defined]
    first = await run_health_check(c)
    second = await run_health_check(c)
    assert RULE_OUTBOUND in first["firing"] and first["messages_sent"] == 1
    assert second["messages_sent"] == 0  # cooldown
    assert ops.calls[0][0] == OWNER


async def test_failed_send_is_retried_next_run(monkeypatch) -> None:
    c = get_container()
    c.health.stuck_outbound = 1  # type: ignore[attr-defined]
    bad = FakeOps(raises=True)
    _install(monkeypatch, bad)
    r1 = await run_health_check(c)
    assert r1["messages_sent"] == 0
    good = FakeOps()
    _install(monkeypatch, good)
    r2 = await run_health_check(c)
    assert r2["messages_sent"] == 1


async def test_all_clear_sent_once_when_rule_resolves(monkeypatch) -> None:
    ops = FakeOps()
    _install(monkeypatch, ops)
    c = get_container()
    c.health.stuck_outbound = 1  # type: ignore[attr-defined]
    await run_health_check(c)
    c.health.stuck_outbound = 0  # type: ignore[attr-defined]
    r = await run_health_check(c)
    again = await run_health_check(c)
    assert r["messages_sent"] == 1 and "Resolved" in ops.calls[-1][1]
    assert again["messages_sent"] == 0


async def test_alerting_disabled_without_owner_number(monkeypatch) -> None:
    ops = FakeOps()
    _install(monkeypatch, ops)
    c = get_container()
    await save_controls(c.config, AdminControls(send_mode="live", owner_alert_number=""))
    c.health.stuck_outbound = 3  # type: ignore[attr-defined]
    out = await run_health_check(c)
    assert out["alerting"] == "disabled" and ops.calls == []


async def test_old_events_are_purged(monkeypatch) -> None:
    _install(monkeypatch, FakeOps())
    c = get_container()
    await c.health.add_event("db_error", "error", "old", created_at=datetime.now(UTC) - timedelta(days=20))
    out = await run_health_check(c)
    assert out["purged"] == 1


async def test_registered_in_jobs_router() -> None:
    from app.jobs.router import JOBS

    assert JOBS["health_check"] is run_health_check
```

- [ ] **Step 2: Run, expect failure** (`ImportError: app.jobs.health_check`).

- [ ] **Step 3: Create `app/jobs/health_check.py`**

```python
"""Health-check job: evaluate rules, update alert state, WhatsApp the owner.

Scheduled every 5 minutes by Supabase pg_cron (see plan Task 7). Ops alerts are owner-only, so they
are sent regardless of send_mode. A failed send releases the claim so the next run retries.
"""

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from app.admin.controls import load_controls
from app.channels.whatsapp_config import WhatsAppConfig, load_whatsapp_config
from app.channels.whatsapp_sender import WhatsAppSendError, send_ops_alert
from app.config.crypto import VaultError
from app.core.health_rules import RuleResult, alert_text, clear_text, evaluate_rules
from app.deps import Container

logger = logging.getLogger("app.jobs.health_check")

ALERT_COOLDOWN = timedelta(hours=1)
EVENT_RETENTION = timedelta(days=14)


async def _deliver(
    http: httpx.AsyncClient, cfg: WhatsAppConfig, owner: str, text: str
) -> bool:
    try:
        result = await send_ops_alert(http, cfg, owner, text)
    except WhatsAppSendError:
        logger.warning("ops alert send failed (transport error)")
        return False
    if not result.ok:
        logger.warning("ops alert send failed: status=%s", result.status_code)
    return result.ok


async def _process_rule(
    c: Container, cfg: WhatsAppConfig, owner: str, result: RuleResult, now: datetime
) -> int:
    store = c.health
    state = await store.get_alert_state(result.key)
    if result.firing:
        if state.state == "ok":
            await store.set_state(result.key, "ok", "firing", now)
        if not await store.claim_alert(result.key, now, ALERT_COOLDOWN):
            return 0
        if await _deliver(c.http, cfg, owner, alert_text(result)):
            return 1
        await store.release_alert(result.key)
        return 0
    if state.state == "firing" and await store.set_state(result.key, "firing", "ok", now):
        return 1 if await _deliver(c.http, cfg, owner, clear_text(result.key)) else 0
    return 0


async def run_health_check(c: Container) -> dict[str, Any]:
    now = datetime.now(UTC)
    golive = await c.health.ensure_golive(now)
    results = await evaluate_rules(c.health, now, golive)
    purged = await c.health.purge_events_before(now - EVENT_RETENTION)
    summary: dict[str, Any] = {
        "firing": [r.key for r in results if r.firing],
        "unknown": [r.key for r in results if r.unknown],
        "purged": purged,
    }
    controls = await load_controls(c.config)
    try:
        cfg = await load_whatsapp_config(c.config)
    except VaultError:
        cfg = None
    if not controls.owner_alert_number or cfg is None:
        logger.warning("health check: alerting disabled (no owner number or WhatsApp config)")
        return {**summary, "alerting": "disabled"}
    sent = 0
    for result in results:
        if result.unknown:
            continue
        sent += await _process_rule(c, cfg, controls.owner_alert_number, result, now)
    return {**summary, "alerting": "enabled", "messages_sent": sent}
```

- [ ] **Step 4: Register in `app/jobs/router.py`**

Add `from app.jobs.health_check import run_health_check` (keep imports sorted) and `"health_check": run_health_check,` in `JOBS`.

- [ ] **Step 5: Run job tests, ruff, mypy, full pytest** (green).

- [ ] **Step 6: Commit**

```bash
git add backend/app/jobs/health_check.py backend/app/jobs/router.py backend/tests/test_health_check_job.py
git commit -m "feat(health): health_check job with alert state, cooldown and all-clear"
```

---

### Task 6: Instrumentation (webhook middleware + turn events)

**Files:**
- Create: `backend/app/health_middleware.py`
- Modify: `backend/app/main.py` (add middleware), `backend/app/core/conversation.py` (`run_turn`, `_run_turn`)
- Test: `backend/tests/test_health_middleware.py`, `backend/tests/core/test_turn_health_events.py`

**Interfaces:**
- Consumes: `record_event`, `classify_failure`, `KIND_*` (Task 2); `get_container`.
- Produces: `class WebhookHealthMiddleware(BaseHTTPMiddleware)`; `SLOW_TURN_SECONDS = 20.0` in `conversation.py`.

- [ ] **Step 1: Write the failing middleware tests** (`tests/test_health_middleware.py`)

```python
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.deps import get_container, reset_container
from app.health_middleware import WebhookHealthMiddleware


@pytest.fixture(autouse=True)
def _fresh(master_key: str, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("APP_MASTER_KEY", master_key)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    reset_container()
    yield
    reset_container()


def _app() -> FastAPI:
    app = FastAPI()
    app.add_middleware(WebhookHealthMiddleware)

    @app.post("/webhook/whatsapp")
    async def boom() -> None:
        raise RuntimeError("kaboom")

    @app.post("/webhooks/shopify")
    async def five_hundred():  # type: ignore[no-untyped-def]
        from fastapi.responses import JSONResponse

        return JSONResponse({"x": 1}, status_code=503)

    @app.get("/admin/thing")
    async def other() -> None:
        raise RuntimeError("not watched")

    return app


async def _count(kinds: list[str]) -> int:
    c = get_container()
    return await c.health.count_events(kinds, datetime.now(UTC) - timedelta(minutes=1))


async def test_unhandled_exception_on_webhook_is_recorded_and_reraised() -> None:
    client = TestClient(_app(), raise_server_exceptions=False)
    assert client.post("/webhook/whatsapp").status_code == 500
    assert await _count(["webhook_5xx"]) == 1


async def test_5xx_response_on_webhook_is_recorded() -> None:
    client = TestClient(_app(), raise_server_exceptions=False)
    assert client.post("/webhooks/shopify").status_code == 503
    assert await _count(["webhook_5xx"]) == 1


async def test_non_webhook_paths_are_not_recorded() -> None:
    client = TestClient(_app(), raise_server_exceptions=False)
    client.get("/admin/thing")
    assert await _count(["webhook_5xx", "db_error"]) == 0
```

- [ ] **Step 2: Run, expect failure** (`ImportError`).

- [ ] **Step 3: Create `app/health_middleware.py`**

```python
"""Records webhook failures (unhandled exception or 5xx) as health events. Only /webhook* paths
are watched, so admin/jobs/health traffic never pollutes the signal."""

from collections.abc import Awaitable, Callable

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

from app.core.health import KIND_WEBHOOK_5XX, classify_failure, record_event
from app.deps import get_container


class WebhookHealthMiddleware(BaseHTTPMiddleware):
    async def dispatch(
        self, request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        watched = request.url.path.startswith("/webhook")
        try:
            response = await call_next(request)
        except Exception as exc:
            if watched:
                await record_event(get_container(), classify_failure(exc), type(exc).__name__)
            raise
        if watched and response.status_code >= 500:
            await record_event(get_container(), KIND_WEBHOOK_5XX, f"status={response.status_code}")
        return response
```

In `app/main.py` add `from app.health_middleware import WebhookHealthMiddleware` and, next to the other `add_middleware` calls: `app.add_middleware(WebhookHealthMiddleware)`.

- [ ] **Step 4: Run middleware tests** (PASS), then write the failing turn tests (`tests/core/test_turn_health_events.py`):

```python
import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from app.admin.controls import AdminControls, save_controls
from app.channels.whatsapp_inbound import InboundText
from app.core import conversation as conv
from app.deps import get_container, reset_container

EVENT = InboundText(message_id="m1", wa_id="919000000000", text="hi", timestamp="1")


@pytest.fixture(autouse=True)
async def _fresh(master_key: str, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("APP_MASTER_KEY", master_key)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    reset_container()
    c = get_container()
    await c.config.set_secret("whatsapp:access_token", "tok")
    await c.config.set_secret("whatsapp:app_secret", "sec")
    await c.config.set_secret("whatsapp:verify_token", "ver")
    await c.config.set_plain("whatsapp:phone_number_id", "1")
    await c.config.set_plain("whatsapp:waba_id", "2")
    await c.config.set_plain("whatsapp:api_version", "v23.0")
    await save_controls(c.config, AdminControls(send_mode="live"))
    yield
    reset_container()


async def _count(kind: str) -> int:
    return await get_container().health.count_events(
        [kind], datetime.now(UTC) - timedelta(minutes=1)
    )


async def test_timeout_records_turn_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    async def slow(c, event):  # type: ignore[no-untyped-def]
        await asyncio.sleep(5)

    monkeypatch.setattr(conv, "_run_turn", slow)
    await conv.run_turn(get_container(), EVENT, budget_seconds=0.05)
    assert await _count("turn_timeout") == 1


async def test_exception_records_turn_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    async def boom(c, event):  # type: ignore[no-untyped-def]
        raise RuntimeError("x")

    monkeypatch.setattr(conv, "_run_turn", boom)
    await conv.run_turn(get_container(), EVENT)
    assert await _count("turn_fallback") == 1


async def test_slow_completed_turn_records_slow_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fine(c, event):  # type: ignore[no-untyped-def]
        return None

    monkeypatch.setattr(conv, "_run_turn", fine)
    monkeypatch.setattr(conv, "SLOW_TURN_SECONDS", -1.0)
    await conv.run_turn(get_container(), EVENT)
    assert await _count("slow_turn") == 1


async def test_fast_turn_records_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fine(c, event):  # type: ignore[no-untyped-def]
        return None

    monkeypatch.setattr(conv, "_run_turn", fine)
    await conv.run_turn(get_container(), EVENT)
    assert await _count("slow_turn") == 0 and await _count("turn_timeout") == 0


async def test_llm_not_configured_fallback_is_recorded(monkeypatch: pytest.MonkeyPatch) -> None:
    async def no_llm(settings, config):  # type: ignore[no-untyped-def]
        return None

    async def fake_send(*a, **k):  # type: ignore[no-untyped-def]
        from app.channels.whatsapp_sender import SendResult

        return SendResult(ok=True, status_code=200, wamid="w", error=None)

    monkeypatch.setattr(conv, "active_llm", no_llm)
    monkeypatch.setattr(conv, "send_text", fake_send)
    monkeypatch.setattr(conv, "send_typing_indicator", fake_send)
    await conv.run_turn(get_container(), EVENT)
    assert await _count("turn_fallback") == 1
```

- [ ] **Step 5: Run turn tests, expect failure** (no `SLOW_TURN_SECONDS`, no events).

- [ ] **Step 6: Edit `conversation.py`**

Read the current `run_turn` and `_run_turn` first (they were reshaped by the latency work). Then:

1. Imports: `import time`; `from app.core.health import KIND_SLOW_TURN, KIND_TURN_FALLBACK, KIND_TURN_TIMEOUT, record_event`. Add constant next to `TURN_TIMEOUT_SECONDS`: `SLOW_TURN_SECONDS = 20.0`.
2. `run_turn` body becomes (keep the existing `timeout` computation and `timed("run_turn")` wrapper exactly as they are; only the try/except changes):

```python
    started = time.monotonic()
    try:
        async with asyncio.timeout(timeout):
            await _run_turn(c, event)
    except TimeoutError:
        logger.warning("conversation turn timed out after %.2fs", timeout)
        await record_event(c, KIND_TURN_TIMEOUT, f"budget={timeout:.0f}s")
    except Exception:
        logger.exception("conversation turn failed for a fresh inbound text message")
        await record_event(c, KIND_TURN_FALLBACK, "turn_exception")
    else:
        elapsed = time.monotonic() - started
        if elapsed > SLOW_TURN_SECONDS:
            await record_event(c, KIND_SLOW_TURN, f"elapsed={elapsed:.0f}s", severity="warning")
```

3. In `_run_turn`, where `reply_text = copy_for("error_fallback", ...)` is assigned in the `llm is None` branch, add `await record_event(c, KIND_TURN_FALLBACK, "llm_not_configured")` immediately before it; in the `except Exception:` of the agent dispatch (`"agent dispatch failed; degrading to the fixed fallback reply"`), add `await record_event(c, KIND_TURN_FALLBACK, "agent_exception")` immediately after the `logger.exception(...)` line. Do not touch the empty-reply fallback.

- [ ] **Step 7: Run all new tests, then ruff, mypy, full pytest** (green). Confirm the kill-switch tests still pass (`tests/core/test_typing_indicator_wiring.py`).

- [ ] **Step 8: Commit**

```bash
git add backend/app/health_middleware.py backend/app/main.py backend/app/core/conversation.py backend/tests/test_health_middleware.py backend/tests/core/test_turn_health_events.py
git commit -m "feat(health): record webhook failures and degraded turns as health events"
```

---

### Task 7: Rollout (controller + owner; NOT delegated to the developer agent)

These steps change production DB/schedules. The main session performs them only after the code is merged and **only after the owner pushes**. Each step needs the owner's go-ahead at that moment.

- [ ] **Step 1: Apply the schema migration** via Supabase `apply_migration` named `health_events_alert_state` with exactly the DDL from Task 1 Step 1. Verify with `list_tables` that both tables exist with RLS on.
- [ ] **Step 2: Verify cron history is readable by the app role.** Run through the app's role (a temporary read-only check from the job response): call `GET /internal/jobs/health_check` once with the CRON secret and confirm `unknown` does not contain `job_not_running`. If it does, create a `SECURITY DEFINER` function `public.health_last_job_success(text)` (owner approves the SQL) and point `last_job_success` at it.
- [ ] **Step 3: Confirm the template is approved.** WhatsApp Manager shows `ops_alert` (id 2769355513502501) as APPROVED. If rejected, edit wording per Meta's reason and resubmit before Step 4.
- [ ] **Step 4: Schedule the checker** (after the code is deployed):

```sql
select cron.schedule('health-check', '*/5 * * * *', $$select net.http_post(url := 'https://thetavas-bot.vercel.app/internal/jobs/health_check', headers := jsonb_build_object('X-Cron-Secret', '<CRON_SECRET from the existing delivery-confirm-sweep job command>'), timeout_milliseconds := 20000)$$);
```

Copy the exact header/secret pattern from `select command from cron.job where jobname = 'delivery-confirm-sweep'` (do not print the secret into chat or logs).
- [ ] **Step 5: Live drill.** Insert 3 synthetic `webhook_5xx` rows into `health_events`, wait for one cron tick, confirm the owner receives the alert; delete the rows, confirm the all-clear arrives on the next tick.
- [ ] **Step 6: Owner creates the UptimeRobot monitor** on `https://thetavas-bot.vercel.app/warmup` (5 min).
- [ ] **Step 7: Update docs** (api_registry: `GET|POST /internal/jobs/health_check`; component_registry: `HealthStore`, `record_event`, `evaluate_rules`, `send_ops_alert`, `WebhookHealthMiddleware`; `_pipeline_status.md`: monitoring DONE).

---

## Self-Review (spec coverage)

| Spec requirement | Task |
|---|---|
| `health_events` and `alert_state` tables with RLS | 1 |
| `HealthStore` port, Postgres + in-memory | 1 |
| `record_event` best-effort, buffered, sanitized | 2 |
| Four rules with thresholds; go-live cutoff; unknown cron source | 3 |
| Template alert sender, single-line text | 4 |
| Checker job, `CRON_SECRET` route, alert state, cooldown, all-clear, retry on failed send, per-rule isolation, retention purge, alert regardless of `send_mode` | 5 |
| Webhook 5xx / DB error recording, turn timeout / fallback / slow recording | 6 |
| pg_cron schedule, migration approval, template check, uptime monitor, docs | 7 |
| `llm_error` | Deliberately dropped (see spec deviation note) |
| Concurrency (two overlapping runs cannot double-alert) | `claim_alert` atomic UPDATE (Task 1) + race test (Task 1 Step 7) |

Type consistency: `HealthStore` method names/signatures in Task 1 match every later use (`count_events`, `count_stuck_outbound`, `count_outbound_failures`, `last_job_success`, `ensure_golive`, `get_alert_state`, `set_state`, `claim_alert`, `release_alert`, `purge_events_before`, `add_event`). Rule keys and `RuleResult` fields are used identically in Tasks 3 and 5. Kind constants defined in Task 2 are the only ones used in Tasks 3 and 6.
