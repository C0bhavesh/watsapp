from datetime import date

from app.core.notify_guard import KIND_IN_CITY, KIND_OUT_FOR_DELIVERY, KIND_RTO
from app.core.tracking_status import MESSAGE_KIND_FOR_STATUS, derive_status, is_fresh
from tests.tracking_helpers import tracking

TODAY = date(2026, 12, 18)


def test_in_transit_in_the_delivery_city_is_in_city() -> None:
    t = tracking("in_transit", city="Surat Hub")
    assert derive_status(t, "Surat") == "in_city"


def test_in_transit_elsewhere_stays_in_transit() -> None:
    assert derive_status(tracking("in_transit", city="Mumbai"), "Surat") == "in_transit"
    assert derive_status(tracking("in_transit", city=None), "Surat") == "in_transit"
    assert derive_status(tracking("in_transit", city="Surat"), None) == "in_transit"


def test_picked_up_is_never_in_city() -> None:
    assert derive_status(tracking("picked_up", city="Surat"), "Surat") == "picked_up"


def test_other_statuses_pass_through_the_shared_normaliser() -> None:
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
