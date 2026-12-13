from app.core.cancel_source import cancel_notes_for
from app.shopify.models import AuthorizedOrder, Order
from app.store.base import OrderActionEntry

PHONE = "+918861661613"


def _auth(gid: str, name: str, cancelled: bool) -> AuthorizedOrder:
    order = Order(
        gid=gid,
        name=name,
        email=None,
        phone=PHONE,
        shipping_phone=None,
        billing_phone=None,
        financial_status="PENDING",
        fulfillment_status=None,
        cancelled_at="2026-12-06T16:41:00Z" if cancelled else None,
        tags=(),
        payment_gateway_names=("cash_on_delivery",),
        total=None,
        customer_locale=None,
    )
    return AuthorizedOrder(order=order, verified_phone=PHONE)


def _tap(gid: str, created_at: str | None = "2026-12-06T16:41:00+00:00") -> OrderActionEntry:
    return OrderActionEntry(
        order_gid=gid, action="cancel_requested", result="ok", created_at=created_at
    )


def test_customer_button_cancel_is_reported_with_the_date() -> None:
    notes = cancel_notes_for([_auth("g1", "tavas6026", True)], [_tap("g1")])
    assert notes is not None
    assert "tavas6026" in notes
    assert "own request" in notes
    assert "06 Dec 2026" in notes


def test_cancel_date_is_shown_in_ist_not_utc() -> None:
    # 20:00 UTC on 6 Dec is already 01:30 on 7 Dec in India.
    notes = cancel_notes_for(
        [_auth("g1", "tavas6026", True)], [_tap("g1", "2026-12-06T20:00:00+00:00")]
    )
    assert notes is not None
    assert "07 Dec 2026" in notes


def test_naive_timestamp_is_treated_as_utc() -> None:
    notes = cancel_notes_for([_auth("g1", "tavas6026", True)], [_tap("g1", "2026-12-06T20:00:00")])
    assert notes is not None
    assert "07 Dec 2026" in notes


def test_cancelled_order_with_no_record_says_reason_not_recorded() -> None:
    notes = cancel_notes_for([_auth("g1", "tavas6026", True)], [])
    assert notes is not None
    assert "not recorded" in notes
    assert "own request" not in notes


def test_active_order_gets_no_note() -> None:
    assert cancel_notes_for([_auth("g1", "tavas1111", False)], [_tap("g1")]) is None


def test_tap_for_another_order_is_not_attributed() -> None:
    notes = cancel_notes_for([_auth("g1", "tavas6026", True)], [_tap("g2")])
    assert notes is not None
    assert "own request" not in notes


def test_failed_tap_is_not_a_source() -> None:
    failed = OrderActionEntry(
        order_gid="g1", action="cancel_requested", result="error", created_at=None
    )
    notes = cancel_notes_for([_auth("g1", "tavas6026", True)], [failed])
    assert notes is not None
    assert "own request" not in notes


def test_missing_timestamp_omits_the_date_without_error() -> None:
    notes = cancel_notes_for([_auth("g1", "tavas6026", True)], [_tap("g1", None)])
    assert notes is not None
    assert "own request" in notes
