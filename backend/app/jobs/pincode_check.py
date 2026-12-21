"""Pincode flag sweep: check unchecked orders against the directory, tag, alert the owner.

Every order is re-fetched live from Shopify first (Critical Rule 3). The recorded check is the LAST
write of ``check_order``, so any raise before it (Shopify outage, failed owner alert) leaves the
row unchecked and the next tick retries; tag writes and the alert claim are idempotent.

One bad row never blocks the sweep: a per-row failure is logged by exception type only, retried on
the next tick, and abandoned (status ``gave_up``) once the order is older than ``_GIVE_UP_AFTER``.
"""

import logging
from datetime import UTC, datetime, timedelta
from typing import Final

from app.admin.controls import load_controls
from app.channels.whatsapp_config import load_whatsapp_config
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


async def _skip(c: Container, gid: str, now: datetime) -> str:
    await c.ingest.record_pincode_check(gid, SKIPPED, now, None)
    return SKIPPED


async def _alert_owner(c: Container, text: str) -> str:
    cfg = await load_whatsapp_config(c.config)
    if cfg is None:
        return "suppressed"
    controls = await load_controls(c.config)
    return await alert_owner_text(c, cfg, controls, text)


async def check_order(c: Container, gid: str, now: datetime, *, warn: bool, alert: bool) -> str:
    """Check one order; returns the PincodeStatus or SKIPPED. Raises on a transient failure."""
    order = await c.shopify.get_order(gid)  # a ShopifyError must propagate so the row retries
    if (
        order is None
        or order.is_cancelled()
        or order.is_dispatched()
        or order.shipping_address is None
    ):
        return await _skip(c, gid, now)
    phone = await c.ingest.get_mapping_phone(gid)
    if not phone:
        return await _skip(c, gid, now)
    auth = await resolve_by_gid(c.shopify, phone, gid)
    if auth is None:
        return await _skip(c, gid, now)

    address = order.shipping_address
    result = await check_address(c.ingest, address)
    await apply_pincode_tags(c.shopify, auth, result)
    if result.status != "ok" and await c.ingest.claim_pincode_alert(gid, now) and alert:
        text = pincode_alert_text(order.name, result, address.zip or "")
        if await _alert_owner(c, text) == "failed":
            await c.ingest.release_pincode_alert(gid)
            raise RuntimeError("owner alert failed")
    due = now + PINCODE_WARNING_DELAY if warn and order.is_cod() else None
    await c.ingest.record_pincode_check(gid, result.status, now, due)
    return result.status


async def run_pincode_sweep(c: Container, now: datetime | None = None) -> dict[str, int]:
    moment = now or datetime.now(UTC)
    rows = await c.ingest.find_unchecked_pincode(moment - _WINDOW, None, _BATCH)
    counts = {"ok": 0, "flagged": 0, "skipped": 0, "retry": 0}
    for row in rows:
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
    return {"due": len(rows), **counts}
