import pytest

from app.shopify.models import (
    AuthorizedOrder,
    Customer,
    Fulfillment,
    FulfillmentEvent,
    Money,
    Order,
    is_zero_amount,
    normalize_order_name,
    order_confirmation_amount,
    parse_amount,
)


def make_order(**overrides) -> Order:
    base = dict(
        gid="gid://shopify/Order/1",
        name="tavas3733",
        email="c@example.com",
        phone=None,
        shipping_phone=None,
        billing_phone=None,
        financial_status="PENDING",
        fulfillment_status="UNFULFILLED",
        cancelled_at=None,
        tags=(),
        payment_gateway_names=(),
        total=Money("949.0", "INR"),
        customer_locale="en",
    )
    base.update(overrides)
    return Order(**base)  # type: ignore[arg-type]


def test_best_phone_chain_order_first() -> None:
    o = make_order(phone="+911", shipping_phone="+912", billing_phone="+913")
    assert o.best_phone() == "+911"


def test_best_phone_falls_back_shipping_then_billing() -> None:
    assert make_order(shipping_phone="+912", billing_phone="+913").best_phone() == "+912"
    assert make_order(billing_phone="+913").best_phone() == "+913"
    assert make_order().best_phone() is None


def test_is_cod_via_gateway_and_tag() -> None:
    assert make_order(payment_gateway_names=("Cash on Delivery (COD)",)).is_cod()
    assert make_order(tags=("COD", "Shopflo")).is_cod()
    assert not make_order(payment_gateway_names=("Razorpay",), tags=("online",)).is_cod()


def test_is_cod_by_gateway_trusts_only_the_gateway_not_the_tag() -> None:
    # The cancel-mutation gate uses this gateway-only check: only Shopify's own payment_gateway_
    # names count, never an app-writable "cod" tag (security review, 2026-08-22).
    assert make_order(payment_gateway_names=("Cash on Delivery (COD)",)).is_cod_by_gateway()
    assert not make_order(payment_gateway_names=(), tags=("COD", "Shopflo")).is_cod_by_gateway()
    assert not make_order(payment_gateway_names=("Razorpay",), tags=("online",)).is_cod_by_gateway()


def test_order_total_outstanding_defaults_to_none() -> None:
    assert make_order().total_outstanding is None


def test_cash_due_amount_uses_outstanding_when_present() -> None:
    # Partial-COD: a ₹99 advance paid online on a ₹1,049 order leaves ₹950 due on delivery.
    o = make_order(total=Money("1049.00", "INR"), total_outstanding="950.00")
    assert o.cash_due_amount() == "950.00"


def test_cash_due_amount_falls_back_to_total_when_outstanding_missing() -> None:
    o = make_order(total=Money("1049.00", "INR"), total_outstanding=None)
    assert o.cash_due_amount() == "1049.00"


def test_cash_due_amount_falls_back_to_total_when_outstanding_unparseable() -> None:
    o = make_order(total=Money("1049.00", "INR"), total_outstanding="not-a-number")
    assert o.cash_due_amount() == "1049.00"


def test_cash_due_amount_fully_unpaid_cod_equals_total() -> None:
    # A fully-unpaid COD order reports total_outstanding == total_price -> unchanged figure.
    o = make_order(total=Money("1049.00", "INR"), total_outstanding="1049.00")
    assert o.cash_due_amount() == "1049.00"


def test_cash_due_amount_empty_when_no_amounts_known() -> None:
    o = make_order(total=None, total_outstanding=None)
    assert o.cash_due_amount() == ""


def test_cash_due_amount_rejects_nan_outstanding() -> None:
    # A NaN outstanding figure must never surface as a "pay" amount; fall back to the total.
    o = make_order(total=Money("1049.00", "INR"), total_outstanding="NaN")
    assert o.cash_due_amount() == "1049.00"


