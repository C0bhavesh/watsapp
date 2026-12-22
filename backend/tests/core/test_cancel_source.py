from app.core.cancel_source import (
    CANCEL_NOTE_MARKER,
    cancel_note_line,
    cancel_notes_for,
    extract_cancel_note,
)
from app.shopify.models import AuthorizedOrder, Order
from app.store.base import OrderActionEntry

PHONE = "+918861661613"


def _auth(
    gid: str,
    name: str,
    cancelled: bool,
    *,
    note: str | None = None,
    cancel_reason: str | None = None,
) -> AuthorizedOrder:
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
        note=note,
        cancel_reason=cancel_reason,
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


# ----------------------------------------------- admin-written customer-facing cancellation reason


def test_admin_cancel_note_is_relayed_as_quoted_data() -> None:
    note = "Order detail\n" + cancel_note_line("Item went out of stock, sorry for the trouble!")
    notes = cancel_notes_for(
        [_auth("g1", "tavas6026", True, note=note, cancel_reason="INVENTORY")], []
    )
    assert notes is not None
    assert "tavas6026" in notes
    # the admin's text is surfaced, delimited/quoted as data for the model to relay
    assert "Item went out of stock, sorry for the trouble!" in notes
    assert '"' in notes


def test_admin_note_takes_priority_over_a_customer_tap() -> None:
    note = cancel_note_line("We could not verify your delivery address.")
    notes = cancel_notes_for(
        [_auth("g1", "tavas6026", True, note=note, cancel_reason="OTHER")], [_tap("g1")]
    )
    assert notes is not None
    assert "could not verify your delivery address" in notes


def test_sensitive_cancel_reason_enum_is_never_leaked() -> None:
    # FRAUD must never be relayed as the word "fraud"; without an admin note it maps to a neutral
    # phrase, and the raw enum is never shown.
    notes = cancel_notes_for([_auth("g1", "tavas6026", True, cancel_reason="FRAUD")], [])
    assert notes is not None
    assert "fraud" not in notes.lower()
    assert "FRAUD" not in notes


def test_mapped_cancel_reason_phrase_used_when_no_note_or_tap() -> None:
    notes = cancel_notes_for([_auth("g1", "tavas6026", True, cancel_reason="INVENTORY")], [])
    assert notes is not None
    assert "not recorded" not in notes
    assert "INVENTORY" not in notes


def test_admin_note_is_length_capped() -> None:
    long_text = "x" * 5000
    note = cancel_note_line(long_text)
    notes = cancel_notes_for([_auth("g1", "tavas6026", True, note=note)], [])
    assert notes is not None
    # the relayed note never carries the full 5000-char run (bounded; admin data is not trusted raw)
    assert "x" * 301 not in notes
    assert "x" * 300 in notes


def test_cancel_note_for_another_order_is_not_surfaced() -> None:
    # The ownership gate upstream only ever passes the sender's OWN orders here; a note stored on an
    # order that is NOT in the list can never appear. Only g1 (owned, cancelled) is passed.
    owned = _auth("g1", "tavas6026", True, note=cancel_note_line("owned reason"))
    notes = cancel_notes_for([owned], [])
    assert notes is not None
    assert "owned reason" in notes
    # an order the customer does not own is simply absent from the input, so nothing leaks
    assert "tavas9999" not in notes


# --------------------------------------------------------------------------- extract_cancel_note


def test_extract_cancel_note_reads_the_marked_line() -> None:
    note = "Some staff note\n" + CANCEL_NOTE_MARKER + " out of stock"
    assert extract_cancel_note(note) == "out of stock"


def test_extract_cancel_note_none_when_absent_or_empty() -> None:
    assert extract_cancel_note(None) is None
    assert extract_cancel_note("just a normal staff note") is None
    assert extract_cancel_note(CANCEL_NOTE_MARKER + "   ") is None
