import asyncio
import json
import logging
import math
import traceback
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse, PlainTextResponse

from app.channels.copy import EMPTY_PARAM_PLACEHOLDER
from app.channels.shopify_orders import (
    IncomingOrder,
    choose_language,
    clip,
    customer_display_name,
    customer_from_webhook_payload,
    fulfillment_from_webhook_payload,
    is_eligible_for_push,
    order_from_webhook_payload,
    parse_order_created,
    split_variant_options,
)
from app.channels.shopify_signature import verify_shopify_hmac
from app.channels.v2_templates import (
    V2_COD,
    V2_DISPATCHED,
    V2_OUT_FOR_DELIVERY,
    V2_PREPAID,
    ItemFacts,
    OrderFacts,
    awb_for,
    build_payload,
    dispatched_params,
    new_order_params,
    out_for_delivery_params,
)
from app.config.crypto import VaultError
from app.core.health import classify_failure, record_event
from app.core.language_pref import Lang
from app.core.phone import normalize_phone
from app.deps import Container, get_container
from app.jobs.outbox_drain import send_inline_outbound
from app.shopify.models import Customer, Fulfillment, Order, is_zero_amount, parse_amount
from app.shopify.subscriptions import REQUIRED_TOPICS
from app.store.base import MappingUpsert, OutboundDraft

logger = logging.getLogger(__name__)

router = APIRouter()

TEMPLATE_NAME_COD = "cod_confirmation"
TEMPLATE_NAME_PREPAID = "prepaid_order"
# Both are Meta-approved in `en` ONLY on the new WABA, so the template send is pinned to en
# regardless of the customer's detected locale — sending hi/gu (no such approved locale) would
# make Meta reject the order, reintroducing the exact "every order fails to send" bug this change
# fixes. The customer's own language (mapping.language) still drives the free-form conversation
# replies; only this ONE template send is en. (Owner/client note: to localise the confirmation,
# hi/gu versions of both templates must first be approved in Meta.)
TEMPLATE_LANGUAGE = "en"
# Bound the live product-image fetch on the orders/create ack path. Best-effort and purely
# cosmetic: on timeout/failure the confirmation still sends, just without a header (Q19a). Kept
# deliberately SMALL (1.0s) because it runs BEFORE the ingest DB write AND before the inline send's
# own 3.0s bound (_INLINE_SEND_TIMEOUT_SECONDS in jobs.outbox_drain) — so the two network waits are
# sequential on the same <5s Shopify-ack handler. 1.0 + 3.0 = 4.0s worst-case network leaves real
# margin for the DB reads/writes under the 5s budget (was 2.0s, which left zero margin). See
# _resolve_product_image and the resolution call site.
_IMAGE_FETCH_TIMEOUT_SECONDS = 1.0
MAX_WEBHOOK_BODY_BYTES = 1_048_576

TEMPLATE_NAME_SHIPPED = "order_shipped"
TEMPLATE_NAME_DELIVERED = "order_delivered"
# Proactive shipping templates (spec 2026-12-09): UTILITY, en only, positional [name, order].
TEMPLATE_NAME_OUT_FOR_DELIVERY = "order_out_for_delivery"
TEMPLATE_NAME_DELAYED = "order_delayed_in_transit"
# Both Meta-approved in `en` ONLY (checked live during planning, same situation as every other
# template this app sends) -- pinned regardless of the order's detected language.
FULFILLMENT_TEMPLATE_LANGUAGE = "en"
# Bounds the fulfillment-notification inline send made INSIDE this webhook (shipped only: the
# delivered notification is parked for the sweep since the RTO-aware change, so at most ONE inline
# send happens per invocation). Raised 2.0 -> 2.5 s (chat quality spec 2026-12-09: 111 shipped
# rows ended inline_timeout at the 1.6 s httpx cut-off). 2.5 s leaves ~2.5 s of Shopify's 5 s ack
# for the ~10 DB round trips and any cold start. A timeout is requeued once (outbox_drain).
_FULFILLMENT_INLINE_SEND_TIMEOUT_SECONDS = 2.5
# Budget for sends made by cron sweeps (delivery_confirm, tracking_sweep): no Shopify ack to
# protect, only the function's 300 s limit across a batch.
SWEEP_SEND_TIMEOUT_SECONDS = 4.0


def _topic_header_name(topic: str) -> str:
    """GraphQL subscription enum -> the X-Shopify-Topic header form.

    Only the FIRST underscore becomes a slash: it separates the resource from the event, and a
    multi-word event keeps its own (``ORDERS_PARTIALLY_FULFILLED`` ->
    ``orders/partially_fulfilled``).
    """
    return topic.lower().replace("_", "/", 1)


# Derived from the subscribed topics so the two can never drift: a topic we subscribe to but
# do not handle is a delivery silently dropped, and the reverse is code that can never run.
HANDLED_TOPICS = frozenset(_topic_header_name(t) for t in REQUIRED_TOPICS)


