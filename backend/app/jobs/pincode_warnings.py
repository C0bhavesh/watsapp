"""Queue the v2_pincode_warning template for COD orders whose hard pincode flag is still standing.

Only QUEUES (never sends), like the address prompt sweep: the row flows through the existing outbox
drain, so send_mode / allowlist stay enforced in one place. Exactly-once comes from the UNIQUE
``pincode_warning:{gid}`` dedupe key. Every row is re-checked against LIVE Shopify state first
(Critical Rule 3): the order must still be an open, undispatched COD order whose address is still
hard-flagged and whose pincode tag is still on it (a cleared tag means the owner resolved it).

A failure leaves the row due (counted ``retry``). Only a failure of the first ``get_order`` call
(a Shopify outage) STOPS the tick, so an outage costs one failed call per run; a failure after a
good fetch (ownership not confirmed, enqueue error) is specific to that row, so the sweep moves on
and one stuck row never starves the rows behind it. A row due longer than ``_GIVE_UP_AFTER`` that
keeps failing is abandoned (skip reason ``gave_up``), which is final and never stops the tick.
"""

import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Final

from app.channels.v2_templates import V2_PINCODE_WARNING, build_payload, pincode_warning_params
from app.core.language_switch import stored_language
from app.core.order_resolver import resolve_by_gid
from app.core.pincode_check import PINCODE_TAGS, is_hard
from app.core.pincode_payloads import encode_review_payload
from app.core.pincode_sync import check_address
from app.deps import Container
from app.jobs.address_prompts import customer_name_for
from app.shopify.models import Order, ShippingAddress
from app.store.base import DuePincodeWarning, OutboundDraft

logger = logging.getLogger("app.jobs.pincode_warnings")

_KEY_PREFIX: Final = "pincode_warning:"
_BATCH: Final = 25
_GIVE_UP_AFTER: Final = timedelta(hours=24)


async def _eligible(c: Container, order: Order | None) -> tuple[Order, ShippingAddress] | str:
    """The (order, address) to warn about, or the terminal skip reason."""
    if order is None:
        return "order_missing"
    if order.is_cancelled():
        return "cancelled"
    if order.is_dispatched():
        return "dispatched"
    address = order.shipping_address
    if address is None:
        return "no_address"
    if not order.is_cod():
        return "not_cod"
    if not is_hard((await check_address(c.ingest, address)).status):
        return "fixed"
    if not {t.strip().lower() for t in order.tags} & set(PINCODE_TAGS):
        return "tag_removed"
    return order, address


async def _process_row(c: Container, row: DuePincodeWarning, fetched: Order | None) -> str:
    """Handle one due row given its live order; returns "queued" or "skipped". Raises on any
    transient failure (the caller decides retry vs give up), leaving the row due."""
    gid = row.order_gid
    target = await _eligible(c, fetched)
    if isinstance(target, str):
        await c.ingest.finish_pincode_warning(gid, target)
        return "skipped"
    order, address = target
    if await resolve_by_gid(c.shopify, row.phone_e164, gid) is None:
        # The order was just fetched, so None is a swallowed Shopify error or an ownership
        # mismatch: retry (and give up after the window) rather than record a final skip.
        raise RuntimeError("order could not be authorised")
    lang = await stored_language(c.ingest, row.phone_e164) or "en"
    en, hi = pincode_warning_params(customer_name_for(order, address), order.name, address)
    payload = build_payload(V2_PINCODE_WARNING, lang, en, hi, buttons=[encode_review_payload(gid)])
    draft = OutboundDraft(
        dedupe_key=f"{_KEY_PREFIX}{gid}",
        kind="pincode_warning",
        phone_e164=row.phone_e164,
        payload_json=json.dumps(payload),
    )
    await c.ingest.enqueue_outbound(draft)  # None = dedupe conflict = already queued
    await c.ingest.finish_pincode_warning(gid, None)
    return "queued"


async def run_pincode_warnings(c: Container, now: datetime | None = None) -> dict[str, int]:
    """Queue warnings for due rows. ``due`` counts the rows attempted."""
    moment = now or datetime.now(UTC)
    rows = await c.ingest.find_due_pincode_warnings(moment, _BATCH)
    counts = {"queued": 0, "skipped": 0, "retry": 0}
    attempted = 0
    for row in rows:
        attempted += 1
        outage = False
        try:
            try:
                fetched = await c.shopify.get_order(row.order_gid)
            except Exception:
                outage = True
                raise
            counts[await _process_row(c, row, fetched)] += 1
            continue
        except Exception as exc:  # one bad row must never crash the drain
            logger.warning("pincode warning row failed type=%s", type(exc).__name__)
        if row.due_at is not None and moment - row.due_at > _GIVE_UP_AFTER:
            try:
                await c.ingest.finish_pincode_warning(row.order_gid, "gave_up")
                counts["skipped"] += 1
                continue
            except Exception as give_up_exc:
                logger.warning("pincode warning give-up failed type=%s", type(give_up_exc).__name__)
        counts["retry"] += 1
        if outage:
            break  # Shopify is likely down: the rest wait for the next tick
    return {"due": attempted, **counts}