def test_cash_due_amount_rejects_negative_outstanding() -> None:
    o = make_order(total=Money("1049.00", "INR"), total_outstanding="-5.00")
    assert o.cash_due_amount() == "1049.00"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("950.00", "950.00"),  # valid
        ("0.00", "0.00"),  # a zero balance stays as-is (owner decision pending)
        ("  950.00  ", "950.00"),  # surrounding whitespace tolerated, returned trimmed
        ("NaN", None),
        ("Infinity", None),
        ("-Infinity", None),
        ("-5.00", None),  # negative rejected
        ("", None),  # empty
        ("   ", None),  # whitespace-only
        (None, None),
        ("not-a-number", None),  # garbage
        ("1,049", None),  # comma is not a valid Decimal
    ],
)
def test_parse_amount(raw: str | None, expected: str | None) -> None:
    assert parse_amount(raw) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("0", True),
        ("0.00", True),
        ("  0.00  ", True),  # surrounding whitespace tolerated
        ("-0.00", True),  # negative zero is still zero
        ("950.00", False),
        ("0.01", False),
        (None, False),
        ("", False),
        ("not-a-number", False),
        ("NaN", False),  # non-finite is not a zero amount
        ("Infinity", False),
    ],
)
def test_is_zero_amount(raw: str | None, expected: bool) -> None:
    assert is_zero_amount(raw) is expected


def test_cash_due_amount_zero_outstanding_reports_zero_figure() -> None:
    # cash_due_amount reports the FIGURE (here the ₹0 balance); whether that ₹0 should read as
    # "already paid" vs "keep ₹0 ready" is the payment_line's call, not this method's.
    o = make_order(total=Money("1049.00", "INR"), total_outstanding="0.00")
    assert o.cash_due_amount() == "0.00"


# ---------------------------------------------------------------------------
# cod_balance_due(): the admin Amount-line "due on delivery" predicate. Unlike cash_due_amount()
# (which always reports a figure), this returns the outstanding ONLY when it is a distinct balance
# worth surfacing alongside the total, else None (keep the plain "Amount: <total>" display).
# ---------------------------------------------------------------------------
def test_cod_balance_due_partial_cod_returns_outstanding() -> None:
    # ₹99 advance on a ₹1,049 COD order -> ₹950 due on delivery, shown alongside the total.
    o = make_order(
        payment_gateway_names=("Cash on Delivery (COD)",),
        total=Money("1049.00", "INR"),
        total_outstanding="950.00",
    )
    assert o.cod_balance_due() == "950.00"


def test_cod_balance_due_fully_unpaid_cod_is_none() -> None:
    # outstanding == total -> no extra information, keep the plain total.
    o = make_order(
        payment_gateway_names=("Cash on Delivery (COD)",),
        total=Money("1049.00", "INR"),
        total_outstanding="1049.00",
    )
    assert o.cod_balance_due() is None


def test_cod_balance_due_fully_unpaid_cod_different_format_is_none() -> None:
    # "1049" vs "1049.00" are the same amount -> compared as Decimals, still None.
    o = make_order(
        payment_gateway_names=("Cash on Delivery (COD)",),
        total=Money("1049.00", "INR"),
        total_outstanding="1049",
    )
    assert o.cod_balance_due() is None


def test_cod_balance_due_prepaid_is_none() -> None:
    o = make_order(
        payment_gateway_names=("Razorpay",),
        total=Money("1049.00", "INR"),
        total_outstanding="950.00",
    )
    assert o.cod_balance_due() is None


def test_cod_balance_due_cod_null_outstanding_is_none() -> None:
    o = make_order(
        payment_gateway_names=("Cash on Delivery (COD)",),
        total=Money("1049.00", "INR"),
        total_outstanding=None,
    )
    assert o.cod_balance_due() is None


def test_cod_balance_due_cod_unparseable_outstanding_is_none() -> None:
    for bad in ("not-a-number", "NaN", "-5.00"):
        o = make_order(
            payment_gateway_names=("Cash on Delivery (COD)",),
            total=Money("1049.00", "INR"),
            total_outstanding=bad,
        )
        assert o.cod_balance_due() is None


def test_cod_balance_due_cod_zero_outstanding_is_none() -> None:
    o = make_order(
        payment_gateway_names=("Cash on Delivery (COD)",),
        total=Money("1049.00", "INR"),
        total_outstanding="0.00",
    )
    assert o.cod_balance_due() is None


