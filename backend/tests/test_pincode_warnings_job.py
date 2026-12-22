"""The pincode warning sweep: queues v2_pincode_warning for COD orders still hard-flagged."""

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from app.core.pincode_check import PincodeRow
from app.deps import Container, get_container, reset_container
from app.jobs.address_prompts import customer_name_for
from app.jobs.pincode_warnings import run_pincode_warnings
from app.shopify.errors import ShopifyAuthError, ShopifyGraphQLError, ShopifyUnavailable
from app.shopify.models import Customer, Order, ShippingAddress
from app.store.base import MappingUpsert, OutboundDraft

NOW = datetime(2026, 12, 21, 10, 0, tzinfo=UTC)
GID = "gid://shopify/Order/1"
GID2 = "gid://shopify/Order/2"
PHONE = "+919664290413"
SURAT = [PincodeRow("395007", "Adajan S.O", "Surat", "GJ", "Gujarat")]
BAD_ADDRESS = ShippingAddress(
    "Suman", "Shah", "12 Ring Road", None, "Surat", "Gujarat", "GJ", "999999", "IN", PHONE
)
GOOD_ADDRESS = replace(BAD_ADDRESS, zip="395007")
UNLISTED_ADDRESS = replace(BAD_ADDRESS, zip="395099")  # absent, but a Gujarat prefix
EMPTY: dict[str, int] = {"due": 0, "queued": 0, "skipped": 0, "retry": 0, "unknown": 0}


def _order(gid: str = GID, **overrides: object) -> Order:
    base = Order(
        gid=gid,
        name="tavas1",
        email=None,
        phone=PHONE,
        shipping_phone=PHONE,
        billing_phone=None,
        financial_status=None,
        fulfillment_status=None,
        cancelled_at=None,
        tags=("pincode-invalid",),
        payment_gateway_names=("Cash on Delivery (COD)",),
        total=None,
        customer_locale=None,
        shipping_address=BAD_ADDRESS,
    )
    return replace(base, **overrides)  # type: ignore[arg-type]


class FakeShopify:
    def __init__(self, orders: dict[str, Order | Exception | None] | None = None) -> None:
        self.orders = orders or {}
        self.calls = 0

    async def get_order(self, gid: str) -> Order | None:
        self.calls += 1
        found = self.orders.get(gid)
        if isinstance(found, Exception):
            raise found
        return found


