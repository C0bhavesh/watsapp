"""Resend bookkeeping + notify-state contract: in-memory always, Postgres when TEST_DATABASE_URL is
set (the SCRATCH project, never production)."""

import os
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime

import pytest

from app.core.notify_guard import FulfillmentNotifyState
from app.shopify.models import Fulfillment, Order
from app.store.base import INLINE_TIMEOUT_REQUEUED_CODE, IngestStore, OutboundDraft
from app.store.memory import InMemoryIngestStore
from app.store.pg_factory import LazyPool
from app.store.postgres import PostgresIngestStore

DSN = os.environ.get("TEST_DATABASE_URL", "")
PHONE = "+919664290413"


def _order(gid: str, cancelled: bool = False) -> Order:
    return Order(
        gid=gid,
        name="tavas3733",
        email=None,
        phone=PHONE,
        shipping_phone=None,
        billing_phone=None,
        financial_status="PENDING",
        fulfillment_status="FULFILLED",
        cancelled_at="2026-12-09T00:00:00Z" if cancelled else None,
        tags=(),
        payment_gateway_names=("Cash on Delivery (COD)",),
        total=None,
        customer_locale=None,
    )


def _fulfillment(gid: str) -> Fulfillment:
    return Fulfillment(
        gid=gid,
        status="success",
        tracking_company="Delhivery",
        tracking_number="AWB1",
        tracking_url=None,
        created_at=datetime.now(UTC).isoformat(),
    )


@dataclass
class Harness:
    store: IngestStore
    row: Callable[[int], Awaitable[tuple[str, int, str | None]]]
    order_gids: list[str] = field(default_factory=list)
    dedupe_keys: list[str] = field(default_factory=list)

    async def seed(self, cancelled: bool = False) -> tuple[str, str]:
        tag = uuid.uuid4().hex
        order_gid = f"gid://shopify/Order/{tag}"
        fulfillment_gid = f"gid://shopify/Fulfillment/{tag}"
        self.order_gids.append(order_gid)
        await self.store.upsert_order_mirror(_order(order_gid, cancelled))
        await self.store.upsert_fulfillment(order_gid, _fulfillment(fulfillment_gid))
        return order_gid, fulfillment_gid

    async def enqueue(self, kind: str, fulfillment_gid: str) -> int:
        key = f"{kind}:{fulfillment_gid}"
        self.dedupe_keys.append(key)
        row_id = await self.store.enqueue_outbound(
            OutboundDraft(dedupe_key=key, kind=kind, phone_e164=PHONE, payload_json="{}")
        )
        assert row_id is not None
        return row_id


async def _memory() -> AsyncIterator[Harness]:
    store = InMemoryIngestStore()

    async def row(id_: int) -> tuple[str, int, str | None]:
        meta = store._meta_by_id(id_)
        assert meta is not None
        return meta.state, meta.retry_count, meta.last_error_code

    yield Harness(store, row)


async def _postgres() -> AsyncIterator[Harness]:
    pool = LazyPool(DSN)

    async def row(id_: int) -> tuple[str, int, str | None]:
        async with pool.acquire() as conn:
            r = await conn.fetchrow(
                "SELECT state, retry_count, last_error_code FROM outbound_messages WHERE id = $1",
                id_,
            )
        assert r is not None
        return str(r["state"]), int(r["retry_count"]), r["last_error_code"]

    h = Harness(PostgresIngestStore(pool), row)
    try:
        yield h
    finally:
        async with pool.acquire() as conn:
            await conn.execute(
                "DELETE FROM outbound_messages WHERE dedupe_key = ANY($1)", h.dedupe_keys
            )
            await conn.execute("DELETE FROM orders WHERE gid = ANY($1)", h.order_gids)
        await pool.close()


@pytest.fixture(params=["memory", "postgres"])
async def h(request: pytest.FixtureRequest) -> AsyncIterator[Harness]:
    if request.param == "postgres" and not DSN:
        pytest.skip("TEST_DATABASE_URL not set")
    gen = _postgres() if request.param == "postgres" else _memory()
    async for harness in gen:
        yield harness


async def test_requeue_inline_timeout_happens_exactly_once(h: Harness) -> None:
    _o, f = await h.seed()
    row_id = await h.enqueue("fulfillment_shipped", f)
    claim = await h.store.claim_outbound_by_id(row_id)
    assert claim is not None and claim.retry_count == 0
    assert await h.store.requeue_inline_timeout_once(row_id) is True
    assert await h.row(row_id) == ("queued", 1, INLINE_TIMEOUT_REQUEUED_CODE)
    again = await h.store.claim_outbound_by_id(row_id)
    assert again is not None and again.retry_count == 1
    assert await h.store.requeue_inline_timeout_once(row_id) is False
    assert (await h.row(row_id))[0] == "processing"


async def test_requeue_is_a_no_op_for_a_row_that_is_not_processing(h: Harness) -> None:
    _o, f = await h.seed()
    row_id = await h.enqueue("fulfillment_shipped", f)
    assert await h.store.requeue_inline_timeout_once(row_id) is False
    assert await h.row(row_id) == ("queued", 0, None)


async def test_drain_claim_carries_retry_count(h: Harness) -> None:
    _o, f = await h.seed()
    row_id = await h.enqueue("fulfillment_delivered", f)
    await h.store.claim_outbound_by_id(row_id)
    await h.store.requeue_inline_timeout_once(row_id)
    claims = await h.store.claim_queued_outbound(limit=500)
    mine = [c for c in claims if c.id == row_id]
    assert len(mine) == 1 and mine[0].retry_count == 1


async def test_mark_suppressed_with_and_without_a_code(h: Harness) -> None:
    _o, f = await h.seed()
    first = await h.enqueue("fulfillment_shipped", f)
    second = await h.enqueue("fulfillment_delivered", f)
    await h.store.mark_outbound_suppressed(first, "stale")
    await h.store.mark_outbound_suppressed(second)
    assert await h.row(first) == ("suppressed", 0, "stale")
    assert await h.row(second) == ("suppressed", 0, None)


async def test_notify_state_unknown_fulfillment_is_none(h: Harness) -> None:
    assert await h.store.get_fulfillment_notify_state("gid://shopify/Fulfillment/nope") is None


async def test_notify_state_reflects_status_confirmation_and_cancellation(h: Harness) -> None:
    order_gid, f = await h.seed()
    assert await h.store.get_fulfillment_notify_state(f) == FulfillmentNotifyState(
        order_gid, False, None, None
    )
    await h.store.set_fulfillment_shipment_status(f, "in_transit")
    await h.store.record_pending_delivery_confirmation(
        fulfillment_gid=f, order_gid=order_gid, phone_e164=PHONE, due_at=datetime.now(UTC)
    )
    await h.store.set_delivery_confirmation_state(f, "rto")
    assert await h.store.get_fulfillment_notify_state(f) == FulfillmentNotifyState(
        order_gid, False, "in_transit", "rto"
    )
    cancelled_order, cancelled_f = await h.seed(cancelled=True)
    state = await h.store.get_fulfillment_notify_state(cancelled_f)
    assert state is not None and state.order_cancelled is True