DEFAULT_STALENESS_HOURS = 6.0
# Mirror AdminControls.push_staleness_hours' Field(ge=1, le=168) — the panel can only ever store
# a value in this range, so anything outside it (or non-finite, or non-ASCII-digit) is corrupt.
_MIN_STALENESS_HOURS = 1.0
_MAX_STALENESS_HOURS = 168.0


async def _mirror_order(c: Container, order: Order) -> bool:
    """Sync one order into the mirror. Never fatal to the ack.

    The mirror has no live reader yet, while a 500 on a signed delivery makes Shopify retry
    (against a mirror that is still broken) and burns its 19-failure budget before it deletes
    the subscription. A failed sync degrades to "stale mirror, logged".
    """
    try:
        await c.ingest.upsert_order_mirror(order)
    except Exception as exc:
        # Log only the exception TYPE, never the rendered exception/traceback (2026-08-13
        # error_learning): now that upsert_order_mirror writes fulfillment rows, asyncpg's error
        # text can echo a tracking number/URL, which must not reach the logs.
        logger.error("order mirror sync failed: gid=%s type=%s", order.gid, type(exc).__name__)
        await record_event(c, classify_failure(exc), "shopify_mirror_upsert")
        return False
    return True


async def _mirror_customer(c: Container, customer: Customer) -> bool:
    """Refresh a KNOWN customer's mirror row (see ``_mirror_order`` on why failures are soft).

    Owner decision 2026-08-11: customers/update only refreshes customers the bot already knows
    (a row exists because we mirrored one of their orders). Shopify sends this topic for every
    customer in the store, and importing people who have never ordered or messaged the bot
    would hold personal data we have no reason to keep.
    """
    try:
        if not await c.ingest.customer_exists(customer.gid):
            return False
        await c.ingest.upsert_customer(customer)
    except Exception as exc:
        logger.exception("customer mirror sync failed: gid=%s", customer.gid)
        await record_event(c, classify_failure(exc), "shopify_customer_mirror")
        return False
    return True


async def _mirror_fulfillment(c: Container, order_gid: str, fulfillment: Fulfillment) -> bool:
    """Sync one fulfillment's tracking into the mirror. Never fatal to the ack (see
    ``_mirror_order`` on why a signed-delivery 500 must be avoided).

    ``upsert_fulfillment`` itself skips a fulfillment whose order is not mirrored (the FK would
    otherwise reject it), so a fulfillment arriving for an unknown order degrades to a logged
    skip, not an error.
    """
    try:
        await c.ingest.upsert_fulfillment(order_gid, fulfillment)
    except Exception as exc:
        # Log only the exception TYPE, never the rendered exception/traceback (2026-08-13
        # error_learning): asyncpg's error text can echo the row's tracking number/URL, which
        # must not reach the logs.
        logger.error(
            "fulfillment mirror sync failed: gid=%s type=%s",
            fulfillment.gid,
            type(exc).__name__,
        )
        await record_event(c, classify_failure(exc), "shopify_fulfillment_mirror")
        return False
    return True


