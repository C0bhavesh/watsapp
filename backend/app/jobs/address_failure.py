"""Courier address-failure signal: tag the order ``address-failed`` and alert the owner once.

Called by the tracking sweep when the courier's last scan reads as an address problem. The alert
claim makes it once-only; any raise between the claim and the final outcome releases the claim and
re-raises (the sweep wrapper logs the type and moves on), so the next sweep retries. A
"suppressed" alert (owner unset, send mode, no WhatsApp config) is final and keeps the claim.
The order is re-fetched live (Critical Rule 3); no customer message and no other mutation.
"""

import logging
from datetime import datetime

from app.admin.controls import load_controls
from app.channels.whatsapp_config import load_whatsapp_config
from app.core.order_resolver import resolve_by_gid
from app.core.pincode_alerts import address_failed_alert_text, alert_owner_text
from app.core.pincode_check import ADDRESS_FAILED_TAG
from app.deps import Container

logger = logging.getLogger("app.jobs.address_failure")


async def _tag(c: Container, gid: str, tags: tuple[str, ...]) -> None:
    """Best effort: a tag failure is logged by type only and never stops the alert."""
    if ADDRESS_FAILED_TAG in tags:
        return
    try:
        phone = await c.ingest.get_mapping_phone(gid)
        auth = await resolve_by_gid(c.shopify, phone, gid) if phone else None
        if auth is not None:
            await c.shopify.add_tags(auth, [ADDRESS_FAILED_TAG])
    except Exception as exc:  # noqa: BLE001 - the owner alert must still go out
        logger.warning("address-failed tag failed type=%s", type(exc).__name__)


async def flag_address_failure(c: Container, order_gid: str, now: datetime) -> bool:
    """Tag and alert once per order. True when handled (or suppressed); False when already
    claimed or the alert failed (claim released, the next sweep retries). Raises, with the claim
    released, when the order cannot be fetched."""
    cfg = await load_whatsapp_config(c.config)
    controls = await load_controls(c.config)
    if not await c.ingest.claim_address_failed_alert(order_gid, now):
        return False
    try:
        order = await c.shopify.get_order(order_gid)
        if order is None:
            raise RuntimeError("order could not be fetched")
        await _tag(c, order_gid, order.tags)
        if cfg is None:
            return True
        text = address_failed_alert_text(order.name)
        outcome = await alert_owner_text(c, cfg, controls, text)
    except Exception:  # never leak the claim on any error between claim and outcome
        await c.ingest.release_address_failed_alert(order_gid)
        raise
    if outcome == "failed":
        await c.ingest.release_address_failed_alert(order_gid)
        return False
    return True
