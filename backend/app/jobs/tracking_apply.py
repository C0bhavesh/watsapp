"""Record a fulfillment's current tracking status and message the customer on the first fresh
arrival at in_city / out_for_delivery / rto (spec 2026-12-18 section 4).

Shared by the hourly sweep and the delivery-confirm sweep. The Shopify webhook cannot import this
(jobs import channels), so it records its own instant status write and shares only the outbox
dedupe key, which is what guarantees one message per fulfillment and kind.

Safety: nothing here touches Shopify state. Sends go through the outbox, so `send_mode`, the
allowlist and the drain's stale guard apply. Logs carry gids and exception type names only."""

import logging
from dataclasses import dataclass
from datetime import datetime

from app.channels.shopify_orders import customer_display_name
from app.channels.shopify_webhook import (
    SWEEP_SEND_TIMEOUT_SECONDS,
    TEMPLATE_NAME_DELAYED,
    TEMPLATE_NAME_OUT_FOR_DELIVERY,
    _enqueue_and_send_fulfillment_notification,
    _v2_or_none,
    order_created_image,
    v2_fulfillment_payload,
)
from app.channels.v2_templates import (
    V2_DELAYED,
    V2_IN_CITY,
    V2_OUT_FOR_DELIVERY,
    V2_RTO,
    awb_for,
    delayed_params,
    in_city_params,
    out_for_delivery_params,
    rto_params,
)
from app.core.notify_guard import KIND_DELAYED, KIND_IN_CITY, KIND_OUT_FOR_DELIVERY, KIND_RTO
from app.core.phone import normalize_phone
from app.core.rto_reason import rto_reason
from app.core.tracking_status import MESSAGE_KIND_FOR_STATUS, derive_status, is_fresh
from app.core.transit_delay import ist_today
from app.deps import Container
from app.shopify.ad2ship import Ad2shipTracking
from app.shopify.models import Fulfillment, Order, status_rank

logger = logging.getLogger("app.jobs.tracking_apply")

# v1 template names only matter for the v1 fallback envelope (out-for-delivery and delayed). The
# in-city and RTO templates exist only as v2, so their payload is never None when sent.
_TEMPLATE_FOR_KIND = {
    KIND_OUT_FOR_DELIVERY: TEMPLATE_NAME_OUT_FOR_DELIVERY,
    KIND_DELAYED: TEMPLATE_NAME_DELAYED,
    KIND_IN_CITY: V2_IN_CITY,
    KIND_RTO: V2_RTO,
}


@dataclass(frozen=True)
class TrackingTarget:
    fulfillment_gid: str
    order_gid: str
    tracking_number: str


@dataclass(frozen=True)
class Applied:
    status: str | None
    notified: str | None


async def _build_payload(
    c: Container,
    kind: str,
    order: Order,
    fulfillment: Fulfillment | None,
    awb: str | None,
    phone: str,
    name: str,
    tracking: Ad2shipTracking | None,
) -> dict[str, object] | None:
    if kind == KIND_RTO:
        scan_text = (tracking.last_scan_remark or tracking.last_scan) if tracking else None
        return await v2_fulfillment_payload(
            c,
            template=V2_RTO,
            phone_e164=phone,
            params=rto_params(name, order.name, rto_reason(scan_text)),
        )
    if awb is None:
        return None
    if kind == KIND_IN_CITY:
        city = order.customer.city if order.customer and order.customer.city else ""
        return await v2_fulfillment_payload(
            c,
            template=V2_IN_CITY,
            phone_e164=phone,
            params=in_city_params(
                name, order.name, city, tracking.expected_date if tracking else None
            ),
            awb=awb,
        )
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


async def send_status_message(
    c: Container,
    target: TrackingTarget,
    kind: str,
    tracking: Ad2shipTracking | None,
    *,
    order: Order | None = None,
) -> bool:
    """Queue + send ONE proactive message. True only when this call created the outbox row."""
    key = f"{kind}:{target.fulfillment_gid}"
    if key in await c.ingest.find_outbound_by_dedupe_keys([key]):
        return False
    if order is None:
        order = await c.ingest.get_mirrored_order(target.order_gid)
    if order is None or order.is_cancelled():
        return False
    to = await c.ingest.get_mapping_phone(target.order_gid) or normalize_phone(order.best_phone())
    if to is None:
        logger.info("tracking message: no deliverable phone for %s", target.order_gid)
        return False
    name = customer_display_name(order)
    fulfillment = next((f for f in order.fulfillments if f.gid == target.fulfillment_gid), None)
    awb = awb_for(target.tracking_number, fulfillment.tracking_url if fulfillment else None)
    payload = await _v2_or_none(
        lambda: _build_payload(c, kind, order, fulfillment, awb, to, name, tracking), kind
    )
    if payload is None and kind in (KIND_IN_CITY, KIND_RTO):
        logger.info("tracking message: %s not built for %s", kind, target.fulfillment_gid)
        return False
    return await _enqueue_and_send_fulfillment_notification(
        c,
        order_gid=target.order_gid,
        dedupe_key=key,
        phone=to,
        template=_TEMPLATE_FOR_KIND[kind],
        body_params=[name, order.name],
        send_timeout=SWEEP_SEND_TIMEOUT_SECONDS,
        payload=payload,
    )


async def apply_tracking_status(
    c: Container,
    target: TrackingTarget,
    tracking: Ad2shipTracking,
    *,
    now: datetime,
) -> Applied:
    order = await c.ingest.get_mirrored_order(target.order_gid)
    delivery_city = order.customer.city if order and order.customer else None
    status = derive_status(tracking, delivery_city)
    if status is None:
        # A status anomaly we refuse to store (e.g. a raw terminal badge with no upstream
        # confirmation): stamp the check so the sweep stops re-polling it hourly, but write no
        # status. Retried after the recheck window.
        await c.ingest.touch_tracking_checked(target.fulfillment_gid, now)
        return Applied(None, None)
    # The status BEFORE this write: the proactive message fires only when THIS call moves the ladder
    # up (owner decision B), so a parcel first recorded silently from a stale scan is never messaged
    # late when a later fresh scan repeats the same status.
    prior = await c.ingest.get_fulfillment_notify_state(target.fulfillment_gid)
    prior_status = prior.shipment_status if prior is not None else None
    stored = await c.ingest.set_fulfillment_shipment_status(
        target.fulfillment_gid,
        status,
        tracking_city=tracking.current_city,
        tracking_hub=tracking.current_hub,
        last_scan=tracking.last_scan_remark or tracking.last_scan,
        expected_date=tracking.expected_date,
        checked_at=now,
    )
    kind = MESSAGE_KIND_FOR_STATUS.get(status)
    if stored != status or kind is None:
        return Applied(stored, None)
    if status_rank(stored) <= status_rank(prior_status):
        # The status did not move up in this call (a repeated scan, or one the webhook already
        # recorded and messaged): record it, message nothing.
        return Applied(stored, None)
    if not is_fresh(tracking.last_scan_on, ist_today(now)):
        return Applied(stored, None)
    sent = await send_status_message(c, target, kind, tracking, order=order)
    return Applied(stored, kind if sent else None)
