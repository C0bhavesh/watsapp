"""Pure delayed-in-transit rule (chat quality improvements, 2026-12-09, part 4).

"Delayed" means the courier has recorded NO movement for N days, measured from ad2ship's last
scan date. No scan date means no evidence, so no message (production transit: p50 3.4 days, p90
6.3, so the ship date alone would flag healthy shipments)."""

from datetime import date, datetime, timedelta, timezone
from typing import Final

IN_TRANSIT_STATES: Final = frozenset({"in_transit", "picked_up"})
# Courier scan dates are Indian local dates.
_IST: Final = timezone(timedelta(hours=5, minutes=30))


def ist_today(now: datetime) -> date:
    return now.astimezone(_IST).date()


def is_delayed_in_transit(
    status: str, last_scan_on: date | None, today: date, days: int
) -> bool:
    if status not in IN_TRANSIT_STATES or last_scan_on is None:
        return False
    return (today - last_scan_on).days >= days