async def _notify_fulfillment_events(
    c: Container,
    order_gid: str,
    fulfillment: Fulfillment,
    raw_payload: dict,  # type: ignore[type-arg]
) -> None:
    """Best-effort: enqueue+inline-send order_shipped/order_delivered when newly triggered by this
    event. Never raises, never blocks the webhook ack -- any failure here degrades to "notification
    not sent this time", never a 500 (mirrors _mirror_fulfillment's own posture).

    Shipped = this fulfillment now has both a tracking company AND a tracking number/url (checked
    on every create/update event; the per-fulfillment dedupe key, not an in-code flag, is what
    prevents re-sending on a replay). Delivered = the RAW webhook payload's shipment_status is
    exactly "delivered" (Shopify's own enum, confirmed present and reliable for this store's
    courier via a real production payload captured during planning -- read directly from
    raw_payload since fulfillment_from_webhook_payload's Fulfillment model intentionally does not
    carry this field, see fulfillment_from_webhook_payload's own docstring).

    Out-for-delivery = the raw payload's shipment_status is exactly "out_for_delivery"; it records
    the status on the ladder immediately and queues the order_out_for_delivery template (dedupe key
    per fulfillment) unless the order is cancelled; QUEUED not sent inline (the drain's stale guard
    re-checks the order), keeping this webhook's single inline send for the shipped notification.
    """
    is_shipped = bool(fulfillment.tracking_company) and bool(
        fulfillment.tracking_number or fulfillment.tracking_url
    )
    is_delivered = raw_payload.get("shipment_status") == "delivered"
    is_out_for_delivery = raw_payload.get("shipment_status") == "out_for_delivery"
    if not is_shipped and not is_delivered and not is_out_for_delivery:
        return
    if is_out_for_delivery:
        await _record_live_status(c, fulfillment.gid, "out_for_delivery")
    try:
        order = await c.ingest.get_mirrored_order(order_gid)
        # Route to the phone that actually held the WhatsApp conversation: the order's mapping
        # phone (the ORIGINAL confirmation's recipient -- already E.164, and ranked with the
        # customer's own phone ABOVE shipping/billing, unlike Order.best_phone()). Fall back to the
        # order's best phone NORMALIZED to E.164 only if no mapping exists (best_phone() can carry a
        # raw, unparseable string for a GraphQL-backfilled order). Sending best_phone() straight
        # through would silently message the SHIPPING contact for a gift/relative order -- a
        # different person than the one who messaged the bot (mirrors reconcile._notify_cancelled).
        to = await c.ingest.get_mapping_phone(order_gid)
    except Exception as exc:
        # The shared read (mirror + mapping) legitimately blocks BOTH notifications -- there is
        # nothing to send without the order -- so a failure here skips the event, PII-free.
        _log_notify_failure(order_gid, exc)
        await record_event(c, classify_failure(exc), "shopify_notify_read")
        return
    if order is None:
        logger.info("fulfillment notify: no mirrored order for %s; skipped", order_gid)
        return
    if to is None:
        to = normalize_phone(order.best_phone())
    if to is None:
        logger.info("fulfillment notify: no deliverable phone for %s; skipped", order_gid)
        return
    name = customer_display_name(order)
    # Each notification is attempted INDEPENDENTLY: _enqueue_and_send... never raises, so a failure
    # sending the shipped notification cannot stop the delivered one (both can be newly true in the
    # same event -- a delivered payload still carries tracking) and vice versa. Its own dedupe key
    # is then still written, so the notification is not silently lost.
    awb = awb_for(fulfillment.tracking_number, fulfillment.tracking_url)
    if is_shipped:
        await _enqueue_and_send_fulfillment_notification(
            c,
            order_gid=order_gid,
            dedupe_key=f"fulfillment_shipped:{fulfillment.gid}",
            phone=to,
            template=TEMPLATE_NAME_SHIPPED,
            body_params=[
                name,
                order.name,
                fulfillment.tracking_company or EMPTY_PARAM_PLACEHOLDER,
                fulfillment.tracking_url or fulfillment.tracking_number or EMPTY_PARAM_PLACEHOLDER,
            ],
            payload=(
                await _v2_or_none(
                    lambda: v2_fulfillment_payload(
                        c,
                        template=V2_DISPATCHED,
                        phone_e164=to,
                        params=dispatched_params(
                            name, order.name, fulfillment.tracking_company or ""
                        ),
                        awb=awb,
                    ),
                    "shipped",
                )
                if awb
                else None
            ),
        )
    if is_out_for_delivery and not order.is_cancelled():
        # One per fulfillment (dedupe key). Queued, not sent inline: the shipped send is this
        # webhook's single inline send budget; the drain re-checks the order (stale guard).
        await _enqueue_and_send_fulfillment_notification(
            c,
            order_gid=order_gid,
            dedupe_key=f"fulfillment_out_for_delivery:{fulfillment.gid}",
            phone=to,
            template=TEMPLATE_NAME_OUT_FOR_DELIVERY,
            body_params=[name, order.name],
            send_inline=False,
            payload=(
                await _v2_or_none(
                    lambda: _v2_out_for_delivery_payload(c, order, order_gid, name, to, awb),
                    "out_for_delivery",
                )
                if awb
                else None
            ),
        )
    if is_delivered:
        # RTO-aware deferral: DO NOT send order_delivered now. Delhivery stamps shipment_status
        # "delivered" on an RTO's final "delivered back to origin" scan exactly as it does on a real
        # customer delivery, so an immediate send mis-congratulates RTO'd customers (the tavas3908
        # bug). Instead park a pending-delivery-confirmation row; the sweep job (Task 6) re-checks
        # the real delivery state ~2h later (ad2ship first, Shopify fallback) before it sends.
        # Recorded inside the same never-raise-past-the-ack posture as the sends above: an
        # unmirrored order_gid (mirror race) makes Postgres' FK-checked INSERT raise -- that
        # degrades to a logged skip here, never a 500 on the signed delivery.
        try:
            await c.ingest.record_pending_delivery_confirmation(
                fulfillment_gid=fulfillment.gid,
                order_gid=order_gid,
                phone_e164=to,
                due_at=datetime.now(UTC) + timedelta(hours=2),
            )
        except Exception as exc:
            _log_notify_failure(order_gid, exc)
            await record_event(c, classify_failure(exc), "shopify_notify_pending")


def _log_notify_failure(order_gid: str, exc: BaseException) -> None:
    """PII-free failure log for a fulfillment notification. Adds the last traceback frame's
    file:line (location ONLY -- never str(exc), whose text can echo a tracking number/URL) so a
    genuine future bug on this best-effort path is at least locatable in production."""
    frames = traceback.extract_tb(exc.__traceback__)
    location = f"{frames[-1].filename}:{frames[-1].lineno}" if frames else "unknown"
    logger.error(
        "fulfillment notify failed: gid=%s type=%s at=%s",
        order_gid,
        type(exc).__name__,
        location,
    )


async def _record_live_status(c: Container, fulfillment_gid: str, status: str) -> None:
    """Instant status write from a live Shopify event (the hourly sweep is the backstop). Never
    raises past the ack; no checked_at, because that column means "ad2ship last polled"."""
    try:
        await c.ingest.set_fulfillment_shipment_status(fulfillment_gid, status)
    except Exception as exc:
        logger.warning("live status write failed: type=%s", type(exc).__name__)


