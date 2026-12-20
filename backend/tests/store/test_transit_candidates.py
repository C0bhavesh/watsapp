"""find_transit_candidates contract: memory always, Postgres on the SCRATCH DB when set."""

import os
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import pytest

from app.shopify.models import Fulfillment, Order
from app.store.base import IngestStore, OutboundDraft
from app.store.memory import InMemoryIngestStore
from app.store.pg_factory import LazyPool
from app.store.postgres import PostgresIngestStore

DSN = os.environ.get("TEST_DATABASE_URL", "")
PHONE = "+919664290413"
NOW = datetime.now(UTC)


@dataclass
class Harness:
    store: IngestStore
    order_gids: list[str] = field(default_factory=list)
    dedupe_keys: list[str] = field(default_factory=list)

    async def seed(
        self,
        days_ago: float,
        *,
        tracking: str | None = "AWB1",
        cancelled: bool = False,
        status: str | None = None,
        checked_hours_ago: float | None = None,
    ) -> str:
        tag = uuid.uuid4().hex
        order_gid, fgid = f"gid://shopify/Order/{tag}", f"gid://shopify/Fulfillment/{tag}"
        self.order_gids.append(order_gid)
        await self.store.upsert_order_mirror(
            Order(
                gid=order_gid,
                name="tavas3733",
                email=None,
                phone=PHONE,
                shipping_phone=None,
                billing_phone=None,
                financial_status="PENDING",
                fulfillment_status="FULFILLED",
                cancelled_at="2026-12-09T00:00:00Z" if cancelled else None,
                tags=(),
                payment_gateway_names=(),
                total=None,
                customer_locale=None,
            )
        )
        await self.store.upsert_fulfillment(
            order_gid,
            Fulfillment(
                gid=fgid,
                status="success",
                tracking_company="Delhivery",
                tracking_number=tracking,
                tracking_url=None,
                created_at=(NOW - timedelta(days=days_ago)).isoformat(),
            ),
        )
        if status is not None or checked_hours_ago is not None:
            await self.store.set_fulfillment_shipment_status(
                fgid,
                status or "in_transit",
                checked_at=(
                    NOW - timedelta(hours=checked_hours_ago)
                    if checked_hours_ago is not None
                    else None
                ),
            )
        return fgid

    async def find(self) -> list[str]:
        found = await self.store.find_transit_candidates(
            shipped_after=NOW - timedelta(days=15),
            checked_before=NOW - timedelta(hours=6),
            limit=500,
        )
        return [c.fulfillment_gid for c in found]


async def _memory() -> AsyncIterator[Harness]:
    yield Harness(InMemoryIngestStore())


async def _postgres() -> AsyncIterator[Harness]:
    pool = LazyPool(DSN)
    h = Harness(PostgresIngestStore(pool))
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


async def test_only_eligible_in_transit_fulfillments_are_returned(h: Harness) -> None:
    eligible = await h.seed(5)
    in_transit = await h.seed(6, status="in_transit", checked_hours_ago=12)
    # Shipped only 1 day ago: NO age floor anymore, so it is eligible -- out-for-delivery is driven
    # by status change, not ship age (the delay window applies only in is_delayed_in_transit).
    recent = await h.seed(1)
    too_old = await h.seed(20)
    no_tracking = await h.seed(5, tracking=None)
    cancelled = await h.seed(5, cancelled=True)
    delivered = await h.seed(5, status="delivered")
    # Out for delivery is still watched (it can still be delivered or returned).
    out_for_delivery = await h.seed(5.5, status="out_for_delivery")
    recently_checked = await h.seed(5, status="in_transit", checked_hours_ago=1)
    parked = await h.seed(5)
    order_of_parked = h.order_gids[-1]
    await h.store.record_pending_delivery_confirmation(
        fulfillment_gid=parked, order_gid=order_of_parked, phone_e164=PHONE, due_at=NOW
    )
    # A fulfillment that already has a delayed message is still watched.
    messaged = await h.seed(5.2)
    key = f"fulfillment_delayed_in_transit:{messaged}"
    h.dedupe_keys.append(key)
    await h.store.enqueue_outbound(
        OutboundDraft(
            dedupe_key=key,
            kind="fulfillment_delayed_in_transit",
            phone_e164=PHONE,
            payload_json="{}",
        )
    )
    found = await h.find()
    mine = [
        g
        for g in found
        if g
        in {
            eligible,
            in_transit,
            recent,
            too_old,
            no_tracking,
            cancelled,
            delivered,
            out_for_delivery,
            recently_checked,
            parked,
            messaged,
        }
    ]
    # never-checked first ordered by created_at ASC (out-for-delivery 5.5d, delayed-messaged 5.2d,
    # eligible 5d, recent 1d), then the oldest check (in_transit).
    assert mine == [out_for_delivery, messaged, eligible, recent, in_transit]


async def test_candidate_carries_tracking_and_ship_time(h: Harness) -> None:
    fgid = await h.seed(4)
    found = await h.store.find_transit_candidates(
        shipped_after=NOW - timedelta(days=15),
        checked_before=NOW - timedelta(hours=6),
        limit=500,
    )
    mine = [c for c in found if c.fulfillment_gid == fgid]
    assert len(mine) == 1
    assert mine[0].tracking_number == "AWB1"
    assert mine[0].order_gid == h.order_gids[-1]
    assert abs((mine[0].shipped_at - (NOW - timedelta(days=4))).total_seconds()) < 2
