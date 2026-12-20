"""The address prompt sweep: queues v2_address for due orders after a live Shopify re-check."""

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from app.deps import Container, get_container, reset_container
from app.jobs.address_prompts import run_address_prompts
from app.shopify.errors import ShopifyUnavailable
from app.shopify.models import Customer, Order, ShippingAddress
from app.store.base import MappingUpsert, OutboundDraft

NOW = datetime(2026, 12, 20, 10, 0, tzinfo=UTC)
GID = "gid://shopify/Order/1"
PHONE = "+919664290413"
ADDRESS = ShippingAddress(
    "Suman", "Shah", "12 Ring Road", None, "Surat", "Gujarat", "GJ", "395007", "IN", PHONE
)


def _order(**overrides: object) -> Order:
    base = Order(
        gid=GID,
        name="tavas1",
        email=None,
        phone=PHONE,
        shipping_phone=PHONE,
        billing_phone=None,
        financial_status=None,
        fulfillment_status=None,
        cancelled_at=None,
        tags=(),
        payment_gateway_names=(),
        total=None,
        customer_locale=None,
        shipping_address=ADDRESS,
    )
    return replace(base, **overrides)  # type: ignore[arg-type]


class FakeShopify:
    def __init__(self, order: Order | None, raises: Exception | None = None) -> None:
        self.order, self.raises, self.calls = order, raises, 0

    async def get_order(self, gid: str) -> Order | None:
        self.calls += 1
        if self.raises:
            raise self.raises
        return self.order


