import pytest

from app.channels.copy import copy_for
from app.core.size_change import SizeChangeFacts, encode_size_payload
from app.core.size_change_flow import evaluate_size_change, prior_size_edit
from app.shopify.errors import ShopifyUnavailable
from app.shopify.models import LineItem, Money, Order, ProductVariantInfo
from app.store.memory import InMemoryIngestStore

WA_ID = "919999999999"
PHONE = "+919999999999"
GID = "gid://shopify/Order/1"
OLD = "gid://shopify/ProductVariant/1"
NEW = "gid://shopify/ProductVariant/2"
LINE_GID = "gid://shopify/LineItem/10"
PRODUCT = "gid://shopify/Product/5"


def _variant(
    vid: str, size: str, *, price: str = "1099.00", available: bool = True, colour: str = "Black"
) -> ProductVariantInfo:
    return ProductVariantInfo(vid, size, price, (("Color", colour), ("Size", size)), available)


VARIANTS = [
    _variant(OLD, "M"),
    _variant(NEW, "L"),
    _variant("gid://shopify/ProductVariant/3", "XL"),
]


def _line(**kw: object) -> LineItem:
    base: dict[str, object] = dict(
        title="Kurta",
        quantity=1,
        variant_title="Black / M",
        price=Money("1099.00", "INR"),
        gid=LINE_GID,
        variant_gid=OLD,
        product_gid=PRODUCT,
    )
    base.update(kw)
    return LineItem(**base)  # type: ignore[arg-type]


def _order(**kw: object) -> Order:
    base: dict[str, object] = dict(
        gid=GID,
        name="tavas6220",
        email=None,
        phone=PHONE,
        shipping_phone=None,
        billing_phone=None,
        financial_status="PENDING",
        fulfillment_status="UNFULFILLED",
        cancelled_at=None,
        tags=(),
        payment_gateway_names=("Cash on Delivery",),
        total=Money("1099.00", "INR"),
        customer_locale=None,
        line_items=(_line(),),
    )
    base.update(kw)
    return Order(**base)  # type: ignore[arg-type]


class _FakeShopify:
    def __init__(self, order: Order | None, variants=VARIANTS, *, variants_raises=None) -> None:
        self._order = order
        self._variants = variants
        self._variants_raises = variants_raises
        self.get_calls: list[str] = []
        self.variant_reads: list[str] = []

    async def get_order(self, gid: str) -> Order | None:
        self.get_calls.append(gid)
        return self._order if (self._order is not None and self._order.gid == gid) else None

    async def find_order_by_name(self, raw_name: str) -> Order | None:
        return None

    async def find_customer_orders_by_phone(self, phone_e164: str) -> list[Order]:
        return []

    async def get_product_variants(self, product_gid: str) -> list[ProductVariantInfo]:
        self.variant_reads.append(product_gid)
        if self._variants_raises is not None:
            raise self._variants_raises
        return list(self._variants)


async def _eval(
    order: Order | None,
    *,
    variants=VARIANTS,
    variants_raises=None,
    line: int | None = None,
    size: str = "L",
    language: str = "en",
    preferred: str | None = None,
    ingest: InMemoryIngestStore | None = None,
):
    shopify = _FakeShopify(order, variants, variants_raises=variants_raises)
    ingest = ingest or InMemoryIngestStore()
    facts = SizeChangeFacts(GID, line, size)
    outcome = await evaluate_size_change(
        shopify, ingest, WA_ID, facts, language, preferred=preferred
    )
    return outcome, shopify


async def test_a_zeroed_line_is_not_offered() -> None:
    # The order's only line was removed by a committed edit (currentQuantity 0, quantity still 1):
    # live_lines excludes it, so the offer step has no line to change and opens a case -- it must
    # never number or offer a dead line.
    outcome, _ = await _eval(_order(line_items=(_line(quantity=1, current_quantity=0),)))
    assert outcome.buttons is None and outcome.handoff is True
    assert outcome.text == copy_for("size_change_not_possible", "en")


async def test_eligible_builds_two_buttons_and_names_the_change() -> None:
    outcome, shopify = await _eval(_order())
    assert outcome.handoff is False
    assert outcome.buttons is not None and len(outcome.buttons) == 2
    assert outcome.buttons[0] == (
        encode_size_payload(GID, LINE_GID, OLD, NEW),
        copy_for("size_change_confirm_title", "en"),
    )
    assert outcome.buttons[1] == (
        f"order:size:keep:{GID}",
        copy_for("size_change_keep_title", "en"),
    )
    assert "tavas6220" in outcome.text and "Kurta (Black)" in outcome.text
    assert "M" in outcome.text and "L" in outcome.text
    assert shopify.get_calls == [GID]  # the order is re-fetched live


