"""Pincode flag sweep: check unchecked orders against the directory, tag, alert the owner.

Every order is re-fetched live from Shopify first (Critical Rule 3); the tags and the address both
come from the authorised (second) fetch, so they describe one order snapshot. The recorded check is
the LAST write of ``check_order``: any raise before it leaves the row unchecked and the next tick
retries; tag writes and the alert claim are idempotent.

The owner alert never gates the customer warning: a failed or raising alert releases its claim, is
logged by exception type only and reported as ``alert_failed``, and the check (with the COD
warning due time) is still recorded. A failed owner alert is therefore NOT retried (accepted).

An empty directory (status ``unknown``) is no evidence: nothing is tagged, alerted or recorded,
so the order is checked once the directory is loaded.

Stop rules per tick: the first ``get_order`` of a row raising a transport/auth/token error
(``OUTAGE_ERRORS``) is treated as an outage (counted ``retry``) and stops the tick WITHOUT any
give-up; a failed owner alert stops it too (the failure would hit every row and burn the time
budget). Any other failure is specific to one row (a GraphQL error or unparseable response for
that order, ownership not confirmed, a tag or store error): it is counted ``retry`` and the sweep
moves on; such a row is abandoned (status ``gave_up``) only once the order is older than
``_GIVE_UP_AFTER``, so one broken order can never stall every tick.
"""

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import Final, NamedTuple

from app.admin.controls import load_controls
from app.channels.whatsapp_config import load_whatsapp_config
from app.core.order_resolver import resolve_by_gid
from app.core.pincode_alerts import alert_owner_text, pincode_alert_text
from app.core.pincode_check import UNKNOWN
from app.core.pincode_sync import apply_pincode_tags, check_address
from app.deps import Container
from app.shopify.errors import (
    ShopifyAuthError,
    ShopifyThrottled,
    ShopifyUnavailable,
    TokenGrantError,
)
from app.store.base import UncheckedPincode

logger = logging.getLogger("app.jobs.pincode_check")

PINCODE_WARNING_DELAY: Final = timedelta(hours=2, minutes=10)
CHECK_WINDOW: Final = timedelta(hours=48)  # the sweep's window; the backfill takes older orders
SKIPPED: Final = "skipped"
_BATCH: Final = 25
_GIVE_UP_AFTER: Final = timedelta(hours=6)
# Errors from a live fetch that say "Shopify is unreachable for everyone", never "this order is
# broken": network/HTTP failures, the cost throttle, a rejected token and a failed token grant.
OUTAGE_ERRORS: Final = (ShopifyUnavailable, ShopifyThrottled, ShopifyAuthError, TokenGrantError)


class CheckOutcome(NamedTuple):
    status: str
    order_name: str | None  # set once the order was live-fetched and actually checked, else None
    alert_failed: bool = False


class OrderFetchError(Exception):
    """The row's first live ``get_order`` hit an outage error: never a reason to give up."""


def _now_mono() -> float:
    return asyncio.get_running_loop().time()


async def _skip(c: Container, gid: str, now: datetime) -> CheckOutcome:
    await c.ingest.record_pincode_check(gid, SKIPPED, now, None)
    return CheckOutcome(SKIPPED, None)


async def _alert_once(c: Container, gid: str, now: datetime, text: str, *, alert: bool) -> bool:
    """Claim and send the owner alert; True when it failed. Never raises for the send: a failed
    outcome or ANY exception after the claim releases the claim. ``alert=False`` (the backfill)
    keeps the claim and sends nothing."""
    if not await c.ingest.claim_pincode_alert(gid, now) or not alert:
        return False
    try:
        cfg = await load_whatsapp_config(c.config)
        if cfg is None:
            return False
        outcome = await alert_owner_text(c, cfg, await load_controls(c.config), text)
    except Exception as exc:
        logger.warning("pincode owner alert failed type=%s", type(exc).__name__)
        outcome = "failed"
    if outcome != "failed":
        return False
    try:
        await c.ingest.release_pincode_alert(gid)
    except Exception as exc:
        logger.warning("pincode alert release failed type=%s", type(exc).__name__)
    return True


async def check_order(c: Container, gid: str, now: datetime, *, warn: bool, alert: bool) -> str:
    """Check one order; returns the PincodeStatus, SKIPPED or UNKNOWN. Raises on a transient
    failure."""
    return (await check_order_detail(c, gid, now, warn=warn, alert=alert)).status


