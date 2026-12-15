"""Proactive shipping sweep (chat quality improvements, 2026-12-09, part 4).

Repeated "where is my order / kab milega" chats were half of all customer messages. This job
re-checks shipped, not-yet-delivered fulfillments on the ad2ship tracking page and sends, at most
once per fulfillment each: ``order_out_for_delivery`` when the courier has it out for delivery,
and ``order_delayed_in_transit`` when it is in transit with no courier scan for N days (owner
control ``delayed_transit_days``). Delivered/RTO shipments are recorded and never messaged.

Safety: off unless the owner switch ``proactive_shipping`` is on (both templates must be approved
first). Sends go through the outbox (dedupe key per fulfillment and kind), so ``send_mode`` and the
allowlist apply unchanged and the drain's stale guard re-checks the order. One row's failure never
aborts the batch. Nothing here touches Shopify state. Logs carry gids and exception type names.
"""

import logging
import traceback
from datetime import UTC, datetime, timedelta
from typing import Any

from app.admin.controls import load_controls
from app.channels.shopify_orders import customer_display_name
from app.channels.shopify_webhook import (
    SWEEP_SEND_TIMEOUT_SECONDS,
    TEMPLATE_NAME_DELAYED,
    TEMPLATE_NAME_OUT_FOR_DELIVERY,
    _enqueue_and_send_fulfillment_notification,
    _templates_v2_enabled,
    _v2_or_none,
    order_created_image,
    v2_fulfillment_payload,
)
from app.channels.v2_templates import (
    V2_DELAYED,
    V2_OUT_FOR_DELIVERY,
    awb_for,
    delayed_params,
    out_for_delivery_params,
)
from app.core.delivery_outcome import normalized_shipment_status
from app.core.notify_guard import KIND_DELAYED, KIND_OUT_FOR_DELIVERY
from app.core.phone import normalize_phone
from app.core.transit_delay import is_delayed_in_transit, ist_today
from app.deps import Container
from app.shopify.ad2ship import fetch_tracking
from app.shopify.models import Order
from app.store.base import TransitCandidate

logger = logging.getLogger("app.jobs.proactive_shipping")

# 25 rows x (4 s ad2ship + 4 s send) worst case stays well inside the 300 s function limit.
_BATCH_LIMIT = 25
# Shipments older than this are left alone (p95 transit is 8 days).
_LOOKBACK = timedelta(days=15)
# A fulfillment is re-checked at most every 6 hours.
_RECHECK_AFTER = timedelta(hours=6)


def _log_row_failure(fulfillment_gid: str, exc: BaseException) -> None:
    frames = traceback.extract_tb(exc.__traceback__)
    location = f"{frames[-1].filename}:{frames[-1].lineno}" if frames else "unknown"
    logger.error(
        "proactive shipping: row failed gid=%s type=%s at=%s",
        fulfillment_gid,
        type(exc).__name__,
        location,
    )


async def _notify(c: Container, cand: TransitCandidate, kind: str, template: str) -> bool:
    """Queue + send one proactive message for this fulfillment. False when nothing was queued."""
    order = await c.ingest.get_mirrored_order(cand.order_gid)
    if order is None or order.is_cancelled():
        return False
    to = await c.ingest.get_mapping_phone(cand.order_gid) or normalize_phone(order.best_phone())
    if to is None:
        logger.info("proactive shipping: no deliverable phone for %s", cand.order_gid)
        return False
    name = customer_display_name(order)
    return await _enqueue_and_send_fulfillment_notification(
        c,
        order_gid=cand.order_gid,
        dedupe_key=f"{kind}:{cand.fulfillment_gid}",
        phone=to,
        template=template,
        body_params=[name, order.name],
        send_timeout=SWEEP_SEND_TIMEOUT_SECONDS,
        payload=await _v2_or_none(lambda: _v2_payload(c, cand, kind, order, to, name), kind),
    )


async def _v2_payload(
    c: Container, cand: TransitCandidate, kind: str, order: Order, phone: str, name: str
) -> dict[str, object] | None:
    """The v2 payload for this notification, or None to send the v1 template (switch off, or no
    AWB to put in the tracking button). A build error (e.g. a corrupt amount) is turned into
    None by the caller's _v2_or_none."""
    if not await _templates_v2_enabled(c):
        return None
    fulfillment = next((f for f in order.fulfillments if f.gid == cand.fulfillment_gid), None)
    awb = awb_for(cand.tracking_number, fulfillment.tracking_url if fulfillment else None)
    if awb is None:
        return None
    if kind == KIND_OUT_FOR_DELIVERY:
        return await v2_fulfillment_payload(
            c,
            template=V2_OUT_FOR_DELIVERY,
            phone_e164=phone,
            params=out_for_delivery_params(
                name,
                order.name,
                order.is_cod_by_gateway(),
                order.total.amount if order.total else "",
            ),
            awb=awb,
            header_image=True,
            image_url=await order_created_image(c, order.gid),
        )
    courier = (fulfillment.tracking_company if fulfillment else None) or ""
    return await v2_fulfillment_payload(
        c,
        template=V2_DELAYED,
        phone_e164=phone,
        params=delayed_params(name, order.name, courier),
        awb=awb,
    )


async def run_proactive_shipping(c: Container) -> dict[str, Any]:
    controls = await load_controls(c.config)
    if controls.proactive_shipping != "on":
        return {"checked": 0, "reason": "proactive_shipping off"}
    now = datetime.now(UTC)
    days = controls.delayed_transit_days
    # No lower ship-age bound: out-for-delivery is triggered by status change, so a freshly shipped
    # fulfillment must still be a candidate. The delay window (`days`) is applied only in the
    # delayed decision below (is_delayed_in_transit), not to candidate selection.
    candidates = await c.ingest.find_transit_candidates(
        shipped_after=now - _LOOKBACK,
        checked_before=now - _RECHECK_AFTER,
        limit=_BATCH_LIMIT,
    )
    today = ist_today(now)
    out_for_delivery = delayed = settled = unreadable = errors = 0
    for cand in candidates:
        try:
            tracking = await fetch_tracking(c.http, cand.tracking_number)
            if tracking is None:
                unreadable += 1
                continue
            normalized = normalized_shipment_status(tracking)
            if normalized is not None:
                await c.ingest.set_fulfillment_shipment_status(
                    cand.fulfillment_gid,
                    normalized,
                    tracking_city=tracking.current_city,
                    tracking_hub=tracking.current_hub,
                    last_scan=tracking.last_scan_remark or tracking.last_scan,
                    expected_date=tracking.expected_date,
                    checked_at=now,
                )
            if tracking.is_terminal():
                settled += 1
            elif tracking.status == "out_for_delivery":
                if await _notify(c, cand, KIND_OUT_FOR_DELIVERY, TEMPLATE_NAME_OUT_FOR_DELIVERY):
                    out_for_delivery += 1
            elif is_delayed_in_transit(tracking.status, tracking.last_scan_on, today, days):
                if await _notify(c, cand, KIND_DELAYED, TEMPLATE_NAME_DELAYED):
                    delayed += 1
        except Exception as exc:  # noqa: BLE001 - one row never fails the run (see reconcile)
            errors += 1
            _log_row_failure(cand.fulfillment_gid, exc)
    return {
        "checked": len(candidates),
        "out_for_delivery": out_for_delivery,
        "delayed": delayed,
        "settled": settled,
        "unreadable": unreadable,
        "errors": errors,
    }
