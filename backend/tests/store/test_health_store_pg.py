"""Gated real-Postgres parity for HealthStore. Skips cleanly without TEST_DATABASE_URL (never point
it at production). Needs health_events + alert_state to exist (schema.sql, owner-run migration)."""

import asyncio
import os
import uuid
from datetime import UTC, datetime, timedelta

import pytest

from app.store.health import PostgresHealthStore
from app.store.pg_factory import LazyPool
from tests.pg_cleanup import cleanup_pg

DSN = os.environ.get("TEST_DATABASE_URL", "")
pytestmark = pytest.mark.skipif(not DSN, reason="TEST_DATABASE_URL not set")

_DDL = """
CREATE TABLE IF NOT EXISTS health_events (
    id         bigserial PRIMARY KEY,
    kind       text NOT NULL,
    severity   text NOT NULL DEFAULT 'error',
    detail     text NOT NULL DEFAULT '',
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS alert_state (
    rule_key        text PRIMARY KEY,
    state           text NOT NULL DEFAULT 'ok',
    last_alerted_at timestamptz,
    last_changed_at timestamptz NOT NULL DEFAULT now(),
    created_at      timestamptz NOT NULL DEFAULT now()
);
"""


@pytest.fixture
async def pool():
    p = LazyPool(DSN)
    async with p.acquire() as conn:
        await conn.execute(_DDL)
    yield p
    await p.close()


def _now() -> datetime:
    return datetime.now(UTC)


async def test_count_events_window(pool: LazyPool) -> None:
    s = PostgresHealthStore(pool)
    kind = f"t_{uuid.uuid4().hex[:8]}"
    now = _now()
    try:
        await s.add_event(kind, "error", "old", created_at=now - timedelta(minutes=20))
        await s.add_event(kind, "error", "new", created_at=now - timedelta(minutes=1))
        assert await s.count_events([kind], now - timedelta(minutes=10)) == 1
    finally:
        await cleanup_pg(pool, health_kinds=[kind])


async def test_purge_events_before(pool: LazyPool) -> None:
    s = PostgresHealthStore(pool)
    kind = f"t_{uuid.uuid4().hex[:8]}"
    now = _now()
    try:
        await s.add_event(kind, "error", "old", created_at=now - timedelta(days=400))
        await s.add_event(kind, "error", "new", created_at=now)
        assert await s.purge_events_before(now - timedelta(days=399)) >= 1
        assert await s.count_events([kind], now - timedelta(days=500)) == 1
    finally:
        await cleanup_pg(pool, health_kinds=[kind])


async def test_ensure_golive_idempotent(pool: LazyPool) -> None:
    s = PostgresHealthStore(pool)
    first = await s.ensure_golive(_now())
    second = await s.ensure_golive(_now() + timedelta(hours=1))
    assert first == second


async def test_set_state_conditional(pool: LazyPool) -> None:
    s = PostgresHealthStore(pool)
    key = f"r_{uuid.uuid4().hex[:8]}"
    try:
        assert (await s.get_alert_state(key)).state == "ok"
        assert await s.set_state(key, "ok", "firing", _now()) is True
        assert await s.set_state(key, "ok", "firing", _now()) is False
        # set_state never clears the alert timestamp (flap damping); only release_alert does.
        now = _now()
        assert await s.claim_alert(key, now, timedelta(hours=1)) is True
        assert (await s.get_alert_state(key)).last_alerted_at is not None
        assert await s.set_state(key, "firing", "ok", now) is True
        assert await s.set_state(key, "ok", "firing", now) is True
        assert (await s.get_alert_state(key)).last_alerted_at is not None
        await s.release_alert(key)
        assert (await s.get_alert_state(key)).last_alerted_at is None
    finally:
        await cleanup_pg(pool, alert_keys=[key])


async def test_claim_alert_cooldown_and_release(pool: LazyPool) -> None:
    s = PostgresHealthStore(pool)
    key = f"r_{uuid.uuid4().hex[:8]}"
    cd = timedelta(hours=1)
    now = _now()
    try:
        await s.get_alert_state(key)
        assert await s.claim_alert(key, now, cd) is False
        await s.set_state(key, "ok", "firing", now)
        assert await s.claim_alert(key, now, cd) is True
        assert await s.claim_alert(key, now + timedelta(minutes=30), cd) is False
        assert await s.claim_alert(key, now + timedelta(minutes=61), cd) is True
        await s.release_alert(key)
        assert await s.claim_alert(key, now + timedelta(minutes=62), cd) is True
    finally:
        await cleanup_pg(pool, alert_keys=[key])


async def test_claim_alert_race_exactly_one_wins(pool: LazyPool) -> None:
    s = PostgresHealthStore(pool)
    key = f"r_{uuid.uuid4().hex[:8]}"
    now = _now()
    try:
        await s.get_alert_state(key)
        await s.set_state(key, "ok", "firing", now)
        results = await asyncio.gather(
            s.claim_alert(key, now, timedelta(hours=1)),
            s.claim_alert(key, now, timedelta(hours=1)),
        )
        assert sorted(results) == [False, True]
    finally:
        await cleanup_pg(pool, alert_keys=[key])