async def test_foreign_order_reveals_nothing_and_never_reads_variants() -> None:
    outcome, shopify = await _eval(_order(phone="+911111111111"))
    assert outcome.text == copy_for("not_found", "en")
    assert outcome.buttons is None and outcome.handoff is False
    assert shopify.variant_reads == []


async def test_fulfilled_order_is_too_late() -> None:
    outcome, _ = await _eval(_order(fulfillment_status="FULFILLED"))
    assert outcome.text == copy_for("size_change_too_late", "en")
    assert outcome.buttons is None and outcome.handoff is False


async def test_cancelled_order() -> None:
    outcome, _ = await _eval(_order(cancelled_at="2026-12-10T00:00:00Z"))
    assert outcome.text == copy_for("already_cancelled", "en")


async def test_unavailable_size_opens_a_case() -> None:
    variants = [_variant(OLD, "M"), _variant(NEW, "L", available=False)]
    outcome, _ = await _eval(_order(), variants=variants)
    assert outcome.text == copy_for("size_change_unavailable", "en").format(new="L")
    assert outcome.handoff is True and outcome.buttons is None


async def test_unknown_size_opens_a_case() -> None:
    outcome, _ = await _eval(_order(), size="ZZ")
    assert outcome.text == copy_for("size_change_unavailable", "en").format(new="ZZ")
    assert outcome.handoff is True


async def test_price_differs_is_not_possible() -> None:
    variants = [_variant(OLD, "M"), _variant(NEW, "L", price="1299.00")]
    outcome, _ = await _eval(_order(), variants=variants)
    assert outcome.text == copy_for("size_change_not_possible", "en")
    assert outcome.handoff is True


async def test_missing_product_gid_is_not_possible() -> None:
    order = _order(line_items=(_line(product_gid=None),))
    outcome, shopify = await _eval(order)
    assert outcome.text == copy_for("size_change_not_possible", "en")
    assert outcome.handoff is True
    assert shopify.variant_reads == []


async def test_same_size() -> None:
    outcome, _ = await _eval(_order(), size="M")
    assert outcome.text == copy_for("size_change_same", "en").format(new="M")
    assert outcome.handoff is False


async def test_prior_ok_edit_blocks_but_an_error_row_does_not() -> None:
    ingest = InMemoryIngestStore()
    await ingest.record_order_action(GID, "size_change_requested", WA_ID, "w1", "ok", None)
    outcome, _ = await _eval(_order(), ingest=ingest)
    assert outcome.text == copy_for("size_change_not_possible", "en")
    assert outcome.handoff is True

    ingest2 = InMemoryIngestStore()
    await ingest2.record_order_action(GID, "size_change_requested", WA_ID, "w1", "error", None)
    outcome2, _ = await _eval(_order(), ingest=ingest2)
    assert outcome2.buttons is not None  # an error row does not block a fresh offer


async def test_multi_line_without_a_line_number_asks_which() -> None:
    second = _line(
        title="Dupatta",
        gid="gid://shopify/LineItem/11",
        variant_gid="gid://shopify/ProductVariant/9",
        product_gid="gid://shopify/Product/9",
    )
    order = _order(line_items=(_line(), second))
    outcome, shopify = await _eval(order)
    assert outcome.buttons is None and outcome.handoff is False
    assert "1." in outcome.text and "2." in outcome.text
    assert shopify.variant_reads == []


async def test_multi_line_with_a_valid_line_offers_that_line() -> None:
    second = _variant_line_order()
    outcome, _ = await _eval(second, line=2)
    assert outcome.buttons is not None
    # the payload carries the SECOND line's gid
    assert outcome.buttons[0][0] == encode_size_payload(GID, "gid://shopify/LineItem/11", OLD, NEW)


def _variant_line_order() -> Order:
    first = _line(
        title="Dupatta",
        gid="gid://shopify/LineItem/99",
        variant_gid="gid://shopify/ProductVariant/9",
        product_gid="gid://shopify/Product/9",
    )
    second = _line(title="Kurta", gid="gid://shopify/LineItem/11")
    return _order(line_items=(first, second))


async def test_out_of_range_line_asks_which() -> None:
    outcome, _ = await _eval(_order(), line=3)
    assert "Which item" in outcome.text or "1." in outcome.text
    assert outcome.buttons is None


