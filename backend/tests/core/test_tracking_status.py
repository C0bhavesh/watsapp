from datetime import date

from app.core.notify_guard import KIND_IN_CITY, KIND_OUT_FOR_DELIVERY, KIND_RTO
from app.core.tracking_status import MESSAGE_KIND_FOR_STATUS, derive_status, is_fresh
from tests.tracking_helpers import tracking

TODAY = date(2026, 12, 18)


def test_in_transit_in_the_delivery_city_is_in_city() -> None:
    t = tracking("in_transit", city="Mumbai")
    assert derive_status(t, "Mumbai") == "in_city"


def test_surat_bound_parcel_never_promotes_to_in_city() -> None:
    # Surat is the fixed origin (owner, 2026-12-20): a scan in a Surat-bound parcel's own city is
    # the origin scan, not an arrival, so it must stay in_transit (aliases/case/punctuation too).
    for scan_city in ("Surat Hub", "Surat City", "SURAT.", "surat"):
        assert derive_status(tracking("in_transit", city=scan_city), "Surat") == "in_transit"


def test_in_transit_elsewhere_stays_in_transit() -> None:
    assert derive_status(tracking("in_transit", city="Delhi"), "Mumbai") == "in_transit"
    assert derive_status(tracking("in_transit", city=None), "Mumbai") == "in_transit"
    assert derive_status(tracking("in_transit", city="Mumbai"), None) == "in_transit"


def test_picked_up_is_never_in_city() -> None:
    assert derive_status(tracking("picked_up", city="Mumbai"), "Mumbai") == "picked_up"


def test_surat_bound_terminal_statuses_pass_through_unchanged() -> None:
    assert derive_status(tracking("out_for_delivery", city="Surat"), "Surat") == "out_for_delivery"
    assert derive_status(tracking("rto_in_transit"), "Surat") == "rto"
    assert derive_status(tracking("delivered"), "Surat") == "delivered"


def test_freshness_window_is_today_or_yesterday_in_ist() -> None:
    assert is_fresh(date(2026, 12, 18), TODAY)
    assert is_fresh(date(2026, 12, 17), TODAY)
    assert not is_fresh(date(2026, 12, 16), TODAY)
    assert not is_fresh(None, TODAY)


def test_message_kind_table() -> None:
    assert MESSAGE_KIND_FOR_STATUS == {
        "in_city": KIND_IN_CITY,
        "out_for_delivery": KIND_OUT_FOR_DELIVERY,
        "rto": KIND_RTO,
    }