async def check_order_detail(
    c: Container, gid: str, now: datetime, *, warn: bool, alert: bool
) -> CheckOutcome:
    """``check_order`` plus the live order name (for the backfill's owner summary) and whether the
    owner alert failed. Raises ``OrderFetchError`` when the first live fetch hits an outage error;
    any other error from it propagates as a row-specific failure."""
    try:
        first = await c.shopify.get_order(gid)
    except OUTAGE_ERRORS as exc:
        raise OrderFetchError(type(exc).__name__) from exc
    if first is None or first.is_cancelled() or first.is_dispatched():
        return await _skip(c, gid, now)
    if first.shipping_address is None:
        return await _skip(c, gid, now)
    phone = await c.ingest.get_mapping_phone(gid)
    if not phone:
        return await _skip(c, gid, now)
    auth = await resolve_by_gid(c.shopify, phone, gid)
    if auth is None:
        # The order was just fetched, so None is a swallowed Shopify error or an ownership
        # mismatch: retry (and give up after the window) rather than record a final skip.
        raise RuntimeError("order could not be authorised")
    order = auth.order  # tags and address from the same authorised snapshot
    address = order.shipping_address
    if address is None or order.is_cancelled() or order.is_dispatched():
        return await _skip(c, gid, now)

    result = await check_address(c.ingest, address)
    if result.status == UNKNOWN:
        return CheckOutcome(UNKNOWN, None)
    await apply_pincode_tags(c.shopify, auth, result)
    alert_failed = False
    if result.status != "ok":
        text = pincode_alert_text(order.name, result, address.zip or "")
        alert_failed = await _alert_once(c, gid, now, text, alert=alert)
    due = now + PINCODE_WARNING_DELAY if warn and order.is_cod() else None
    await c.ingest.record_pincode_check(gid, result.status, now, due)
    return CheckOutcome(result.status, order.name, alert_failed)


async def _give_up_or_retry(c: Container, row: UncheckedPincode, moment: datetime) -> str:
    """The count bucket for a row-specific failure: ``skipped`` once abandoned, else ``retry``."""
    if moment - row.created_at <= _GIVE_UP_AFTER:
        return "retry"
    try:
        await c.ingest.record_pincode_check(row.order_gid, "gave_up", moment, None)
    except Exception as exc:
        logger.warning("pincode give-up failed type=%s", type(exc).__name__)
        return "retry"
    return "skipped"


def _bucket(status: str) -> str:
    return "skipped" if status == SKIPPED else "ok" if status == "ok" else "flagged"


async def run_pincode_sweep(
    c: Container, now: datetime | None = None, *, deadline: float | None = None
) -> dict[str, int]:
    """Check up to a batch of unchecked orders. ``due`` counts the rows attempted.

    ``deadline`` is an event-loop clock value (``loop.time()``): it is checked before each row and
    once it passes the loop stops, leaving the remaining rows for the next tick, so this sweep
    cannot starve the queued sends of the drain that runs it.

    With an empty directory no row is attempted: ``unknown`` counts the rows left waiting for it.
    """
    moment = now or datetime.now(UTC)
    rows = await c.ingest.find_unchecked_pincode(moment - CHECK_WINDOW, None, _BATCH)
    counts = {"ok": 0, "flagged": 0, "skipped": 0, "retry": 0, "alert_failed": 0, "unknown": 0}
    if rows and not await c.ingest.pincode_directory_loaded():
        logger.warning("pincode directory is empty; %d orders left unchecked", len(rows))
        counts["unknown"] = len(rows)
        return {"due": 0, **counts}
    attempted = 0
    for row in rows:
        if deadline is not None and _now_mono() >= deadline:
            break
        attempted += 1
        try:
            outcome = await check_order_detail(c, row.order_gid, moment, warn=True, alert=True)
        except OrderFetchError as exc:
            logger.warning("pincode check fetch failed type=%s; tick stopped", exc)
            counts["retry"] += 1
            break  # likely an outage: the rest wait for the next tick, nothing is given up
        except Exception as exc:  # specific to this row: never stops the rest of the sweep
            logger.warning("pincode check row failed type=%s", type(exc).__name__)
            counts[await _give_up_or_retry(c, row, moment)] += 1
            continue
        if outcome.status == UNKNOWN:
            counts["unknown"] += 1
            break  # the directory went empty mid-sweep: every remaining row would be the same
        counts[_bucket(outcome.status)] += 1
        if outcome.alert_failed:
            counts["alert_failed"] += 1
            break  # an owner-alert failure would hit every row: protect the time budget
    return {"due": attempted, **counts}
