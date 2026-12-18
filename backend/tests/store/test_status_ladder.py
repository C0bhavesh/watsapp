"""Forward-only shipment_status ladder and the sweep candidate query (in-memory store)."""

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import pytest

from app.deps import get_container, reset_container
from app.shopify.models import status_rank
from app.store.base import OutboundDraft
from tests.tracking_helpers import seed_fulfillment


@pytest.fixture(autouse=True)
async def _fresh(master_key: str, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[None]:
    monkeypatch.setenv("APP_MASTER_KEY", master_key)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    reset_container()
    yield
    reset_container()


def test_status_rank_orders_the_ladder() -> None:
    ranks = [status_rank(s) for s in ("in_transit", "in_city", "out_for_delivery", "rto")]
    assert ranks == sorted(ranks) and len(set(ranks)) == 4
    assert status_rank("picked_up") == status_rank("in_transit")
    assert status_rank("attempted_delivery") == status_rank("out_for_delivery")
    assert status_rank(None) == status_rank("something_unknown") == 0


async def test_write_returns_the_stored_status() -> None:
    _, fgid = await seed_fulfillment(1)
    store = get_container().ingest
    assert await store.set_fulfillment_shipment_status(fgid, "in_transit") == "in_transit"
    assert await store.set_fulfillment_shipment_status(fgid, "in_city") == "in_city"
    assert await store.set_fulfillment_shipment_status("gid://nope", "in_city") is None


async def test_status_never_moves_backwards() -> None:
    _, fgid = await seed_fulfillment(2)
    store = get_container().ingest
    await store.set_fulfillment_shipment_status(fgid, "out_for_delivery")
    assert await store.set_fulfillment_shipment_status(fgid, "in_city") == "out_for_delivery"
    assert await store.set_fulfillment_shipment_status(fgid, "in_transit") == "out_for_delivery"
    assert await store.set_fulfillment_shipment_status(fgid, "something_unknown") == (
        "out_for_delivery"
    )
    assert await store.set_fulfillment_shipment_status(fgid, "rto") == "rto"


async def test_terminal_status_is_never_overwritten() -> None:
    _, fgid = await seed_fulfillment(3)
    store = get_container().ingest
    await store.set_fulfillment_shipment_status(fgid, "rto")
    assert await store.set_fulfillment_shipment_status(fgid, "delivered") == "rto"


async def test_snapshot_is_written_even_when_status_is_held() -> None:
    _, fgid = await seed_fulfillment(4)
    store = get_container().ingest
    await store.set_fulfillment_shipment_status(fgid, "out_for_delivery")
    when = datetime.now(UTC)
    await store.set_fulfillment_shipment_status(
        fgid, "in_transit", tracking_city="Surat", checked_at=when
    )
    state = await store.get_fulfillment_notify_state(fgid)
    assert state is not None and state.shipment_status == "out_for_delivery"
    order_gid = "gid://shopify/Order/4"
    (fulfillment,) = (await store.get_mirrored_order(order_gid)).fulfillments  # type: ignore[union-attr]
    assert fulfillment.tracking_city == "Surat"


async def test_candidates_keep_out_for_delivery_and_delayed_parcels() -> None:
    _, ofd = await seed_fulfillment(5)
    _, delayed = await seed_fulfillment(6)
    _, delivered = await seed_fulfillment(7)
    store = get_container().ingest
    await store.set_fulfillment_shipment_status(ofd, "out_for_delivery")
    await store.set_fulfillment_shipment_status(delivered, "delivered")
    await store.enqueue_outbound(
        OutboundDraft(
            dedupe_key=f"fulfillment_delayed_in_transit:{delayed}",
            kind="fulfillment_delayed_in_transit",
            phone_e164="+919664290413",
            payload_json="{}",
        )
    )
    now = datetime.now(UTC)
    found = await store.find_transit_candidates(
        shipped_after=now - timedelta(days=15), checked_before=now, limit=50
    )
    assert {c.fulfillment_gid for c in found} == {ofd, delayed}
