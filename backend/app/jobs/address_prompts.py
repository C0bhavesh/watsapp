"""Queue the v2_address ("Confirm Delivery Address") template for orders whose due time passed.

Only QUEUES (never sends), like the reminder sweep: the row flows through the existing outbox
drain, so send_mode / allowlist stay enforced in one place (the stale-template guard is NOT
applied to this kind: the live re-check below is what keeps a prompt from going out for a
cancelled or dispatched order). Exactly-once comes from the UNIQUE ``address_prompt:{gid}``
dedupe key (two overlapping runs enqueue one row). Every row is re-checked against LIVE Shopify
state first (Critical Rule 3).

One bad row never blocks the sweep: any per-row failure is logged by exception type, left due for
the next tick, and abandoned (skip reason ``gave_up``) once it has been due longer than
``_GIVE_UP_AFTER`` so a poisoned row cannot sit at the head of the queue forever.
"""

import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Final

from app.channels.v2_templates import V2_ADDRESS, address_params, build_payload
from app.core.address_payloads import encode_correct_payload
from app.core.language_switch import stored_language
from app.deps import Container
from app.shopify.models import Order, ShippingAddress
from app.store.base import DueAddressPrompt, OutboundDraft

logger = logging.getLogger("app.jobs.address_prompts")

ADDRESS_PROMPT_DELAY: Final = timedelta(minutes=10)
_KEY_PREFIX: Final = "address_prompt:"
_BATCH: Final = 25
_GIVE_UP_AFTER: Final = timedelta(hours=24)


def customer_name_for(order: Order, address: ShippingAddress) -> str:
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


async def _process_row(c: Container, row: DueAddressPrompt) -> str:
    """Handle one due row; returns "queued" or "skipped". Raises on any failure (the caller
    decides retry vs give up), leaving the row due."""
    order = await c.shopify.get_order(row.order_gid)
    target = _eligible(order, row.phone_e164)
    if isinstance(target, str):
        await c.ingest.finish_address_prompt(row.order_gid, target)
        return "skipped"
    order, address, phone = target
    lang = await stored_language(c.ingest, phone) or "en"
    en, hi = address_params(customer_name_for(order, address), order.name, address)
    payload = build_payload(
        V2_ADDRESS, lang, en, hi, buttons=[encode_correct_payload(row.order_gid)]
    )
    draft = OutboundDraft(
        dedupe_key=f"{_KEY_PREFIX}{row.order_gid}",
        kind="address_prompt",
        phone_e164=phone,
        payload_json=json.dumps(payload),
    )
    await c.ingest.enqueue_outbound(draft)  # None = dedupe conflict = already queued
    await c.ingest.finish_address_prompt(row.order_gid, None)
    return "queued"


async def run_address_prompts(c: Container, now: datetime | None = None) -> dict[str, int]:
    moment = now or datetime.now(UTC)
    due = await c.ingest.find_due_address_prompts(moment, _BATCH)
    counts = {"queued": 0, "skipped": 0, "retry": 0}
    for row in due:
        try:
            counts[await _process_row(c, row)] += 1
        except Exception as exc:  # one bad row must never stop the rest of the sweep
            logger.warning("address prompt row failed type=%s", type(exc).__name__)
            if row.due_at is not None and moment - row.due_at > _GIVE_UP_AFTER:
                try:
                    await c.ingest.finish_address_prompt(row.order_gid, "gave_up")
                    counts["skipped"] += 1
                    continue
                except Exception as give_up_exc:
                    logger.warning(
                        "address prompt give-up failed type=%s", type(give_up_exc).__name__
                    )
            counts["retry"] += 1
    return {"due": len(due), **counts}