@pytest.fixture(autouse=True)
async def _fresh(master_key: str, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("APP_MASTER_KEY", master_key)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    reset_container()
    yield
    reset_container()


async def _seed(*gids: str, phone: str | None = PHONE) -> Container:
    c = get_container()
    await c.ingest.replace_pincode_directory(SURAT)
    for n, gid in enumerate(gids or (GID,), start=1):
        await c.ingest.ingest_order_created(
            f"w{n}",
            "orders/create",
            MappingUpsert(gid, f"tavas{n}", n, phone, "Suman", None, "en", None, False),
            None,
        )
        await c.ingest.record_pincode_check(gid, "invalid", NOW - timedelta(hours=3), NOW)
    return c


async def _enqueue_boom(draft: OutboundDraft) -> int | None:
    raise RuntimeError("db down")


def _counts(**kw: int) -> dict[str, int]:
    return {"due": 0, "queued": 0, "skipped": 0, "retry": 0, "unknown": 0, **kw}


def _use(c: Container, shopify: FakeShopify) -> FakeShopify:
    c.shopify = shopify  # type: ignore[assignment]
    return shopify


async def _payload(c: Container, gid: str = GID) -> dict[str, object]:
    draft = await c.ingest.find_outbound_by_dedupe_key(f"pincode_warning:{gid}")
    assert draft is not None
    assert draft.kind == "pincode_warning"
    assert draft.phone_e164 == PHONE
    return json.loads(draft.payload_json)  # type: ignore[no-any-return]


async def _due(c: Container, at: datetime = NOW) -> list[str]:
    return [d.order_gid for d in await c.ingest.find_due_pincode_warnings(at)]


async def test_hard_flagged_cod_order_is_queued_once_with_the_review_button() -> None:
    c = await _seed()
    _use(c, FakeShopify({GID: _order()}))
    assert await run_pincode_warnings(c, NOW) == {
        "due": 1,
        "queued": 1,
        "skipped": 0,
        "retry": 0,
        "unknown": 0,
    }
    payload = await _payload(c)
    assert payload["template"] == "v2_pincode_warning"
    assert payload["language"] == "en"
    assert payload["buttons"] == [f"order:pincode:review:{GID}"]
    assert payload["body_params"] == {
        "customer_name": "Suman",
        "order_id": "tavas1",
        "pincode": "999999",
        "city_name": "Surat",
    }
    # The second sweep finds nothing: the warning is marked sent, never queued twice.
    assert await run_pincode_warnings(c, NOW) == EMPTY


async def test_hindi_preference_selects_the_hindi_variant() -> None:
    c = await _seed()
    await c.ingest.set_customer_language(PHONE, "hi")
    _use(c, FakeShopify({GID: _order()}))
    await run_pincode_warnings(c, NOW)
    assert (await _payload(c))["language"] == "hi"


async def test_customer_first_name_wins() -> None:
    c = await _seed()
    customer = Customer(
        "gid://shopify/Customer/1", "Priya", "Rao", None, None, None, None, None, None, None, None
    )
    _use(c, FakeShopify({GID: _order(customer=customer)}))
    await run_pincode_warnings(c, NOW)
    assert (await _payload(c))["body_params"]["customer_name"] == "Priya"  # type: ignore[index]


def test_customer_name_for_is_public_and_falls_back_to_the_shipping_name() -> None:
    assert customer_name_for(_order(customer=None), BAD_ADDRESS) == "Suman"


async def test_two_overlapping_runs_enqueue_exactly_one_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    c = await _seed()
    _use(c, FakeShopify({GID: _order()}))
    stale = await c.ingest.find_due_pincode_warnings(NOW)  # both runs saw the same due row

    async def same_rows(now: datetime, limit: int = 25) -> list[object]:
        return list(stale)

    monkeypatch.setattr(c.ingest, "find_due_pincode_warnings", same_rows)
    first = await run_pincode_warnings(c, NOW)
    second = await run_pincode_warnings(c, NOW)
    assert first == second == {"due": 1, "queued": 1, "skipped": 0, "retry": 0, "unknown": 0}
    keys = [k for k in c.ingest._outbound_meta if k.startswith("pincode_warning:")]  # type: ignore[attr-defined]
    assert keys == [f"pincode_warning:{GID}"]


async def test_not_yet_due_is_left_alone() -> None:
    c = await _seed()
    shopify = _use(c, FakeShopify({GID: _order()}))
    assert await run_pincode_warnings(c, NOW - timedelta(minutes=1)) == EMPTY
    assert shopify.calls == 0


async def test_a_review_tap_means_never_due() -> None:
    c = await _seed()
    await c.ingest.mark_pincode_review(GID, NOW)
    shopify = _use(c, FakeShopify({GID: _order()}))
    assert await run_pincode_warnings(c, NOW) == EMPTY
    assert shopify.calls == 0


@pytest.mark.parametrize(
    ("order", "reason"),
    [
        (None, "order_missing"),
        (_order(cancelled_at="2026-12-21T09:00:00Z"), "cancelled"),
        (_order(fulfillment_status="FULFILLED"), "dispatched"),
        (_order(shipping_address=None), "no_address"),
        (_order(payment_gateway_names=(), tags=("pincode-invalid",)), "not_cod"),
        (_order(shipping_address=GOOD_ADDRESS), "fixed"),
        (_order(tags=()), "tag_removed"),
        (_order(tags=("pincode-review",)), "tag_removed"),
        # A soft tag is no hard flag to warn about, even while the live check is hard.
        (_order(tags=("pincode-unlisted",)), "tag_removed"),
        # Stored invalid before the unlisted status existed: the live re-check is soft now.
        (_order(shipping_address=UNLISTED_ADDRESS), "fixed"),
        (_order(shipping_address=UNLISTED_ADDRESS, tags=("pincode-unlisted",)), "fixed"),
    ],
)
async def test_each_skip_reason_is_recorded_and_never_retried(
    order: Order | None, reason: str
) -> None:
    c = await _seed()
    _use(c, FakeShopify({GID: order}))
    assert await run_pincode_warnings(c, NOW) == {
        "due": 1,
        "queued": 0,
        "skipped": 1,
        "retry": 0,
        "unknown": 0,
    }
    assert await c.ingest.find_outbound_by_dedupe_key(f"pincode_warning:{GID}") is None
    assert c.ingest._pincode[GID].warn_skip_reason == reason  # type: ignore[attr-defined]
    assert await run_pincode_warnings(c, NOW) == EMPTY


async def test_a_soft_flag_status_is_not_warned_even_with_a_stale_tag() -> None:
    c = await _seed()
    _use(c, FakeShopify({GID: _order(shipping_address=GOOD_ADDRESS, tags=("pincode-mismatch",))}))
    assert (await run_pincode_warnings(c, NOW))["skipped"] == 1
    assert c.ingest._pincode[GID].warn_skip_reason == "fixed"  # type: ignore[attr-defined]


async def test_shopify_outage_on_the_fetch_stops_the_tick() -> None:
    c = await _seed(GID, GID2)
    shopify = _use(c, FakeShopify({GID: ShopifyUnavailable("down"), GID2: _order(GID2)}))
    result = await run_pincode_warnings(c, NOW)
    assert result == {"due": 1, "queued": 0, "skipped": 0, "retry": 1, "unknown": 0}
    assert shopify.calls == 1  # the second row was not even attempted
    assert await _due(c) == [GID, GID2]
    assert await c.ingest.find_outbound_by_dedupe_key(f"pincode_warning:{GID2}") is None


async def test_an_ownership_mismatch_is_retried_not_finished() -> None:
    c = await _seed(phone="+919800000001")
    _use(c, FakeShopify({GID: _order()}))
    assert await run_pincode_warnings(c, NOW) == {
        "due": 1,
        "queued": 0,
        "skipped": 0,
        "retry": 1,
        "unknown": 0,
    }
    assert await _due(c) == [GID]
    assert await c.ingest.find_outbound_by_dedupe_key(f"pincode_warning:{GID}") is None


async def test_authorisation_failing_after_a_good_fetch_is_transient(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    c = await _seed()
    _use(c, FakeShopify({GID: _order()}))

    async def none(*args: object, **kwargs: object) -> None:
        return None

    monkeypatch.setattr("app.jobs.pincode_warnings.resolve_by_gid", none)
    assert (await run_pincode_warnings(c, NOW))["retry"] == 1
    assert await _due(c) == [GID]


async def test_an_enqueue_failure_leaves_the_row_due(monkeypatch: pytest.MonkeyPatch) -> None:
    c = await _seed()
    _use(c, FakeShopify({GID: _order()}))

    async def boom(draft: OutboundDraft) -> int | None:
        raise RuntimeError("db down")

    monkeypatch.setattr(c.ingest, "enqueue_outbound", boom)
    assert (await run_pincode_warnings(c, NOW))["retry"] == 1
    assert await _due(c) == [GID]


async def test_a_dedupe_conflict_still_counts_as_queued() -> None:
    c = await _seed()
    _use(c, FakeShopify({GID: _order()}))
    await c.ingest.enqueue_outbound(
        OutboundDraft(f"pincode_warning:{GID}", "pincode_warning", PHONE, "{}")
    )
    assert await run_pincode_warnings(c, NOW) == {
        "due": 1,
        "queued": 1,
        "skipped": 0,
        "retry": 0,
        "unknown": 0,
    }
    assert await _due(c) == []


async def test_a_poisoned_row_is_abandoned_after_the_give_up_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    c = await _seed()
    _use(c, FakeShopify({GID: _order()}))
    monkeypatch.setattr(c.ingest, "enqueue_outbound", _enqueue_boom)
    late = NOW + timedelta(hours=25)
    assert await run_pincode_warnings(c, late) == {
        "due": 1,
        "queued": 0,
        "skipped": 1,
        "retry": 0,
        "unknown": 0,
    }
    assert c.ingest._pincode[GID].warn_skip_reason == "gave_up"  # type: ignore[attr-defined]
    assert await run_pincode_warnings(c, late) == EMPTY


async def test_a_failing_give_up_write_is_retried_not_raised(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    c = await _seed()
    _use(c, FakeShopify({GID: _order()}))

    async def boom(gid: str, reason: str | None) -> None:
        raise RuntimeError("db down")

    monkeypatch.setattr(c.ingest, "enqueue_outbound", _enqueue_boom)
    monkeypatch.setattr(c.ingest, "finish_pincode_warning", boom)
    result = await run_pincode_warnings(c, NOW + timedelta(hours=25))
    assert result == {"due": 1, "queued": 0, "skipped": 0, "retry": 1, "unknown": 0}


async def test_a_failure_after_a_good_fetch_does_not_stop_a_later_good_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    c = await _seed(GID, GID2)
    # GID belongs to another phone, so authorisation fails after a successful fetch.
    await c.ingest.ingest_order_created(
        "w9",
        "orders/create",
        MappingUpsert(GID, "tavas1", 1, "+919800000001", "Suman", None, "en", None, False),
        None,
    )
    _use(c, FakeShopify({GID: _order(), GID2: _order(GID2)}))
    result = await run_pincode_warnings(c, NOW)
    assert result == {"due": 2, "queued": 1, "skipped": 0, "retry": 1, "unknown": 0}
    assert await c.ingest.find_outbound_by_dedupe_key(f"pincode_warning:{GID2}") is not None
    assert await _due(c) == [GID]
    # The next tick retries only the stuck row, with no retry loop on the finished one.
    again = await run_pincode_warnings(c, NOW)
    assert again == {"due": 1, "queued": 0, "skipped": 0, "retry": 1, "unknown": 0}


async def test_state_mismatch_order_with_the_mismatch_tag_is_warned() -> None:
    c = await _seed()
    wrong_state = replace(GOOD_ADDRESS, province="Maharashtra", province_code="MH")
    _use(c, FakeShopify({GID: _order(shipping_address=wrong_state, tags=("pincode-mismatch",))}))
    assert (await run_pincode_warnings(c, NOW))["queued"] == 1
    assert (await _payload(c))["body_params"]["pincode"] == "395007"  # type: ignore[index]


async def test_a_given_up_row_does_not_stop_the_rest_of_the_tick() -> None:
    c = await _seed(GID, GID2)
    # GID belongs to another phone: authorisation fails after a good fetch (row-specific).
    await c.ingest.ingest_order_created(
        "w9",
        "orders/create",
        MappingUpsert(GID, "tavas1", 1, "+919800000001", "Suman", None, "en", None, False),
        None,
    )
    _use(c, FakeShopify({GID: _order(), GID2: _order(GID2)}))
    result = await run_pincode_warnings(c, NOW + timedelta(hours=25))
    assert result == {"due": 2, "queued": 1, "skipped": 1, "retry": 0, "unknown": 0}
    assert await c.ingest.find_outbound_by_dedupe_key(f"pincode_warning:{GID2}") is not None


# --- F3: an outage never gives up ---


async def test_an_outage_on_a_long_overdue_row_stops_the_tick_and_never_gives_up() -> None:
    c = await _seed(GID, GID2)
    shopify = _use(c, FakeShopify({GID: ShopifyUnavailable("down"), GID2: _order(GID2)}))
    late = NOW + timedelta(hours=25)
    for _ in range(2):
        assert await run_pincode_warnings(c, late) == _counts(due=1, retry=1)
    assert shopify.calls == 2  # one failed fetch per tick, the second row never attempted
    assert await _due(c, late) == [GID, GID2]
    assert c.ingest._pincode[GID].warn_skip_reason is None  # type: ignore[attr-defined]


# --- F5: an order already in review is skipped ---


async def test_an_order_carrying_the_review_tag_is_skipped_in_review() -> None:
    c = await _seed()
    _use(c, FakeShopify({GID: _order(tags=("pincode-invalid", "Pincode-Review"))}))
    assert await run_pincode_warnings(c, NOW) == _counts(due=1, skipped=1)
    assert c.ingest._pincode[GID].warn_skip_reason == "in_review"  # type: ignore[attr-defined]
    assert await c.ingest.find_outbound_by_dedupe_key(f"pincode_warning:{GID}") is None
    assert await run_pincode_warnings(c, NOW) == EMPTY


# --- F1: an empty directory never queues a warning and never finishes the row ---


async def test_an_empty_directory_queues_nothing_and_leaves_rows_due() -> None:
    c = await _seed()
    await c.ingest.replace_pincode_directory([])
    shopify = _use(c, FakeShopify({GID: _order()}))
    for _ in range(2):
        assert await run_pincode_warnings(c, NOW) == _counts(unknown=1)
    assert shopify.calls == 0
    assert await _due(c) == [GID]
    assert c.ingest._pincode[GID].warn_skip_reason is None  # type: ignore[attr-defined]


async def test_directory_emptied_mid_sweep_stops_and_leaves_the_row_due(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    c = await _seed(GID, GID2)
    shopify = _use(c, FakeShopify({GID: _order(), GID2: _order(GID2)}))
    answers = [True]

    async def loaded() -> bool:
        return answers.pop(0) if answers else False

    async def no_rows(pincode: str) -> list[PincodeRow]:
        return []

    monkeypatch.setattr(c.ingest, "pincode_directory_loaded", loaded)
    monkeypatch.setattr(c.ingest, "pincode_rows", no_rows)
    assert await run_pincode_warnings(c, NOW) == _counts(due=1, unknown=1)
    assert shopify.calls == 1
    assert await _due(c) == [GID, GID2]


# --- F4: wall-clock guard ---


async def test_a_spent_deadline_attempts_no_row() -> None:
    c = await _seed()
    shopify = _use(c, FakeShopify({GID: _order()}))
    spent = asyncio.get_running_loop().time() - 1
    assert await run_pincode_warnings(c, NOW, deadline=spent) == _counts()
    assert shopify.calls == 0
    assert await _due(c) == [GID]


# --- N1: only transport/auth/token errors from get_order count as an outage ---


@pytest.mark.parametrize("error", [ShopifyGraphQLError(["bad id"]), ValueError("unparseable")])
async def test_a_row_specific_fetch_error_does_not_block_later_warnings_and_is_given_up(
    error: Exception,
) -> None:
    c = await _seed(GID, GID2)
    shopify = _use(c, FakeShopify({GID: error, GID2: _order(GID2)}))
    assert await run_pincode_warnings(c, NOW) == _counts(due=2, queued=1, retry=1)
    assert await c.ingest.find_outbound_by_dedupe_key(f"pincode_warning:{GID2}") is not None
    assert await run_pincode_warnings(c, NOW) == _counts(due=1, retry=1)
    late = NOW + timedelta(hours=25)
    assert await run_pincode_warnings(c, late) == _counts(due=1, skipped=1)
    assert c.ingest._pincode[GID].warn_skip_reason == "gave_up"  # type: ignore[attr-defined]
    assert await run_pincode_warnings(c, late) == EMPTY
    assert shopify.calls >= 4


@pytest.mark.parametrize("error", [ShopifyUnavailable("down"), ShopifyAuthError("token")])
async def test_a_transport_fetch_error_stops_the_tick_and_never_gives_up(error: Exception) -> None:
    c = await _seed(GID, GID2)
    shopify = _use(c, FakeShopify({GID: error, GID2: _order(GID2)}))
    late = NOW + timedelta(hours=25)
    for _ in range(2):
        assert await run_pincode_warnings(c, late) == _counts(due=1, retry=1)
    assert shopify.calls == 2
    assert await _due(c, late) == [GID, GID2]