def test_cod_balance_due_cod_no_total_is_none() -> None:
    o = make_order(
        payment_gateway_names=("Cash on Delivery (COD)",),
        total=None,
        total_outstanding="950.00",
    )
    assert o.cod_balance_due() is None


# order_confirmation_amount(): the ONE rule shared by the order_created push
# (channels.shopify_webhook) and the Q17 recompute-at-send reminder (jobs.reminders).
def test_order_confirmation_amount_cod_partial_shows_outstanding() -> None:
    # Partial-COD: ₹99 advance paid online on a ₹1,049 order -> show the ₹950 balance.
    assert order_confirmation_amount("1049.00", "950.00", is_cod_by_gateway=True) == "950.00"


def test_order_confirmation_amount_cod_zero_outstanding_shows_total() -> None:
    # Fully prepaid yet COD-charged: a zero balance is treated as non-COD-due -> full total.
    assert order_confirmation_amount("1049.00", "0.00", is_cod_by_gateway=True) == "1049.00"


def test_order_confirmation_amount_cod_missing_or_unparseable_shows_total() -> None:
    assert order_confirmation_amount("1049.00", None, is_cod_by_gateway=True) == "1049.00"
    assert order_confirmation_amount("1049.00", "NaN", is_cod_by_gateway=True) == "1049.00"
    assert order_confirmation_amount("1049.00", "-5.00", is_cod_by_gateway=True) == "1049.00"


def test_order_confirmation_amount_prepaid_shows_total_ignoring_outstanding() -> None:
    # A prepaid order never shows an outstanding figure, even if one happens to be present.
    assert order_confirmation_amount("1049.00", "950.00", is_cod_by_gateway=False) == "1049.00"


def test_is_cancelled() -> None:
    assert make_order(cancelled_at="2026-07-28T00:00:00Z").is_cancelled()
    assert not make_order().is_cancelled()


def test_authorized_order_accepts_matching_order_phone() -> None:
    o = make_order(phone="+919999999999")
    auth = AuthorizedOrder(order=o, verified_phone="+919999999999")
    assert auth.verified_phone == "+919999999999"


def test_authorized_order_accepts_matching_shipping_phone() -> None:
    o = make_order(shipping_phone="+918888888888")
    assert AuthorizedOrder(order=o, verified_phone="+918888888888").order is o


def test_authorized_order_accepts_matching_billing_phone() -> None:
    o = make_order(billing_phone="+917777777777")
    assert AuthorizedOrder(order=o, verified_phone="+917777777777").order is o


def test_authorized_order_rejects_non_matching_phone() -> None:
    o = make_order(phone="+919999999999")
    with pytest.raises(ValueError):
        AuthorizedOrder(order=o, verified_phone="+910000000000")


def test_authorized_order_rejects_empty_verified_phone() -> None:
    o = make_order(phone="+919999999999")
    with pytest.raises(ValueError):
        AuthorizedOrder(order=o, verified_phone="")


def test_authorized_order_accepts_same_number_in_different_formats() -> None:
    # The ownership check must be source-independent: the mirror stores phones E.164-normalized
    # while live Shopify supplies them raw (customer free-text). Two representations of the SAME
    # number must be treated as the same number, whichever OrderSource answered.
    o = make_order(phone="9876543210")  # raw, as live Shopify might return it
    assert AuthorizedOrder(order=o, verified_phone="+919876543210").order is o
    o2 = make_order(phone="+919876543210")  # E.164, as the mirror stores it
    assert AuthorizedOrder(order=o2, verified_phone="09876543210").order is o2
    assert AuthorizedOrder(order=o2, verified_phone="9876543210").order is o2


def test_authorized_order_still_rejects_a_genuinely_different_number() -> None:
    o = make_order(phone="+919876543210")
    with pytest.raises(ValueError):
        AuthorizedOrder(order=o, verified_phone="+919000000000")


def test_authorized_order_rejects_when_both_sides_are_unparseable() -> None:
    # normalize_phone returns None for junk; two None values must NOT be treated as a match
    # (that would authorize an order against an unverifiable number).
    o = make_order(phone="junk")
    with pytest.raises(ValueError):
        AuthorizedOrder(order=o, verified_phone="also-junk")