@pytest.fixture(autouse=True)
async def _fresh(master_key: str, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("APP_MASTER_KEY", master_key)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    reset_container()
    yield
    reset_container()


async def _seed(phone: str | None = PHONE) -> Container:
    c = get_container()
    await c.ingest.ingest_order_created(
        "w1",
        "orders/create",
        MappingUpsert(GID, "tavas1", 1, phone, "Suman", None, "en", None, False),
        None,
    )
    await c.ingest.set_address_due(GID, NOW)
    return c


async def _row(c: Container) -> dict[str, object]:
    draft = await c.ingest.find_outbound_by_dedupe_key(f"address_prompt:{GID}")
    assert draft is not None
    return json.loads(draft.payload_json)  # type: ignore[no-any-return]


async def test_due_order_gets_the_v2_address_template_once() -> None:
    c = await _seed()
    c.shopify = FakeShopify(_order())  # type: ignore[assignment]
    result = await run_address_prompts(c, NOW)
    assert result == {"due": 1, "queued": 1, "skipped": 0, "retry": 0}
    payload = await _row(c)
    assert payload["template"] == "v2_address"
    assert payload["buttons"] == [f"order:address:ok:{GID}"]
    assert payload["body_params"]["address_line"] == "12 Ring Road"  # type: ignore[index]
    # The second tick finds nothing due: the prompt is marked sent.
    assert await run_address_prompts(c, NOW + timedelta(minutes=5)) == {
        "due": 0,
        "queued": 0,
        "skipped": 0,
        "retry": 0,
    }


async def test_not_yet_due_is_left_alone() -> None:
    c = await _seed()
    shopify = FakeShopify(_order())
    c.shopify = shopify  # type: ignore[assignment]
    result = await run_address_prompts(c, NOW - timedelta(minutes=1))
    assert result == {"due": 0, "queued": 0, "skipped": 0, "retry": 0}
    assert shopify.calls == 0


async def test_hindi_preference_selects_hindi() -> None:
    c = await _seed()
    await c.ingest.set_customer_language(PHONE, "hi")
    c.shopify = FakeShopify(_order())  # type: ignore[assignment]
    await run_address_prompts(c, NOW)
    assert (await _row(c))["language"] == "hi"


async def test_no_stored_preference_defaults_to_english() -> None:
    c = await _seed()
    c.shopify = FakeShopify(_order())  # type: ignore[assignment]
    await run_address_prompts(c, NOW)
    assert (await _row(c))["language"] == "en"


async def test_customer_first_name_wins_then_shipping_first_name() -> None:
    c = await _seed()
    customer = Customer(
        "gid://shopify/Customer/1", "Priya", "Rao", None, None, None, None, None, None, None, None
    )
    c.shopify = FakeShopify(_order(customer=customer))  # type: ignore[assignment]
    await run_address_prompts(c, NOW)
    assert (await _row(c))["body_params"]["customer_name"] == "Priya"  # type: ignore[index]


async def test_shipping_first_name_is_the_fallback() -> None:
    c = await _seed()
    c.shopify = FakeShopify(_order(customer=None))  # type: ignore[assignment]
    await run_address_prompts(c, NOW)
    assert (await _row(c))["body_params"]["customer_name"] == "Suman"  # type: ignore[index]


@pytest.mark.parametrize(
    ("order", "reason"),
    [
        (None, "order_missing"),
        (_order(cancelled_at="2026-12-20T09:00:00Z"), "cancelled"),
        (_order(fulfillment_status="FULFILLED"), "dispatched"),
        (_order(shipping_address=None), "no_address"),
    ],
)
async def test_ineligible_orders_are_skipped_and_never_retried(
    order: Order | None, reason: str
) -> None:
    c = await _seed()
    c.shopify = FakeShopify(order)  # type: ignore[assignment]
    assert (await run_address_prompts(c, NOW))["skipped"] == 1
    assert await c.ingest.find_outbound_by_dedupe_key(f"address_prompt:{GID}") is None
    assert await c.ingest.find_due_address_prompts(NOW) == []


async def test_a_row_without_a_phone_is_skipped() -> None:
    c = await _seed(phone=None)
    c.shopify = FakeShopify(_order())  # type: ignore[assignment]
    assert await run_address_prompts(c, NOW) == {"due": 1, "queued": 0, "skipped": 1, "retry": 0}
    assert await c.ingest.find_outbound_by_dedupe_key(f"address_prompt:{GID}") is None
    assert await c.ingest.find_due_address_prompts(NOW) == []


async def test_shopify_outage_leaves_the_prompt_due_for_the_next_tick() -> None:
    c = await _seed()
    c.shopify = FakeShopify(None, ShopifyUnavailable("down"))  # type: ignore[assignment]
    assert (await run_address_prompts(c, NOW))["retry"] == 1
    assert len(await c.ingest.find_due_address_prompts(NOW)) == 1


async def test_a_dedupe_conflict_still_counts_as_sent() -> None:
    c = await _seed()
    c.shopify = FakeShopify(_order())  # type: ignore[assignment]
    await c.ingest.enqueue_outbound(
        OutboundDraft(f"address_prompt:{GID}", "address_prompt", PHONE, "{}")
    )
    assert await run_address_prompts(c, NOW) == {"due": 1, "queued": 1, "skipped": 0, "retry": 0}
    assert await c.ingest.find_due_address_prompts(NOW) == []


async def test_an_enqueue_failure_leaves_the_prompt_due(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    c = await _seed()
    c.shopify = FakeShopify(_order())  # type: ignore[assignment]

    async def boom(draft: OutboundDraft) -> int | None:
        raise RuntimeError("db down")

    monkeypatch.setattr(c.ingest, "enqueue_outbound", boom)
    assert (await run_address_prompts(c, NOW))["retry"] == 1
    assert len(await c.ingest.find_due_address_prompts(NOW)) == 1


async def _seed_second(c: Container, gid: str, phone: str) -> None:
    await c.ingest.ingest_order_created(
        "w2",
        "orders/create",
        MappingUpsert(gid, "tavas2", 2, phone, "Asha", None, "en", None, False),
        None,
    )
    await c.ingest.set_address_due(gid, NOW + timedelta(seconds=1))


class _PoisonedFirst(FakeShopify):
    def __init__(self, order: Order, bad_gid: str, error: Exception) -> None:
        super().__init__(order)
        self.bad_gid, self.error = bad_gid, error

    async def get_order(self, gid: str) -> Order | None:
        if gid == self.bad_gid:
            raise self.error
        return replace(self.order, gid=gid)  # type: ignore[arg-type]


async def test_one_poisoned_row_does_not_block_the_next_row() -> None:
    c = await _seed()
    gid2 = "gid://shopify/Order/2"
    await _seed_second(c, gid2, "+919876543210")
    c.shopify = _PoisonedFirst(_order(), GID, ValueError("bad row"))  # type: ignore[assignment]
    result = await run_address_prompts(c, NOW + timedelta(minutes=1))
    assert result == {"due": 2, "queued": 1, "skipped": 0, "retry": 1}
    assert await c.ingest.find_outbound_by_dedupe_key(f"address_prompt:{gid2}") is not None
    assert await c.ingest.find_outbound_by_dedupe_key(f"address_prompt:{GID}") is None
    # Still due for the next tick (not lost, not finished).
    due = await c.ingest.find_due_address_prompts(NOW + timedelta(minutes=2))
    assert [d.order_gid for d in due] == [GID]


async def test_a_poisoned_row_is_abandoned_after_the_give_up_window() -> None:
    c = await _seed()
    c.shopify = FakeShopify(None, ValueError("bad row"))  # type: ignore[assignment]
    late = NOW + timedelta(hours=25)
    assert await run_address_prompts(c, late) == {"due": 1, "queued": 0, "skipped": 1, "retry": 0}
    assert await c.ingest.find_due_address_prompts(late) == []
