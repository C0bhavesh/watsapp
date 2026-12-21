"""Pincode flag sweep: check unchecked orders against the directory, tag, alert the owner.

Every order is re-fetched live from Shopify first (Critical Rule 3). The recorded check is the LAST
write of ``check_order``, so any raise before it (Shopify outage, failed owner alert) leaves the
row unchecked and the next tick retries; tag writes and the alert claim are idempotent.

One bad row never blocks the sweep: a per-row failure is logged by exception type only, retried on
the next tick, and abandoned (status ``gave_up``) once the order is older than ``_GIVE_UP_AFTER``.
"""

import logging
from datetime import UTC, datetime, timedelta
from typing import Final, NamedTuple

from app.admin.controls import AdminControls, load_controls
from app.channels.whatsapp_config import WhatsAppConfig, load_whatsapp_config
from app.core.order_resolver import resolve_by_gid
from app.core.pincode_alerts import alert_owner_text, pincode_alert_text
from app.core.pincode_sync import apply_pincode_tags, check_address
from app.deps import Container

logger = logging.getLogger("app.jobs.pincode_check")

PINCODE_WARNING_DELAY: Final = timedelta(hours=2, minutes=10)
SKIPPED: Final = "skipped"
_BATCH: Final = 25
_WINDOW: Final = timedelta(hours=48)
_GIVE_UP_AFTER: Final = timedelta(hours=6)


class CheckOutcome(NamedTuple):
    status: str
    order_name: str | None  # set once the order was live-fetched and actually checked, else None


async def _skip(c: Container, gid: str, now: datetime) -> CheckOutcome:
    await c.ingest.record_pincode_check(gid, SKIPPED, now, None)
    return CheckOutcome(SKIPPED, None)


async def _alert_owner(
    c: Container, cfg: WhatsAppConfig | None, controls: AdminControls, text: str
) -> str:
    if cfg is None:
        return "suppressed"
    return await alert_owner_text(c, cfg, controls, text)


async def check_order(c: Container, gid: str, now: datetime, *, warn: bool, alert: bool) -> str:
    """Check one order; returns the PincodeStatus or SKIPPED. Raises on a transient failure."""
    return (await check_order_detail(c, gid, now, warn=warn, alert=alert)).status


async def check_order_detail(
    c: Container, gid: str, now: datetime, *, warn: bool, alert: bool
) -> CheckOutcome:
    """``check_order`` plus the live order name (for the one-time backfill's owner summary)."""
    order = await c.shopify.get_order(gid)  # a ShopifyError must propagate so the row retries
    if order is None or order.is_cancelled() or order.is_dispatched():
        return await _skip(c, gid, now)
    address = order.shipping_address
    if address is None:
        return await _skip(c, gid, now)
    phone = await c.ingest.get_mapping_phone(gid)
    if not phone:
        return await _skip(c, gid, now)
    auth = await resolve_by_gid(c.shopify, phone, gid)
    if auth is None:
        # The order was just fetched, so None is a swallowed Shopify error or an ownership
        # mismatch: retry (and give up after the window) rather than record a final skip.
        raise RuntimeError("order could not be authorised")

    result = await check_address(c.ingest, address)
    await apply_pincode_tags(c.shopify, auth, result)
    if result.status != "ok":
        cfg = await load_whatsapp_config(c.config) if alert else None
        controls = await load_controls(c.config)
        if await c.ingest.claim_pincode_alert(gid, now) and alert:
            text = pincode_alert_text(order.name, result, address.zip or "")
            try:
                outcome = await _alert_owner(c, cfg, controls, text)
            except Exception:  # never leave the claim held on any send error: release, re-raise
                await c.ingest.release_pincode_alert(gid)
                raise
            if outcome == "failed":
                await c.ingest.release_pincode_alert(gid)
                raise RuntimeError("owner alert failed")
    due = now + PINCODE_WARNING_DELAY if warn and order.is_cod() else None
    await c.ingest.record_pincode_check(gid, result.status, now, due)
    return CheckOutcome(result.status, order.name)


async def run_pincode_sweep(c: Container, now: datetime | None = None) -> dict[str, int]:
    """Check up to a batch of unchecked orders. ``due`` counts the rows attempted.

    After the first row that ends in a transient failure (counted ``retry``) the sweep stops: the
    remaining rows are neither attempted nor counted, so an outage costs one failed call per tick
    instead of a full batch. A give-up (recorded ``gave_up``) is final and does not stop the sweep.
    """
    moment = now or datetime.now(UTC)
    rows = await c.ingest.find_unchecked_pincode(moment - _WINDOW, None, _BATCH)
    counts = {"ok": 0, "flagged": 0, "skipped": 0, "retry": 0}
    attempted = 0
    for row in rows:
        attempted += 1
        try:
            status = await check_order(c, row.order_gid, moment, warn=True, alert=True)
            counts["skipped" if status == SKIPPED else "ok" if status == "ok" else "flagged"] += 1
        except Exception as exc:  # one bad row must never stop the rest of the sweep
            logger.warning("pincode check row failed type=%s", type(exc).__name__)
            if moment - row.created_at > _GIVE_UP_AFTER:
                try:
                    await c.ingest.record_pincode_check(row.order_gid, "gave_up", moment, None)
                    counts["skipped"] += 1
                    continue
                except Exception as give_up_exc:
                    logger.warning("pincode give-up failed type=%s", type(give_up_exc).__name__)
            counts["retry"] += 1
            break  # a transient failure (likely an outage): the rest wait for the next tick
    return {"due": attempted, **counts}