def test_normalize_order_name_variants() -> None:
    assert normalize_order_name("tavas3733") == "tavas3733"
    assert normalize_order_name("#tavas3733") == "tavas3733"
    assert normalize_order_name("3733") == "tavas3733"
    assert normalize_order_name("#3733") == "tavas3733"
    assert normalize_order_name("  TAVAS3733 ") == "tavas3733"


def test_order_customer_defaults_to_none() -> None:
    assert make_order().customer is None


def test_order_accepts_a_customer() -> None:
    cust = Customer(
        gid="gid://shopify/Customer/1",
        first_name="Suman",
        last_name="Bayala",
        email="c@example.com",
        phone="+919999999999",
        address_line1="12 MG Road",
        address_line2=None,
        city="Bengaluru",
        state="Karnataka",
        postal_code="560001",
        country="India",
    )
    order = make_order(customer=cust)
    assert order.customer is cust
    assert order.customer.city == "Bengaluru"


def test_order_fulfillments_default_to_empty_tuple() -> None:
    assert make_order().fulfillments == ()


def test_order_accepts_fulfillments() -> None:
    f = Fulfillment(
        gid="gid://shopify/Fulfillment/1",
        status="SUCCESS",
        tracking_company="Delhivery",
        tracking_number="AWB123",
        tracking_url="https://track.example/AWB123",
        created_at="2026-08-14T00:00:00+00:00",
    )
    order = make_order(fulfillments=(f,))
    assert order.fulfillments == (f,)
    assert order.fulfillments[0].tracking_number == "AWB123"


def test_fulfillment_tracking_fields_default_to_none() -> None:
    f = Fulfillment(
        gid="gid://shopify/Fulfillment/2",
        status=None,
        tracking_company=None,
        tracking_number=None,
        tracking_url=None,
    )
    assert f.created_at is None
    assert f.tracking_number is None
    # delivered_at is None for the common case: a fulfillment that is not yet delivered.
    assert f.delivered_at is None


def test_fulfillment_carries_delivered_at() -> None:
    # Shopify's Fulfillment.deliveredAt (Admin GraphQL) -- the date a shipment was actually
    # delivered. Stored alongside the existing tracking data; parsed only from the live GraphQL
    # path (the REST webhook payload carries no delivery-date field).
    f = Fulfillment(
        gid="gid://shopify/Fulfillment/3",
        status="SUCCESS",
        tracking_company="Delhivery",
        tracking_number="AWB123",
        tracking_url="https://track.example/AWB123",
        delivered_at="2026-08-14T09:00:00+00:00",
    )
    assert f.delivered_at == "2026-08-14T09:00:00+00:00"


def test_fulfillment_carries_display_status_and_events() -> None:
    # displayStatus + the events timeline (Admin GraphQL, live-read path only): the RTO-aware
    # "genuinely delivered?" rule reads these to distinguish a real delivery from an attempted /
    # returned shipment. Both round-trip verbatim (raw Shopify enum + raw ISO-8601 timestamps).
    f = Fulfillment(
        gid="gid://shopify/Fulfillment/4",
        status="SUCCESS",
        tracking_company=None,
        tracking_number=None,
        tracking_url=None,
        display_status="DELIVERED",
        events=(FulfillmentEvent("DELIVERED", "2026-08-29T08:45:37Z"),),
    )
    assert f.display_status == "DELIVERED"
    assert f.events == (FulfillmentEvent("DELIVERED", "2026-08-29T08:45:37Z"),)
    assert f.events[0].status == "DELIVERED"
    assert f.events[0].happened_at == "2026-08-29T08:45:37Z"


def test_fulfillment_new_fields_default_for_old_style_construction() -> None:
    # Backward compatibility: an existing call site that never passes the new fields still
    # constructs, with display_status / events / shipment_status all at their defaults.
    f = Fulfillment(
        gid="gid://shopify/Fulfillment/5",
        status=None,
        tracking_company=None,
        tracking_number=None,
        tracking_url=None,
    )
    assert f.display_status is None
    assert f.events == ()
    assert f.shipment_status is None