# A v2 payload that cannot be built (a corrupt amount, bad order facts) must never cost the customer
# the message: the caller sends the v1 payload instead.
_V2_BUILD_ERRORS = (ValueError, ArithmeticError, MemoryError, TypeError)


async def _v2_or_none(
    build: Callable[[], Awaitable[dict[str, object] | None]], what: str
) -> dict[str, object] | None:
    """Run a v2 payload build; on a build error log the type only (values can be PII) and return
    None so the caller falls back to v1."""
    try:
        return await build()
    except _V2_BUILD_ERRORS as exc:
        logger.warning("v2 %s payload not built, v1 used: type=%s", what, type(exc).__name__)
        return None


async def _v2_out_for_delivery_payload(
    c: Container, order: Order, order_gid: str, name: str, to: str, awb: str
) -> dict[str, object]:
    return await v2_fulfillment_payload(
        c,
        template=V2_OUT_FOR_DELIVERY,
        phone_e164=to,
        params=out_for_delivery_params(
            name,
            order.name,
            order.is_cod_by_gateway(),
            # The balance still due on delivery, not the order total: a partial-COD order (an
            # advance paid online) must show the remainder. Falls back to the full total when
            # Shopify gave no parseable outstanding figure (see Order.cash_due_amount).
            order.cash_due_amount(),
        ),
        awb=awb,
        header_image=True,
        image_url=await order_created_image(c, order_gid),
    )


async def _fallback_image_url(c: Container) -> str | None:
    """The configured v2 fallback header image; only an https URL counts. A read failure -> None."""
    try:
        value = ((await c.config.get_plain("template_fallback_image_url")) or "").strip()
    except Exception as exc:
        logger.warning("template fallback image read failed: type=%s", type(exc).__name__)
        return None
    return value if value.startswith("https://") else None


async def _customer_language_or_en(c: Container, phone_e164: str) -> Lang:
    """The customer's stored Hindi/English preference; no preference or a read failure -> en."""
    try:
        stored = await c.ingest.get_customer_language(phone_e164)
    except Exception as exc:
        logger.warning("customer language read failed: type=%s", type(exc).__name__)
        return "en"
    return "hi" if stored == "hi" else "en"


def order_item_facts(order: Order | None) -> tuple[ItemFacts, ...]:
    """The order's line items as v2 template facts (colour/size split from the variant title)."""
    if order is None:
        return ()
    return tuple(
        ItemFacts(
            title=item.title,
            color=split_variant_options(item.variant_title)[0],
            size=split_variant_options(item.variant_title)[1],
            quantity=item.quantity,
        )
        for item in order.line_items
    )


async def order_created_image(c: Container, order_gid: str) -> str | None:
    """The header photo already resolved when the order confirmation was queued (its outbox row
    keeps ``image_url``). Mirrored line items carry no product gids, so this is the only
    no-extra-call source. No row (push skipped the order), a non-https value or any failure ->
    None, and the configured fallback image applies."""
    try:
        rows = await c.ingest.find_outbound_by_dedupe_keys([f"order_created:{order_gid}"])
        row = rows.get(f"order_created:{order_gid}")
        image = json.loads(row.payload_json).get("image_url") if row else None
    except Exception as exc:
        logger.warning("order image lookup failed: type=%s", type(exc).__name__)
        return None
    return image if isinstance(image, str) and image.startswith("https://") else None


async def v2_fulfillment_payload(
    c: Container,
    *,
    template: str,
    phone_e164: str,
    params: tuple[dict[str, str], dict[str, str]],
    awb: str | None = None,
    header_image: bool = False,
    image_url: str | None = None,
    lang: Lang | None = None,
) -> dict[str, object]:
    """Build a v2 fulfillment-lifecycle payload in the customer's stored language. ``awb`` becomes
    the URL-button suffix; ``header_image`` marks image-header templates (product image, else the
    configured fallback). Pass ``lang`` to use an already-resolved language (the admin manual-resend
    path reads it ONCE so the language that received the admin's edit is exactly the one sent),
    otherwise it is resolved from the customer's stored preference here."""
    if lang is None:
        lang = await _customer_language_or_en(c, phone_e164)
    fallback = await _fallback_image_url(c) if header_image else None
    if header_image and image_url is None and fallback is None:
        logger.warning("v2 fulfillment template has no product image and no fallback image")
    return build_payload(
        template,
        lang,
        params[0],
        params[1],
        image_url=image_url if header_image else None,
        fallback_image_url=fallback,
        url_suffix=awb,
    )


