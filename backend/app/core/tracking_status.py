"""Pure status derivation and freshness rule for the tracking sweep.

Spec 2026-12-18 sections 3-5.
"""

from datetime import date
from typing import Final

from app.core.city_match import cities_match
from app.core.delivery_outcome import normalized_shipment_status
from app.core.notify_guard import KIND_IN_CITY, KIND_OUT_FOR_DELIVERY, KIND_RTO
from app.shopify.ad2ship import Ad2shipTracking

MESSAGE_KIND_FOR_STATUS: Final = {
    "in_city": KIND_IN_CITY,
    "out_for_delivery": KIND_OUT_FOR_DELIVERY,
    "rto": KIND_RTO,
}
# ad2ship gives the last scan as a DATE, so "under 48 hours" is: scanned today or yesterday (IST).
_MAX_SCAN_AGE_DAYS: Final = 1
# Every parcel ships from Surat, Gujarat (owner, 2026-12-20), so a Surat-bound parcel's own-city
# scan is the origin scan, not an arrival -- never the "In your city" trigger.
ORIGIN_CITY: Final = "Surat"


def derive_status(t: Ad2shipTracking, delivery_city: str | None) -> str | None:
    """The status to store for this snapshot, or None when it must not be written (a raw terminal
    badge without upstream confirmation). `in_transit` becomes `in_city` only when the courier's
    scan city matches the delivery city AND that city is not the origin (a Surat-bound parcel's
    own-city scan is the origin scan); `picked_up` never does (that too is the origin scan)."""
    status = normalized_shipment_status(t)
    if (
        status == "in_transit"
        and cities_match(t.current_city, delivery_city)
        and not cities_match(delivery_city, ORIGIN_CITY)
    ):
        return "in_city"
    return status


def is_fresh(scan_on: date | None, today: date) -> bool:
    return scan_on is not None and (today - scan_on).days <= _MAX_SCAN_AGE_DAYS