async def test_variants_read_failure_opens_a_case() -> None:
    outcome, _ = await _eval(_order(), variants_raises=ShopifyUnavailable("boom"))
    assert outcome.text == copy_for("size_change_failed", "en")
    assert outcome.handoff is True


async def test_prior_edit_lookup_failure_fails_closed() -> None:
    class _BoomIngest(InMemoryIngestStore):
        async def find_order_actions_by_order_gid(self, order_gid, action, limit=100):
            raise RuntimeError("db down")

    outcome, _ = await _eval(_order(), ingest=_BoomIngest())
    assert outcome.text == copy_for("size_change_not_possible", "en")
    assert outcome.handoff is True


async def test_hinglish_copy() -> None:
    outcome, _ = await _eval(_order(), language="hinglish")
    assert outcome.buttons is not None
    assert outcome.text == copy_for("size_change_ask", "hinglish").format(
        order="tavas6220", product="Kurta (Black)", old="M", new="L"
    )


async def test_offer_uses_the_order_locale_language_not_the_default() -> None:
    # Parity with the Confirm tap (_handle_size_confirm uses choose_language(order.customer_locale,
    # default)): the offer must render in the order's own locale, so a customer never gets the offer
    # and the tap reply in two different languages. default_language is only the fallback.
    outcome, _ = await _eval(_order(customer_locale="gu-IN"), language="en")
    assert outcome.buttons is not None
    assert outcome.text == copy_for("size_change_ask", "gu").format(
        order="tavas6220", product="Kurta (Black)", old="M", new="L"
    )


async def test_offer_falls_back_to_default_language_without_a_locale() -> None:
    # No usable order locale -> the passed default_language still governs the offer.
    outcome, _ = await _eval(_order(customer_locale=None), language="hi")
    assert outcome.buttons is not None
    assert outcome.text == copy_for("size_change_ask", "hi").format(
        order="tavas6220", product="Kurta (Black)", old="M", new="L"
    )


@pytest.mark.parametrize(("preferred", "locale"), [("hi", "en-IN"), ("en", "hi-IN")])
async def test_customer_preference_beats_the_order_locale(preferred: str, locale: str) -> None:
    # Parity with dispatch_button (Task 10): the stored preference wins over the order locale.
    outcome, _ = await _eval(_order(customer_locale=locale), language="gu", preferred=preferred)
    assert outcome.buttons is not None
    assert outcome.text == copy_for("size_change_ask", preferred).format(
        order="tavas6220", product="Kurta (Black)", old="M", new="L"
    )


async def test_order_read_failure_degrades_to_a_handoff(monkeypatch) -> None:
    # resolve_by_gid does a LIVE order read; if it raises a ShopifyError the offer step must degrade
    # the same consistent way as the variants read below it -- a handoff reply, logged by type name
    # only -- never crash the turn.
    async def _boom(*_a: object, **_k: object) -> None:
        raise ShopifyUnavailable("boom")

    monkeypatch.setattr("app.core.size_change_flow.resolve_by_gid", _boom)
    outcome, _ = await _eval(_order())
    assert outcome.text == copy_for("size_change_failed", "en")
    assert outcome.handoff is True


async def test_prior_size_edit_helper_matches_started_and_ok_only() -> None:
    ingest = InMemoryIngestStore()
    await ingest.record_order_action(GID, "size_change_requested", WA_ID, "w1", "started", None)
    assert await prior_size_edit(ingest, GID) is True
    other = InMemoryIngestStore()
    await other.record_order_action(GID, "confirm", WA_ID, "w1", "ok", None)
    assert await prior_size_edit(other, GID) is False


async def test_prior_size_edit_sees_a_row_written_by_a_different_actor() -> None:
    # The buyer taps from one phone; the started row was written under the shipping phone (a
    # different actor). Keyed on the order (not the tapper's wa_ids), the guard must still fire.
    ingest = InMemoryIngestStore()
    await ingest.record_order_action(
        GID, "size_change_requested", "+919888888888", "w1", "started", None
    )
    assert await prior_size_edit(ingest, GID) is True


async def test_prior_size_edit_ignores_an_error_row() -> None:
    # A failed (error) attempt must NOT block a genuine retry: only started/ok count.
    ingest = InMemoryIngestStore()
    await ingest.record_order_action(GID, "size_change_requested", WA_ID, "w1", "error", None)
    assert await prior_size_edit(ingest, GID) is False


async def test_prior_size_edit_ignores_other_orders() -> None:
    ingest = InMemoryIngestStore()
    await ingest.record_order_action(
        "gid://shopify/Order/999", "size_change_requested", WA_ID, "w1", "started", None
    )
    assert await prior_size_edit(ingest, GID) is False