async def _v2_order_payload(
    c: Container,
    incoming: IncomingOrder,
    mirror_order: Order | None,
    *,
    phone_e164: str,
    customer_name: str | None,
    order_name: str,
    amount: str,
    image_url: str | None,
) -> dict[str, object]:
    """Build the v2_prepaid / v2_cod payload (language-aware, all line items). Template choice
    trusts only the payment gateway, never the app-writable "cod" tag (see the v1 comment)."""
    is_cod = incoming.is_cod_by_gateway()
    facts = OrderFacts(
        customer_name=customer_name or "",
        order_name=order_name,
        is_cod=is_cod,
        amount=amount,
        items=order_item_facts(mirror_order),
    )
    params_en, params_hi = new_order_params(facts)
    fallback = await _fallback_image_url(c)
    if image_url is None and fallback is None:
        logger.warning("v2 order template has no product image and no fallback image configured")
    lang = await _customer_language_or_en(c, phone_e164)
    return build_payload(
        V2_COD if is_cod else V2_PREPAID,
        lang,
        params_en,
        params_hi,
        image_url=image_url,
        fallback_image_url=fallback,
        buttons=[f"order:confirm:{incoming.gid}"] if is_cod else (),
    )


def _v1_order_payload(
    incoming: IncomingOrder,
    template_name: str,
    *,
    customer_name: str | None,
    order_name: str,
    amount: str,
    image_url: str | None,
) -> dict[str, object]:
    """The v1 cod_confirmation / prepaid_order payload (unchanged behaviour)."""
    template_params: dict[str, object] = {
        "template": template_name,
        "language": TEMPLATE_LANGUAGE,
        "body_params": {
            "customer_name": customer_name or EMPTY_PARAM_PLACEHOLDER,
            "order_id": order_name or EMPTY_PARAM_PLACEHOLDER,
            "product_name": incoming.product_name or EMPTY_PARAM_PLACEHOLDER,
            "product_color": incoming.product_color or EMPTY_PARAM_PLACEHOLDER,
            "product_size": incoming.product_size or EMPTY_PARAM_PLACEHOLDER,
            "product_amount": amount or EMPTY_PARAM_PLACEHOLDER,
        },
    }
    # Only carry image_url when resolved: its absence is the drain/inline sender's signal to
    # send with no header (a stored non-https value would be dropped there anyway).
    if image_url is not None:
        template_params["image_url"] = image_url
    # prepaid_order has no BUTTONS component approved on the WABA -- only cod_confirmation gets
    # the quick-reply buttons, baked in HERE (ingest time, when incoming.gid is known) rather
    # than derived at send time from a template-name string check.
    if template_name == TEMPLATE_NAME_COD:
        template_params["buttons"] = [
            f"order:confirm:{incoming.gid}",
            f"order:cancel:{incoming.gid}",
        ]
    return template_params


def _order_confirmation_amount(
    payload: dict[str, object],
    incoming: IncomingOrder,
) -> str:
    """The rupee figure shown in the order-confirmation message.

    A partially-prepaid COD order (e.g. a ₹99 advance paid online on a ₹1,049 order) must show the
    ₹950 balance still due on delivery, not the full total — so for COD-by-gateway orders this reads
    Shopify's ``total_outstanding`` (the REST ``orders/create`` analogue of GraphQL
    ``totalOutstandingSet.shopMoney.amount``). Prepaid orders keep ``total_price`` (the message
    states that figure as already paid). Falls back to ``total_price`` when ``total_outstanding`` is
    absent or not a finite, non-negative amount, so a fully-unpaid COD order
    (``total_outstanding == total_price``) is unchanged. A COD order whose outstanding is exactly
    zero (fully paid in advance yet COD-charged) is treated as non-COD-due: it shows the full total
    (the already-paid figure a prepaid order shows), never "₹0" (owner decision 2026-12-22).
    """
    total_price = clip(str(payload.get("total_price") or "")) or ""
    if not incoming.is_cod_by_gateway():
        return total_price
    outstanding = clip(str(payload.get("total_outstanding") or "")) or ""
    parsed = parse_amount(outstanding)
    if parsed is None or is_zero_amount(parsed):
        return total_price
    return parsed


