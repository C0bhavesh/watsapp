"""Hourly tracking sweep (spec 2026-12-18): polls ad2ship for every shipped, not-yet-final parcel,
records its current status on the forward-only ladder and sends the in-city, out-for-delivery and
RTO messages on first fresh arrival, plus the delayed message when no courier scan for N days.

Replaces proactive_shipping. No owner switch: `send_mode`, the allowlist and the drain's stale
guard still apply to every send (they go through the outbox). Delivered parcels are recorded and
never messaged here (the delivery-confirm flow owns that message). Nothing touches Shopify state.
One row's failure never aborts the run. Logs carry gids and exception type names only."""

import asyncio
import logging
import time
import traceback
from datetime import UTC, datetime, timedelta
from typing import Any

from app.admin.controls import load_controls
from app.core.notify_guard import KIND_DELAYED
from app.core.rto_reason import is_address_failure
from app.core.transit_delay import is_delayed_in_transit, ist_today
from app.deps import Container
from app.jobs.address_failure import flag_address_failure
from app.jobs.tracking_apply import TrackingTarget, apply_tracking_status, send_status_message
from app.shopify.ad2ship import fetch_tracking
from app.shopify.models import TERMINAL_SHIPMENT_STATES
from app.store.base import TransitCandidate

logger = logging.getLogger("app.jobs.tracking_sweep")

# 100-500 parcels in flight: 8 parallel fetches (4 s cap each) finish a full pass well inside the
# time budget; rows not reached stay oldest-checked and go first next hour.
_BATCH_LIMIT = 500
_CONCURRENCY = 8
_TIME_BUDGET_SECONDS = 120.0
# Shipments older than this are left alone (p95 transit is 8 days).
_LOOKBACK = timedelta(days=15)
# Re-check at most every 50 minutes, so a late hourly cron tick never skips a parcel.
_RECHECK_AFTER = timedelta(minutes=50)

_COUNT_KEY = {
    "fulfillment_in_city": "in_city",
    "fulfillment_out_for_delivery": "out_for_delivery",
    "fulfillment_rto": "rto",
}


def _log_row_failure(fulfillment_gid: str, exc: BaseException) -> None:
    frames = traceback.extract_tb(exc.__traceback__)
    location = f"{frames[-1].filename}:{frames[-1].lineno}" if frames else "unknown"
    logger.error(
        "tracking sweep: row failed gid=%s type=%s at=%s",
        fulfillment_gid,
        type(exc).__name__,
        location,
    )


async def _check_one(
    c: Container, cand: TransitCandidate, now: datetime, delayed_days: int
) -> dict[str, int]:
    tracking = await fetch_tracking(c.http, cand.tracking_number)
    if tracking is None:
        # Stamp the check so this unreadable row is not re-fetched every hour (it would otherwise
        # sort NULLS FIRST and starve real parcels); it is retried after the recheck window.
        await c.ingest.touch_tracking_checked(cand.fulfillment_gid, now)
        return {"unreadable": 1}
    if is_address_failure(tracking.last_scan_remark or tracking.last_scan):
        try:
            await flag_address_failure(c, cand.order_gid, now)
        except Exception as exc:  # noqa: BLE001 - the address signal never fails the row
            logger.warning("address failure flag failed type=%s", type(exc).__name__)
    target = TrackingTarget(cand.fulfillment_gid, cand.order_gid, cand.tracking_number)
    applied = await apply_tracking_status(c, target, tracking, now=now)
    counts: dict[str, int] = {}
    if applied.notified is not None:
        counts[_COUNT_KEY[applied.notified]] = 1
    if applied.status in TERMINAL_SHIPMENT_STATES:
        counts["settled"] = 1
    elif is_delayed_in_transit(
        tracking.status, tracking.last_scan_on, ist_today(now), delayed_days
    ) and await send_status_message(c, target, KIND_DELAYED, tracking):
        counts["delayed"] = 1
    return counts


async def run_tracking_sweep(c: Container) -> dict[str, Any]:
    controls = await load_controls(c.config)
    now = datetime.now(UTC)
    candidates = await c.ingest.find_transit_candidates(
        shipped_after=now - _LOOKBACK,
        checked_before=now - _RECHECK_AFTER,
        limit=_BATCH_LIMIT,
    )
    totals = {
        "in_city": 0,
        "out_for_delivery": 0,
        "rto": 0,
        "delayed": 0,
        "settled": 0,
        "unreadable": 0,
        "errors": 0,
        "skipped": 0,
    }
    deadline = time.monotonic() + _TIME_BUDGET_SECONDS
    gate = asyncio.Semaphore(_CONCURRENCY)

    async def worker(cand: TransitCandidate) -> None:
        async with gate:
            if time.monotonic() >= deadline:
                totals["skipped"] += 1
                return
            try:
                counts = await _check_one(c, cand, now, controls.delayed_transit_days)
                for key, n in counts.items():
                    totals[key] += n
            except Exception as exc:  # noqa: BLE001 - one row never fails the run (see reconcile)
                totals["errors"] += 1
                _log_row_failure(cand.fulfillment_gid, exc)

    await asyncio.gather(*(worker(cand) for cand in candidates))
    return {"checked": len(candidates), **totals}
