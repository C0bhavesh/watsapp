"""Gated real-Postgres proof of the per-order pincode state (check, alert claims, warning
due/finish, review). Skips cleanly without TEST_DATABASE_URL (never point it at production).
Needs the add_pincode_verification migration (schema.sql) applied. Touches only rows it creates."""

import asyncio
import os
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import pytest

from app.store.base import MappingUpsert
from app.store.pg_factory import LazyPool
from app.store.postgres import PostgresIngestStore
from tests.pg_cleanup import cleanup_pg

DSN = os.environ.get("TEST_DATABASE_URL", "")
pytestmark = pytest.mark.skipif(not DSN, reason="TEST_DATABASE_URL not set")

NOW = datetime(2026, 12, 21, 10, 0, tzinfo=UTC)
PHONE = "+919664290413"


@pytest.fixture
async def pool() -> AsyncIterator[LazyPool]:
    p = LazyPool(DSN)
    yield p
    await p.close()


class _Tracker:
    def __init__(self) -> None:
        self.order_gids: list[str] = []
        self.webhook_ids: list[str] = []


@pytest.fixture
async def tracked(pool: LazyPool) -> AsyncIterator[_Tracker]:
    t = _Tracker()
    try:
        yield t
    finally:
        await cleanup_pg(pool, order_gids=t.order_gids, webhook_ids=t.webhook_ids)


async def _seed(store: PostgresIngestStore, tracked: _Tracker, phone: str | None = PHONE) -> str:
    gid = f"gid://shopify/Order/pin-{uuid.uuid4()}"
    webhook_id = f"wh-{uuid.uuid4()}"
    tracked.order_gids.append(gid)
    tracked.webhook_ids.append(webhook_id)
    mapping = MappingUpsert(
        order_gid=gid,
        order_name="tavas1",
        order_number_int=1,
        phone_e164=phone,
        customer_name="Suman",
        email=None,
        language="en",
        financial_status_at_create=None,
        is_cod=False,
    )
    await store.ingest_order_created(webhook_id, "orders/create", mapping, None)
    return gid


def _mine(items: list[object], gids: set[str]) -> list[str]:
    return [i.order_gid for i in items if i.order_gid in gids]  # type: ignore[attr-defined]


async def test_unchecked_then_checked_and_updated_at_untouched(
    pool: LazyPool, tracked: _Tracker
) -> None:
    store = PostgresIngestStore(pool)
    gid = await _seed(store, tracked)
    async with pool.acquire() as conn:
        before = await conn.fetchval(
            "SELECT updated_at FROM order_mappings WHERE order_gid=$1", gid
        )
    assert gid in _mine(await store.find_unchecked_pincode(None, None, limit=100000), {gid})
    await store.record_pincode_check(gid, "ok", NOW, None)
    assert gid not in _mine(await store.find_unchecked_pincode(None, None, limit=100000), {gid})
    async with pool.acquire() as conn:
        after = await conn.fetchval("SELECT updated_at FROM order_mappings WHERE order_gid=$1", gid)
    assert after == before


async def test_hard_due_kept_on_recheck_and_cleared_by_other_status(
    pool: LazyPool, tracked: _Tracker
) -> None:
    store = PostgresIngestStore(pool)
    gid = await _seed(store, tracked)
    due = NOW + timedelta(hours=2)
    await store.record_pincode_check(gid, "invalid", NOW, due)
    await store.record_pincode_check(gid, "state_mismatch", NOW, due + timedelta(hours=5))
    found = await store.find_due_pincode_warnings(due, limit=100000)
    assert [d.due_at for d in found if d.order_gid == gid] == [due]
    await store.record_pincode_check(gid, "ok", NOW, due)
    assert _mine(await store.find_due_pincode_warnings(due, limit=100000), {gid}) == []


async def test_soft_unlisted_never_gets_a_due_time_and_clears_a_hard_one(
    pool: LazyPool, tracked: _Tracker
) -> None:
    store = PostgresIngestStore(pool)
    gid = await _seed(store, tracked)
    due = NOW + timedelta(hours=2)
    await store.record_pincode_check(gid, "unlisted", NOW, due)
    assert _mine(await store.find_due_pincode_warnings(due, limit=100000), {gid}) == []
    await store.record_pincode_check(gid, "invalid", NOW, due)
    assert _mine(await store.find_due_pincode_warnings(due, limit=100000), {gid}) != []
    await store.record_pincode_check(gid, "unlisted", NOW, due)
    assert _mine(await store.find_due_pincode_warnings(due, limit=100000), {gid}) == []


async def test_due_order_review_and_finish(pool: LazyPool, tracked: _Tracker) -> None:
    store = PostgresIngestStore(pool)
    first = await _seed(store, tracked)
    second = await _seed(store, tracked)
    reviewed = await _seed(store, tracked)
    sent = await _seed(store, tracked)
    nophone = await _seed(store, tracked, phone=None)
    for gid, minutes in ((first, 1), (second, 5), (reviewed, 6), (sent, 7), (nophone, 8)):
        await store.record_pincode_check(gid, "invalid", NOW, NOW - timedelta(minutes=minutes))
    await store.mark_pincode_review(reviewed, NOW)
    await store.finish_pincode_warning(sent, None)
    mine = {first, second, reviewed, sent, nophone}
    assert _mine(await store.find_due_pincode_warnings(NOW, limit=100000), mine) == [second, first]
    await store.finish_pincode_warning(second, "cancelled")
    assert _mine(await store.find_due_pincode_warnings(NOW, limit=100000), mine) == [first]


async def test_review_is_set_once(pool: LazyPool, tracked: _Tracker) -> None:
    store = PostgresIngestStore(pool)
    gid = await _seed(store, tracked)
    await store.mark_pincode_review(gid, NOW)
    await store.mark_pincode_review(gid, NOW + timedelta(hours=1))
    async with pool.acquire() as conn:
        got = await conn.fetchval(
            "SELECT pincode_review_at FROM order_mappings WHERE order_gid=$1", gid
        )
    assert got == NOW


async def test_claims_are_first_wins_and_release_reopens(pool: LazyPool, tracked: _Tracker) -> None:
    store = PostgresIngestStore(pool)
    gid = await _seed(store, tracked)
    results = await asyncio.gather(
        store.claim_pincode_alert(gid, NOW), store.claim_pincode_alert(gid, NOW)
    )
    assert sorted(results) == [False, True]
    await store.release_pincode_alert(gid)
    assert await store.claim_pincode_alert(gid, NOW) is True
    assert await store.claim_address_failed_alert(gid, NOW) is True
    assert await store.claim_address_failed_alert(gid, NOW) is False
    await store.release_address_failed_alert(gid)
    assert await store.claim_address_failed_alert(gid, NOW) is True
    assert await store.claim_pincode_alert("gid://shopify/Order/missing", NOW) is False