async def _enqueue_and_send_fulfillment_notification(
    c: Container,
    order_gid: str,
    dedupe_key: str,
    phone: str,
    template: str,
    body_params: list[str],
    *,
    send_timeout: float = _FULFILLMENT_INLINE_SEND_TIMEOUT_SECONDS,
    send_inline: bool = True,
    payload: dict[str, object] | None = None,
) -> bool:
    """Enqueue + inline-send ONE fulfillment notification. Self-contained and failure-isolated:
    it NEVER raises past this call, so one notification failing never prevents a sibling (shipped
    vs delivered) from being attempted, and never turns the signed webhook's ack into a 500.

    Returns ``True`` whenever a durable outbound row exists for this dedupe_key — either
    ``enqueue_outbound`` inserted one now (non-None id, sent inline best-effort / drained later) OR
    it returned ``None`` because a row with this dedupe_key ALREADY existed (``ON CONFLICT
    (dedupe_key) DO NOTHING RETURNING id`` yields ``None`` on the conflict — the durable row is
    already there, delivered by whoever created it, NOT a failure). Returns ``False`` ONLY
    when ``enqueue_outbound`` itself raised, i.e. no row exists at all. This lets a caller that
    tracks state (the delivery-confirm sweep) advance to ``sent`` in both success shapes and retry
    only on a genuine enqueue failure, never re-processing an already-durable notification forever.
    A failure of only the inline send (a row exists) is still ``True`` — the row is durable and
    retryable, not lost.

    ``payload`` (a v2 template payload) replaces the v1 ``template``/``body_params`` envelope when
    given; dedupe key, kind and send flags are unchanged either way.
    """
    try:
        draft = OutboundDraft(
            dedupe_key=dedupe_key,
            kind=dedupe_key.split(":", 1)[0],
            phone_e164=phone,
            payload_json=json.dumps(
                payload
                if payload is not None
                else {
                    "template": template,
                    "language": FULFILLMENT_TEMPLATE_LANGUAGE,
                    "body_params": body_params,
                }
            ),
        )
        outbound_id = await c.ingest.enqueue_outbound(draft)
    except Exception as exc:
        _log_notify_failure(order_gid, exc)
        await record_event(c, classify_failure(exc), "shopify_notify_enqueue")
        return False
    if outbound_id is None:
        # Dedupe conflict: a durable row for this dedupe_key already exists (nothing to send here —
        # its own creator / the backstop drain owns delivery). Success, not failure.
        return True
    if not send_inline:
        # Queued only: the outbox-drain job sends it, so this webhook keeps a single inline send.
        return True
    try:
        await send_inline_outbound(c, outbound_id, timeout=send_timeout)
    except Exception as exc:
        # The row is already durable; an inline-send failure is best-effort and retryable.
        _log_notify_failure(order_gid, exc)
        await record_event(c, classify_failure(exc), "shopify_notify_send")
    return True


async def _resolve_product_image(
    c: Container, product_gid: str | None, variant_gid: str | None
) -> str | None:
    """Resolve the ordered line item's photo URL for the cod_confirmation header — best-effort.

    Bug fix (2026-08-20): resolves from the ordered VARIANT's own image first, falling back to
    the product's shared featured image only when the variant has no dedicated photo — previously
    this only ever read the product's featuredImage, so every colour of a multi-colour product
    showed the same (often wrong) photo. Both gids are resolved in ONE GraphQL call
    (``get_product_image_url``), so this fix does not add a second Shopify round trip.

    Q19a: the header is the live product image, but a Shopify hiccup must NEVER block the
    confirmation. ``get_product_image_url`` already swallows any ``ShopifyError`` (missing product/
    variant, ACCESS_DENIED, outage) into None; this wraps it in a short total-elapsed bound
    (``asyncio.wait_for``) because it runs on the orders/create webhook's tight <5s ack path, and
    catches the timeout (and anything else) so the ack can never be delayed past budget or turned
    into a 5xx. Any failure -> None -> the template sends with no header.
    """
    if not product_gid:
        return None
    try:
        return await asyncio.wait_for(
            c.shopify.get_product_image_url(product_gid, variant_gid),
            timeout=_IMAGE_FETCH_TIMEOUT_SECONDS,
        )
    except Exception as exc:
        logger.warning(
            "product image fetch failed: type=%s (confirmation header skipped)",
            type(exc).__name__,
        )
        return None


def _staleness_hours(raw: str | None) -> float:
    """Parse the stored push_staleness_hours; a corrupt/typed value degrades to the default.

    On the signed webhook hot path an unguarded ``float()`` on a bad config value is a 500, which
    burns Shopify's 19-failure retry budget before it deletes the subscription. Beyond that, a
    plain ``float()`` guard is not enough:
    - ``float("٣٠") == 30.0`` (Unicode digits) — accept a corrupt value; require ASCII digits.
    - ``float("nan"/"inf"/"Infinity"/"1e400")`` never raises, and a nan/inf makes the eligibility
      check ``age > staleness*3600`` always False — that fully DISABLES the staleness guard, so
      every historical order looks fresh and push-eligible again (mass unwanted re-sends). Require
      ``math.isfinite`` and clamp to the field's own valid range; anything else -> safe default.
    """
    if not raw or not (raw.isascii() and raw.isdigit()):
        return DEFAULT_STALENESS_HOURS
    value = float(raw)
    if not math.isfinite(value) or not (_MIN_STALENESS_HOURS <= value <= _MAX_STALENESS_HOURS):
        return DEFAULT_STALENESS_HOURS
    return value


async def _hmac_verifies(c: Container, key: str, raw: bytes, header: str | None) -> bool:
    """True iff the secret stored under ``key`` exists and validates the body's Shopify HMAC.

    Fails CLOSED on every failure mode — an unset key (``get_secret`` returns None), an
    unreadable/corrupt secret (``VaultError`` from a rotated/corrupt master key), or a genuine
    signature mismatch — so a caller can OR several secrets together and a broken/absent one
    never crashes the request nor short-circuits the others.
    """
    try:
        secret = await c.config.get_secret(key)
    except VaultError:
        return False
    if not secret:
        return False
    return verify_shopify_hmac(raw, header, secret)


