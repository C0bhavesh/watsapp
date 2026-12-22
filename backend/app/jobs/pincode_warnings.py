"""Queue the v2_pincode_warning template for COD orders whose hard pincode flag is still standing.

Only QUEUES (never sends), like the address prompt sweep: the row flows through the existing outbox
drain, so send_mode / allowlist stay enforced in one place. Exactly-once comes from the UNIQUE
``pincode_warning:{gid}`` dedupe key. Every row is re-checked against LIVE Shopify state first
(Critical Rule 3): the order must still be an open, undispatched COD order whose address is still
hard-flagged, whose pincode tag is still on it (a cleared tag means the owner resolved it) and
that is not already under review (``pincode-review`` tag).

A failure leaves the row due (counted ``retry``). A transport/auth/token error (``OUTAGE_ERRORS``)
from the first ``get_order`` call is a Shopify outage: it STOPS the tick and never gives any row
up, so an outage costs one failed call per run. Every other failure (a GraphQL error or an
unparseable response for that order, ownership not confirmed, enqueue error) is specific to that
row, so the sweep moves on and one stuck row never starves the rows behind it. Only such a
row-specific failure, on a row due longer than ``_GIVE_UP_AFTER``, is abandoned (skip reason
``gave_up``).

An empty directory (status ``unknown``) is no evidence: nothing is queued or finished, the rows
stay due (counted ``unknown``) until the directory is loaded.
"""

import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Final

from app.channels.v2_templates import V2_PINCODE_WARNING, build_payload, pincode_warning_params
from app.core.language_switch import stored_language
from app.core.order_resolver import resolve_by_gid
from app.core.pincode_check import PINCODE_HARD_TAGS, PINCODE_REVIEW_TAG, UNKNOWN, is_hard
from app.core.pincode_payloads import encode_review_payload
from app.core.pincode_sync import check_address
from app.deps import Container
from app.jobs.address_prompts import customer_name_for
from app.jobs.pincode_check import OUTAGE_ERRORS
from app.shopify.models import Order, ShippingAddress
from app.store.base import DuePincodeWarning, OutboundDraft

logger = logging.getLogger("app.jobs.pincode_warnings")

_KEY_PREFIX: Final = "pincode_warning:"
_BATCH: Final = 25
_GIVE_UP_AFTER: Final = timedelta(hours=24)


def _now_mono() -> float:
    return asyncio.get_running_loop().time()


async def _eligible(c: Container, order: Order | None) -> tuple[Order, ShippingAddress] | str:
    """The (order, address) to warn about, ``UNKNOWN`` (empty directory: leave the row due), or
    the terminal skip reason."""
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
    status = (await check_address(c.ingest, address)).status
    if status == UNKNOWN:
        return UNKNOWN
    if not is_hard(status):
        return "fixed"
    tags = {t.strip().lower() for t in order.tags}
    if not tags & set(PINCODE_HARD_TAGS):
        return "tag_removed"
    if PINCODE_REVIEW_TAG in tags:
        return "in_review"
    return order, address


async def _process_row(c: Container, row: DuePincodeWarning, fetched: Order | None) -> str:
    """Handle one due row given its live order; returns "queued", "skipped" or "unknown". Raises on
    any row-specific failure (the caller decides retry vs give up), leaving the row due."""
    gid = row.order_gid
    target = await _eligible(c, fetched)
    if target == UNKNOWN:
        return "unknown"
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


async def _give_up_or_retry(c: Container, row: DuePincodeWarning, moment: datetime) -> str:
    """The count bucket for a row-specific failure: ``skipped`` once abandoned, else ``retry``."""
    if row.due_at is None or moment - row.due_at <= _GIVE_UP_AFTER:
        return "retry"
    try:
        await c.ingest.finish_pincode_warning(row.order_gid, "gave_up")
    except Exception as exc:
        logger.warning("pincode warning give-up failed type=%s", type(exc).__name__)
        return "retry"
    return "skipped"


async def run_pincode_warnings(
    c: Container, now: datetime | None = None, *, deadline: float | None = None
) -> dict[str, int]:
    """Queue warnings for due rows. ``due`` counts the rows attempted.

    ``deadline`` is an event-loop clock value (``loop.time()``): it is checked before each row and
    once it passes the loop stops, leaving the remaining rows due for the next tick, so this sweep
    cannot starve the queued sends of the drain that runs it.
    """
    moment = now or datetime.now(UTC)
    rows = await c.ingest.find_due_pincode_warnings(moment, _BATCH)
    counts = {"queued": 0, "skipped": 0, "retry": 0, "unknown": 0}
    if rows and not await c.ingest.pincode_directory_loaded():
        logger.warning("pincode directory is empty; %d warnings left due", len(rows))
        counts["unknown"] = len(rows)
        return {"due": 0, **counts}
    attempted = 0
    for row in rows:
        if deadline is not None and _now_mono() >= deadline:
            break
        attempted += 1
        try:
            fetched = await c.shopify.get_order(row.order_gid)
        except OUTAGE_ERRORS as exc:
            logger.warning("pincode warning fetch failed type=%s; tick stopped", type(exc).__name__)
            counts["retry"] += 1
            break  # Shopify is down: the rest wait for the next tick, nothing is given up
        except Exception as exc:  # a broken response for this one order: row-specific
            logger.warning("pincode warning fetch failed type=%s", type(exc).__name__)
            counts[await _give_up_or_retry(c, row, moment)] += 1
            continue
        try:
            outcome = await _process_row(c, row, fetched)
        except Exception as exc:  # specific to this row: never stops the rest of the sweep
            logger.warning("pincode warning row failed type=%s", type(exc).__name__)
            counts[await _give_up_or_retry(c, row, moment)] += 1
            continue
        counts[outcome] += 1
        if outcome == "unknown":
            break  # the directory went empty mid-sweep: every remaining row would be the same
    return {"due": attempted, **counts}
