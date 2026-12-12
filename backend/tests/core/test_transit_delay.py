from datetime import UTC, date, datetime

import pytest

from app.core.transit_delay import is_delayed_in_transit, ist_today

TODAY = date(2026, 12, 9)


@pytest.mark.parametrize(
    ("status", "last_scan_on", "days", "expected"),
    [
        ("in_transit", date(2026, 12, 6), 3, True),
        ("in_transit", date(2026, 12, 7), 3, False),
        ("picked_up", date(2026, 12, 1), 3, True),
        ("in_transit", None, 3, False),
        ("out_for_delivery", date(2026, 12, 1), 3, False),
        ("pickup_scheduled", date(2026, 12, 1), 3, False),
        ("undelivered", date(2026, 12, 1), 3, False),
        ("delivered", date(2026, 12, 1), 3, False),
        ("rto", date(2026, 12, 1), 3, False),
        ("in_transit", date(2026, 12, 4), 5, True),
        ("in_transit", date(2026, 12, 5), 5, False),
    ],
)
def test_is_delayed_in_transit(
    status: str, last_scan_on: date | None, days: int, expected: bool
) -> None:
    assert is_delayed_in_transit(status, last_scan_on, TODAY, days) is expected


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        (datetime(2026, 12, 9, 18, 29, tzinfo=UTC), date(2026, 12, 9)),
        (datetime(2026, 12, 9, 18, 31, tzinfo=UTC), date(2026, 12, 10)),
    ],
)
def test_ist_today(now: datetime, expected: date) -> None:
    assert ist_today(now) == expected