@router.post("/webhooks/shopify")
async def shopify_webhook(request: Request) -> Response:
    # Reject oversized bodies pre-auth: declared Content-Length first, then actual bytes.
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            too_big = int(declared) > MAX_WEBHOOK_BODY_BYTES
        except ValueError:
            too_big = False
        if too_big:
            return PlainTextResponse("payload too large", status_code=413)
    raw = await request.body()
    if len(raw) > MAX_WEBHOOK_BODY_BYTES:
        return PlainTextResponse("payload too large", status_code=413)

    c = get_container()
    # Transition period: accept EITHER signing secret. App-created subscriptions
    # (webhookSubscriptionCreate) are signed with our app's `shopify:client_secret`; webhooks the
    # owner configures in Admin -> Settings -> Notifications are signed with the per-store
    # `shopify:webhook_signing_secret`. Both must verify during the cutover, without an atomic
    # switch. Try the live app secret first (the current real-order path); fall through to the
    # signing secret only if configured. Each check fails CLOSED independently — an unset key
    # (get_secret None) or an unreadable/corrupt one (VaultError) just doesn't verify, and never
    # crashes the request nor blocks the other secret. If NEITHER verifies -> 403, as today.
    header = request.headers.get("X-Shopify-Hmac-Sha256")
    if not (
        await _hmac_verifies(c, "shopify:client_secret", raw, header)
        or await _hmac_verifies(c, "shopify:webhook_signing_secret", raw, header)
    ):
        return PlainTextResponse("forbidden", status_code=403)

    # The client secret is per-app, not per-store: reject deliveries from a foreign shop.
    shop_domain = request.headers.get("X-Shopify-Shop-Domain")
    if shop_domain is not None and shop_domain != c.settings.shop_domain:
        return PlainTextResponse("forbidden", status_code=403)

    topic = request.headers.get("X-Shopify-Topic", "")
    webhook_id = request.headers.get("X-Shopify-Webhook-Id", "")
    if topic not in HANDLED_TOPICS or not webhook_id:
        return JSONResponse({"ok": True, "ignored": True})

    try:
        payload = json.loads(raw)
    except (ValueError, RecursionError):
        return JSONResponse({"ok": True, "ignored": True})
    if not isinstance(payload, dict):
        return JSONResponse({"ok": True, "ignored": True})

    # Owner-requested debug visibility (2026-08-15) — logs the raw payload incl. customer PII
    # (name/phone/email/address). This is an INTENTIONAL, owner-approved exception to the project's
    # no-PII-logging rule (do NOT "fix" it by narrowing/redacting later — see error_learnings.md).
    # It sits AFTER HMAC verify + shop-domain check + json.loads, before topic branching, so it
    # fires uniformly for every handled topic and never logs an unverified/forged request's body.
    logger.info(
        "SHOPIFY WEBHOOK RECEIVED: topic=%s shop=%s webhook_id=%s",
        topic,
        shop_domain,
        webhook_id,
    )
    # Compact (no indent=2): pretty-printing amplifies the rendered size ~quadratically in nesting
    # depth (a validly-signed 1MB body can render to ~5GB), evaluated eagerly on every delivery.
    # The complete raw payload is still logged -- it is just not pretty-printed.
    logger.info("ORDER JSON: %s", json.dumps(payload))

    # orders/updated and customers/update deliberately do NOT go through the
    # processed_webhooks dedupe table the way orders/create does below: upsert_order_mirror /
    # upsert_customer are ON CONFLICT DO UPDATE, so replaying the same webhook twice just
    # re-writes identical data -- a no-op in effect, unlike orders/create's outbound-message
    # queuing, which has a real side effect that duplication would actually break.
    if topic == "customers/update":
        customer = customer_from_webhook_payload(payload)
        if customer is None:
            return JSONResponse({"ok": True, "ignored": True})
        return JSONResponse({"ok": True, "ignored": not await _mirror_customer(c, customer)})

    if topic == "orders/updated":
        order = order_from_webhook_payload(payload)
        if order is None:
            return JSONResponse({"ok": True, "ignored": True})
        return JSONResponse({"ok": True, "ignored": not await _mirror_order(c, order)})

    if topic in ("fulfillments/create", "fulfillments/update"):
        parsed = fulfillment_from_webhook_payload(payload)
        if parsed is None:
            return JSONResponse({"ok": True, "ignored": True})
        order_gid, fulfillment = parsed
        mirrored = await _mirror_fulfillment(c, order_gid, fulfillment)
        await _notify_fulfillment_events(c, order_gid, fulfillment, payload)
        return JSONResponse({"ok": True, "ignored": not mirrored})

    # Explicit, not an implicit else: HANDLED_TOPICS is DERIVED from REQUIRED_TOPICS, so a
    # future subscription topic passes the gate above automatically. Falling through would run
    # it against the orders/create mapping + outbox logic and could queue a duplicate
    # order-confirmation template to a real customer for an unrelated event.
    if topic != "orders/create":
        return JSONResponse({"ok": True, "ignored": True})

    incoming = parse_order_created(payload)
    if incoming is None:
        return JSONResponse({"ok": True, "ignored": True})

    language = choose_language(incoming.locale)
    order_name = clip(incoming.name) or ""
    customer_name = clip(incoming.customer_name)
    email = clip(incoming.email)
    amount = _order_confirmation_amount(payload, incoming)
    mapping = MappingUpsert(
        order_gid=incoming.gid,
        order_name=order_name,
        order_number_int=incoming.order_number,
        phone_e164=incoming.phone_e164,
        customer_name=customer_name,
        email=email,
        language=language,
        financial_status_at_create=incoming.financial_status,
        # The stored flag trusts ONLY Shopify's payment gateway (is_cod_by_gateway), the SAME
        # source as the template/button choice below -- so the two never diverge. A prepaid-by-
        # gateway order carrying a stray external "cod" tag is stored is_cod=False: it gets the
        # button-less prepaid template AND is marked 'confirmed' on send + never reminder-swept
        # (owner decision 2026-12-22). Push-at-all eligibility is a separate decision that keeps
        # the tag-inclusive is_cod() and reads the incoming order directly, not this stored flag.
        is_cod=incoming.is_cod_by_gateway(),
    )

    outbound: OutboundDraft | None = None
    mirror_order = order_from_webhook_payload(payload)
    push_policy = await c.config.get_plain("push_policy") or "cod_only"
    staleness_hours = _staleness_hours(await c.config.get_plain("push_staleness_hours"))
    if incoming.phone_e164 and is_eligible_for_push(
        incoming, datetime.now(UTC), push_policy, staleness_hours
    ):
        # Resolve the product photo HERE (ingest time), not at send time, and cache the URL in
        # payload_json. Rationale: the confirmation is now sent INLINE in this handler (primary,
        # ADR-001 amendment) with a tight timeout, and the SAME payload is replayed by the backstop
        # drain and the 1-hour reminder — resolving once at ingest means (a) the tight-budget send
        # path does ZERO extra Shopify work, (b) the reminder (which reuses payload_json verbatim)
        # needs no change and no re-fetch, and (c) the sender stays a pure formatter with no
        # Shopify coupling. The one added Shopify call is bounded + best-effort (see
        # _resolve_product_image); its worst-case latency shares the handler's pre-existing ack
        # headroom, and a rare overrun is a SAFE idempotent Shopify retry (webhook_id dedupe -> no
        # duplicate row; the inline send's claim-by-id -> no double send).
        image_url = await _resolve_product_image(
            c, incoming.product_gid, incoming.product_variant_gid
        )
        # Template/button choice trusts ONLY Shopify's payment gateway (is_cod_by_gateway), NOT
        # the app-writable "cod" tag: a prepaid order carrying a stray "cod" tag must not be sent
        # cod_confirmation with a live-looking Cancel button (security review 2026-08-22). This is
        # a DIFFERENT, higher-stakes decision than is_eligible_for_push (which stays on the
        # tag-inclusive is_cod() -- whether to push at all, not whether to show a cancel button).
        template_name = TEMPLATE_NAME_COD if incoming.is_cod_by_gateway() else TEMPLATE_NAME_PREPAID
        order_phone = incoming.phone_e164  # narrowed to str above; a lambda would lose that
        v2_params = await _v2_or_none(
            lambda: _v2_order_payload(
                c,
                incoming,
                mirror_order,
                phone_e164=order_phone,
                customer_name=customer_name,
                order_name=order_name,
                amount=amount,
                image_url=image_url,
            ),
            "order",
        )
        template_params: dict[str, object]
        if v2_params is not None:
            template_params = v2_params
        else:
            template_params = _v1_order_payload(
                incoming,
                template_name,
                customer_name=customer_name,
                order_name=order_name,
                amount=amount,
                image_url=image_url,
            )
        outbound = OutboundDraft(
            dedupe_key=f"order_created:{incoming.gid}",
            kind="order_confirmation",
            phone_e164=incoming.phone_e164,
            payload_json=json.dumps(template_params),
        )

    # The mapping + outbox write goes FIRST: that row IS the customer's confirmation message,
    # while the mirror has no live reader yet. Mirroring afterwards (and non-fatally, inside
    # _mirror_order) means a mirror hiccup costs a stale row, never the customer's message.
    result = await c.ingest.ingest_order_created(webhook_id, topic, mapping, outbound)

    if mirror_order is not None:
        await _mirror_order(c, mirror_order)

    # Send the confirmation INLINE — a genuine `await` before the ack (ADR-001 amendment,
    # owner-directed 2026-08-15). The prior queue+external-cron design is kept as a backstop
    # (`/internal/jobs/outbox_drain` still exists), but the external scheduler stopped working, so
    # the PRIMARY send now runs here. This is NOT a BackgroundTask (which does not reliably run
    # after the response on Vercel's Python runtime); the ack is legitimately delayed by the send,
    # which is why send_inline_outbound bounds the WhatsApp call with a SHORT timeout so the whole
    # handler stays under Shopify's <5s ack budget. It claims ONLY the row just queued (by id, an
    # atomic queued->processing flip), so the backstop drain can never double-send it; it NEVER
    # raises, so a send failure/timeout can never turn the 200 ack into a 500.
    await send_inline_outbound(c, result.outbound_id)
    return JSONResponse({"ok": True, "duplicate": result.duplicate, "queued": result.queued})
