"""Gated real-Postgres proof of the address-confirmation store primitives (due time, terminal
finish, exactly-once consume). Skips cleanly without TEST_DATABASE_URL (never point it at
production). Needs the add_address_prompts migration (schema.sql) applied to the test database."""

import asyncio
import os
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import pytest

from app.store.base import MappingUpsert
from app.store.pg_factory import LazyPool
from app.store.postgres import PostgresIngestStore
from tests.pg_cleanup import cleanup_pg

DSN = os.environ.get("TEST_DATABASE_URL", "")
pytestmark = pytest.mark.skipif(not DSN, reason="TEST_DATABASE_URL not set")

NOW = datetime(2026, 12, 20, 10, 0, tzinfo=UTC)


@pytest.fixture
async def pool() -> AsyncIterator[LazyPool]:
    p = LazyPool(DSN)
    yield p
    await p.close()


@dataclass
class _Tracker:
    """Per-run keys the test seeded, so the fixture deletes exactly those rows."""

    order_gids: list[str] = field(default_factory=list)
    webhook_ids: list[str] = field(default_factory=list)
    pending_gids: list[str] = field(default_factory=list)


@pytest.fixture
async def tracked(pool: LazyPool) -> AsyncIterator[_Tracker]:
    t = _Tracker()
    try:
        yield t
    finally:
        async with pool.acquire() as conn:
            await conn.execute(
                "DELETE FROM pending_address_changes WHERE order_gid = ANY($1::text[])",
                t.pending_gids,
            )
        await cleanup_pg(pool, order_gids=t.order_gids, webhook_ids=t.webhook_ids)


async def _seed(store: PostgresIngestStore, tracked: _Tracker) -> str:
    gid = f"gid://shopify/Order/addr-{uuid.uuid4()}"
    webhook_id = f"wh-{uuid.uuid4()}"
    tracked.order_gids.append(gid)
    tracked.webhook_ids.append(webhook_id)
    tracked.pending_gids.append(gid)
    mapping = MappingUpsert(
        order_gid=gid,
        order_name="tavas1",
        order_number_int=1,
        phone_e164="+919664290413",
        customer_name="Suman",
        email=None,
        language="en",
        financial_status_at_create=None,
        is_cod=False,
    )
    await store.ingest_order_created(webhook_id, "orders/create", mapping, None)
    return gid


def _mine(due: list[object], gids: set[str]) -> list[str]:
    """The shared test DB may hold other due rows: look only at this run's own orders."""
    return [d.order_gid for d in due if d.order_gid in gids]  # type: ignore[attr-defined]


async def test_due_ordering_and_earlier_due_wins(pool: LazyPool, tracked: _Tracker) -> None:
    store = PostgresIngestStore(pool)
    first = await _seed(store, tracked)
    second = await _seed(store, tracked)
    await store.set_address_due(first, NOW - timedelta(minutes=1))
    await store.set_address_due(second, NOW - timedelta(minutes=5))
    await store.set_address_due(second, NOW - timedelta(minutes=20))  # earlier pulls it forward
    await store.set_address_due(second, NOW)  # later is never pushed back
    due = await store.find_due_address_prompts(NOW, limit=1000)
    assert _mine(due, {first, second}) == [second, first]
    assert _mine(
        await store.find_due_address_prompts(NOW - timedelta(minutes=10), limit=1000),
        {first, second},
    ) == [second]


async def test_finished_prompt_is_terminal(pool: LazyPool, tracked: _Tracker) -> None:
    store = PostgresIngestStore(pool)
    sent = await _seed(store, tracked)
    skipped = await _seed(store, tracked)
    await store.set_address_due(sent, NOW)
    await store.set_address_due(skipped, NOW)
    await store.finish_address_prompt(sent, None)
    await store.finish_address_prompt(skipped, "cancelled")
    await store.set_address_due(sent, NOW)
    await store.set_address_due(skipped, NOW)
    assert _mine(await store.find_due_address_prompts(NOW, limit=1000), {sent, skipped}) == []


async def test_consume_pending_address_wins_exactly_once(pool: LazyPool, tracked: _Tracker) -> None:
    store = PostgresIngestStore(pool)
    gid = await _seed(store, tracked)
    pid = await store.create_pending_address(
        gid, "+919664290413", '{"a": 1}', NOW, NOW + timedelta(minutes=30)
    )
    results = await asyncio.gather(
        store.consume_pending_address(pid, gid, "+919664290413", NOW + timedelta(minutes=1)),
        store.consume_pending_address(pid, gid, "+919664290413", NOW + timedelta(minutes=1)),
    )
    won = [r for r in results if r is not None]
    assert len(won) == 1 and won[0].address_json == '{"a": 1}'


async def test_pending_rows_of_every_phone_are_pruned_and_phone_bound(
    pool: LazyPool, tracked: _Tracker
) -> None:
    store = PostgresIngestStore(pool)
    gid = await _seed(store, tracked)
    stale = await store.create_pending_address(
        gid, "+919000000001", "{}", NOW, NOW + timedelta(minutes=30)
    )
    later = NOW + timedelta(hours=2)
    fresh = await store.create_pending_address(
        gid, "+919664290413", "{}", later, later + timedelta(minutes=30)
    )
    # The other phone's expired row was pruned by this create (not only the same phone's).
    assert await store.consume_pending_address(stale, gid, "+919000000001", NOW) is None
    # A tap from a different phone consumes nothing; the owner still can.
    assert await store.consume_pending_address(fresh, gid, "+919000000001", later) is None
    assert await store.consume_pending_address(fresh, gid, "+919664290413", later) is not None
