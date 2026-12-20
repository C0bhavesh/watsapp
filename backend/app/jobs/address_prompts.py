"""Queue the v2_address ("Confirm Delivery Address") template for orders whose due time passed.

Only QUEUES (never sends), like the reminder sweep: the row flows through the existing outbox
drain, so send_mode / allowlist / the stale guard stay enforced in one place. Exactly-once comes
from the UNIQUE ``address_prompt:{gid}`` dedupe key (two overlapping runs enqueue one row).
Every row is re-checked against LIVE Shopify state first (Critical Rule 3).
"""

import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Final

from app.channels.v2_templates import V2_ADDRESS, address_params, build_payload
from app.core.address_payloads import encode_correct_payload
from app.core.language_switch import stored_language
from app.deps import Container
from app.shopify.errors import ShopifyError
from app.shopify.models import Order, ShippingAddress
from app.store.base import OutboundDraft

logger = logging.getLogger("app.jobs.address_prompts")

ADDRESS_PROMPT_DELAY: Final = timedelta(minutes=10)
_KEY_PREFIX: Final = "address_prompt:"
_BATCH: Final = 25


def _customer_name(order: Order, address: ShippingAddress) -> str:
    if order.customer and order.customer.first_name:
        return order.customer.first_name
    return address.first_name or ""


def _eligible(order: Order | None, phone: str | None) -> tuple[Order, ShippingAddress, str] | str:
    """The (order, address, phone) to prompt, or the terminal skip reason."""
    if order is None:
        return "order_missing"
    if order.is_cancelled():
        return "cancelled"
    if order.is_dispatched():
        return "dispatched"
    if order.shipping_address is None:
        return "no_address"
    if not phone:
        return "no_phone"
    return order, order.shipping_address, phone


async def run_address_prompts(c: Container, now: datetime | None = None) -> dict[str, int]:
    moment = now or datetime.now(UTC)
    due = await c.ingest.find_due_address_prompts(moment, _BATCH)
    queued = skipped = retry = 0
    for row in due:
        try:
            order = await c.shopify.get_order(row.order_gid)
        except ShopifyError as exc:
            logger.warning("address prompt order read failed type=%s", type(exc).__name__)
            retry += 1
            continue
        target = _eligible(order, row.phone_e164)
        if isinstance(target, str):
            await c.ingest.finish_address_prompt(row.order_gid, target)
            skipped += 1
            continue
        order, address, phone = target
        lang = await stored_language(c.ingest, phone) or "en"
        en, hi = address_params(_customer_name(order, address), order.name, address)
        payload = build_payload(
            V2_ADDRESS, lang, en, hi, buttons=[encode_correct_payload(row.order_gid)]
        )
        draft = OutboundDraft(
            dedupe_key=f"{_KEY_PREFIX}{row.order_gid}",
            kind="address_prompt",
            phone_e164=phone,
            payload_json=json.dumps(payload),
        )
        try:
            await c.ingest.enqueue_outbound(draft)  # None = dedupe conflict = already queued
        except Exception as exc:
            logger.warning("address prompt enqueue failed type=%s", type(exc).__name__)
            retry += 1
            continue
        await c.ingest.finish_address_prompt(row.order_gid, None)
        queued += 1
    return {"due": len(due), "queued": queued, "skipped": skipped, "retry": retry}
