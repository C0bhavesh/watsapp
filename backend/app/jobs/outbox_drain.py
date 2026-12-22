"""Outbox drain job (Flow A) — send the queued order-confirmation templates.

Since the ADR-001 amendment (2026-08-15), the PRIMARY sender is ``send_inline_outbound`` (defined
below): the ``orders/create`` webhook queues a row and then sends THAT row inline — a bounded,
single-row ``await`` before the ack — because the external scheduler that used to drive the drain
stopped working. ``run_outbox_drain`` remains as a manual/backstop tool: it is invoked via
``GET /internal/jobs/outbox_drain`` (a manual/admin ``POST`` with ``X-Cron-Secret`` also works) and
picks up anything the inline path could not complete (a shadow/off row left queued, or a retryable
connect-phase send bumped back to ``queued``). A row stranded ``processing`` by a killed invocation
is NOT re-sent: the claim expires it to TERMINAL ``failed``/``stale_processing`` (outcome unknown).
The ``outbox-retry-sweep`` pg_cron job (every 5 minutes, same ``X-Cron-Secret`` pattern
as the other sweeps) now drives it on a schedule, bounded by a per-run time budget
(``_DRAIN_TIME_BUDGET_SECONDS``) and a per-call send timeout (``_DRAIN_SEND_TIMEOUT_SECONDS``); its
~61s worst-case run (see those constants) fits inside the function's ``maxDuration`` only once the
owner sets ``maxDuration`` >= 70s. It is still invocable manually as a backstop.
Each run atomically claims queued ``outbound_messages`` rows
(``queued -> processing``) and sends each ``cod_confirmation`` template with the deterministic
``order:confirm:{gid}`` / ``order:cancel:{gid}`` quick-reply button payloads — byte-for-byte the
same per-row state machine (``send_one_outbound``) the inline path uses.

Safety:
- The ``send_mode`` kill switch (ADR-002) is enforced here in ONE place. ``off`` returns before
  touching the queue at all; every other mode is decided per-row by ``send_decision``.
- A per-row transport error or bad row never aborts the whole drain — it is recorded and the loop
  continues, so one poison row cannot block the rest of the queue.
- Nothing here mutates a Shopify order; the drain only SENDS. Mutations happen only on a
  deterministic button tap (``core.order_actions``).
"""

import asyncio
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime

import httpx

from app.admin.controls import AdminControls, load_controls
from app.channels.v2_templates import (
    V2_COD,
    V2_DELAYED,
    V2_DELIVERED,
    V2_DISPATCHED,
    V2_IN_CITY,
    V2_OUT_FOR_DELIVERY,
    V2_RTO,
)
from app.channels.whatsapp_config import WhatsAppConfig, load_whatsapp_config
from app.channels.whatsapp_sender import (
    SendResult,
    WhatsAppSendError,
    send_ops_alert,
    send_template,
)
from app.core.language_switch import LANG_RESEND_KIND
from app.core.notify_guard import (
    KIND_DELAYED,
    KIND_DELIVERED,
    KIND_IN_CITY,
    KIND_OUT_FOR_DELIVERY,
    KIND_RTO,
    KIND_SHIPPED,
    RESEND_TIMEOUT_CODE,
    STALE_SUPPRESS_CODE,
    is_resend,
    is_stale_notification,
    kind_of,
    needs_stale_check,
    should_requeue_inline_timeout,
)
from app.core.send_policy import send_decision
from app.deps import Container
from app.jobs.address_prompts import ADDRESS_PROMPT_DELAY, run_address_prompts
from app.jobs.pincode_check import run_pincode_sweep
from app.jobs.pincode_warnings import run_pincode_warnings
from app.store.base import OutboundClaim

logger = logging.getLogger("app.jobs.outbox_drain")

# Both an original push (order_created:{gid}) and its 1-hour reminder (order_reminder:{gid}, queued
# by jobs.reminders) carry the SAME order gid and send the SAME template with the SAME
# order:confirm/cancel:{gid} buttons — so the drain treats them identically; only the dedupe_key
# prefix differs (that distinct key is the reminder's exactly-once guarantee). The gid is recovered
# by stripping whichever prefix is present.
# The order-confirmation family (original push + its 1-hour reminder) is the ONLY family whose
# successful send advances order_mappings.status -- see the dedupe-family gate in
# send_one_outbound. Fulfillment notifications (Task 3) share none of that state machine.
_ORDER_CONFIRMATION_DEDUPE_PREFIXES = ("order_created:", "order_reminder:")
_FULFILLMENT_DEDUPE_PREFIXES = (
    "fulfillment_shipped:",
    "fulfillment_delivered:",
    "fulfillment_out_for_delivery:",
    "fulfillment_delayed_in_transit:",
    "fulfillment_in_city:",
    "fulfillment_rto:",
)
# Admin-initiated template resends (Task 2 of the admin emoji/template-picker feature) share the
# fulfillment family's "opaque validity check only" posture -- an admin resend must never touch
# order_mappings.status, only the order-confirmation family does that (see the dedupe-family gate
# near the end of send_one_outbound).
_ADMIN_RESEND_DEDUPE_PREFIXES = ("admin_resend:",)
# The one Hindi resend of a customer's last v2 template after a switch to Hindi
# (core/language_switch.py). Its trailing gid is whichever the original row carried (order or
# fulfillment) and it has no mapping-status side effect. It passes the gates of the row it copies
# (see _LANG_RESEND_FULFILLMENT_KINDS / _AWAITING_ANSWER_STATUSES in send_one_outbound).
_LANG_RESEND_DEDUPE_PREFIXES = ("lang_resend:",)
# The "Confirm Delivery Address" prompt queued by jobs.address_prompts (trailing id = ORDER gid). A
# known prefix so the drain can send it, but outside the order-confirmation family: no mapping
# status side effect, and no stale check (its eligibility was re-read from Shopify at queue time).
_ADDRESS_PROMPT_DEDUPE_PREFIXES = ("address_prompt:",)
# The pincode warning queued by jobs.pincode_warnings (trailing id = ORDER gid): same posture as
# the address prompt (no mapping status effect, no stale check; eligibility re-read at queue time).
_PINCODE_WARNING_DEDUPE_PREFIXES = ("pincode_warning:",)
# A lang_resend copy of a fulfillment template is gated as that fulfillment kind: always
# stale-checked (it is a resend by definition).
_LANG_RESEND_FULFILLMENT_KINDS = {
    V2_DISPATCHED: KIND_SHIPPED,
    V2_OUT_FOR_DELIVERY: KIND_OUT_FOR_DELIVERY,
    V2_DELAYED: KIND_DELAYED,
    V2_DELIVERED: KIND_DELIVERED,
    V2_IN_CITY: KIND_IN_CITY,
    V2_RTO: KIND_RTO,
}
# A lang_resend copy of the COD confirmation only goes out while its Confirm/Cancel buttons can
# still mean something: the order has not been answered (confirmed / cancel requested / cancelled).
_AWAITING_ANSWER_STATUSES = frozenset({"pending", "template_sent"})
_DEDUPE_PREFIXES = (
    _ORDER_CONFIRMATION_DEDUPE_PREFIXES
    + _FULFILLMENT_DEDUPE_PREFIXES
    + _ADMIN_RESEND_DEDUPE_PREFIXES
    + _LANG_RESEND_DEDUPE_PREFIXES
    + _ADDRESS_PROMPT_DEDUPE_PREFIXES
    + _PINCODE_WARNING_DEDUPE_PREFIXES
)
# Rows claimed per cron tick. Kept small so a run comfortably fits inside any reasonable
# per-invocation time budget: send_template's per-call timeout is 20s, and Vercel's platform
# timeout on this legacy-`builds` config may be as low as the ~10-15s default (maxDuration unset).
# 5/min = 7200/day, well above the v1 target of 100-500 orders/day; a leftover row is simply
# picked up by the next 1-minute tick, and any row stranded 'processing' by a killed invocation is
# expired to terminal 'failed'/'stale_processing' by claim_queued_outbound's staleness predicate.
_CLAIM_LIMIT = 5

# Per-run WALL-CLOCK budget for the scheduled drain (the ``outbox-retry-sweep`` pg_cron job). The
# deadline gates STARTING each row: once it is spent the loop stops and any still-claimed rows are
# RELEASED back to 'queued' (release_skipped_outbound) for the next tick to re-claim -- never sent,
# so a deferral, never stranded, never double-sent. Because the check is per-row, the WORST-CASE
# wall-clock of a run EXCEEDS this budget: the last row can start at ~44.9s, then run up to the
# per-call timeout (8s) AND do one image-less media retry of up to another 8s -> ~61s. So the owner
# must set the Vercel function maxDuration >= 70s and the pg_cron net.http_post timeout_milliseconds
# to 70000 (owner deploy config), comfortably above that ~61s worst case.
_DRAIN_TIME_BUDGET_SECONDS = 45.0

# Share of that budget the pincode sweeps (flag + warning, together) may use before the sends. Both
# sweeps stop starting rows once it is spent, so however slow Shopify is, at least the rest of the
# budget is left for the queued sends; unfinished sweep rows wait for the next tick.
_SWEEP_BUDGET_SHARE = 0.5

# Per-call (httpx) send timeout on the SCHEDULED cron-drain path. Unlike the historical "no <5s ack
# constraint -> use send_template's 20s default" rationale, a scheduled invocation DOES have a
# platform maxDuration ceiling, so a single hung/slow Meta connection must not be able to consume
# the whole per-run budget (the budget check only runs BETWEEN rows). It also bounds the ~61s
# worst-case above. Note a read/write timeout here is an AMBIGUOUS send (the request may have
# reached Meta), so it is made TERMINAL, NOT requeued (see the WhatsAppSendError handling in
# send_one_outbound); only a connect-phase failure (ConnectError/ConnectTimeout/PoolTimeout --
# nothing written) is retried next tick. Mirrors the inline path's "overall budget + strictly-
# smaller per-op timeout".
_DRAIN_SEND_TIMEOUT_SECONDS = 8.0

# Short, path-specific OVERALL BUDGET for the INLINE order-confirmation send (send_inline_outbound),
# which runs synchronously inside the Shopify orders/create webhook request BEFORE the ack. It is
# deliberately far below send_template's 20s default (used by the cron drain, which has no ack
# constraint): the whole webhook handler — DB writes + this bounded send + overhead — must stay
# safely under Shopify's <5s ack requirement even in the worst case (a slow/unresponsive Meta
# endpoint). This budget bounds ONLY the Meta HTTP send (via asyncio.wait_for inside
# send_one_outbound); the terminal DB writes (mark sent + mapping status) run OUTSIDE it and are
# shielded, so a Meta-accepted send always records its wamid even if the DB write overruns the
# budget. On a genuine hang past the budget the row is written TERMINAL 'failed'/'inline_timeout'
# (NOT requeued — Meta may already have accepted it, so a resend would duplicate).
_INLINE_SEND_TIMEOUT_SECONDS = 3.0

# The httpx per-operation timeout is set to this fraction of the overall wait_for budget, i.e.
# STRICTLY smaller than it, so a slow-but-responding Meta surfaces as a typed WhatsAppSendError
# (httpx read timeout) and flows through the normal send-error handling, instead of racing the
# wait_for backstop — which exists only for a genuinely hung connection httpx cannot cut itself.
_INLINE_HTTP_TIMEOUT_RATIO = 0.8

# Meta send-error codes that mean "will never be delivered" (recipient not reachable / not on
# WhatsApp / re-engagement outside the window) — terminal, do NOT retry. These are the provider's
# error `code` field, surfaced by whatsapp_sender._safe_error as "code=<n>" in SendResult.error
# (the HTTP status for all of them is 400, so it cannot distinguish them; the Meta code can).
# Public: the health-check's rejected-message alert reuses this exact classification.
UNDELIVERABLE_META_CODES = {131026, 131047, 131049}
# Meta media-fetch failures for a template's header IMAGE URL (131052 = unsupported/unfetchable
# media, 131053 = media download failed) — e.g. the merchant deleted/replaced the product image
# between order-time and a >=1h-later reminder replay (reminders.py replays payload_json verbatim).
# These fail the WHOLE send even though the MESSAGE body itself is fine — so they are NOT terminal:
# we retry the SAME row immediately WITHOUT the image (image-less send) rather than burn a normal
# attempt, honouring Q19a ("a Shopify/image hiccup must never block the confirmation message").
# Detected via the same top-level `code=` path UNDELIVERABLE_META_CODES uses (_meta_error_code).
_MEDIA_ERROR_CODES = {131052, 131053}
# Anchored to the TOP-LEVEL `code=` field only: _safe_error renders it as the FIRST part or after
# a "; " separator, so requiring `^` or "; " before `code=` stops a substring match inside e.g.
# `error_subcode=131026` (a different field) being misread as the top-level send-error code.
_META_CODE_RE = re.compile(r"(?:^|; )code=(\d+)")


# Every payload_json must carry these three top-level keys; body_params is a NAMED dict (Meta
# named-placeholder templates, e.g. cod_confirmation) or a POSITIONAL list (Meta {{n}}-placeholder
# templates, e.g. order_shipped/order_delivered) -- mirrors send_template's own Mapping | Sequence
# duality. image_url and buttons are both optional (absence means "no header" / "no buttons").
_REQUIRED_PAYLOAD_KEYS = ("template", "language")


@dataclass(frozen=True)
class TemplatePayload:
    template: str
    language: str
    body_params: dict[str, str] | list[str]
    image_url: str | None = None
    buttons: list[str] = field(default_factory=list)
    url_suffix: str | None = None
    fallback_image_url: str | None = None
    body_params_hi: dict[str, str] | None = None


def _gid_from_dedupe_key(dedupe_key: str) -> str | None:
    """Strip a known dedupe_key prefix and return the trailing id; else None.

    The trailing id's MEANING differs by prefix family: for 'order_created:'/'order_reminder:' it
    is the ORDER gid (used below to advance order_mappings.status on a successful send); for
    'fulfillment_shipped:'/'fulfillment_delivered:' it is the FULFILLMENT gid (used only as an
    opaque validity check here -- the fulfillment-notification success path has no mapping-status
    side effect at all, see the dedupe-family gate near the end of send_one_outbound). Any
    prefix in _DEDUPE_PREFIXES is accepted; an unrecognized prefix (corrupt/garbage dedupe_key)
    returns None, which send_one_outbound treats as a terminal bad_dedupe_key failure.
    """
    for prefix in _DEDUPE_PREFIXES:
        if dedupe_key.startswith(prefix):
            gid = dedupe_key[len(prefix) :]
            return gid if gid.startswith("gid://") else None
    return None


def _template_name(payload_json: str) -> str:
    """The payload's template name, or "" if it has none (a bad row fails in parse_payload)."""
    try:
        payload = json.loads(payload_json)
    except ValueError:
        return ""
    template = payload.get("template") if isinstance(payload, dict) else None
    return template if isinstance(template, str) else ""


async def _order_awaits_answer(c: Container, phone_e164: str, order_gid: str) -> bool:
    """True while the order's mapping is still pending/template_sent. A mapping that cannot be
    found (erased, or not among the phone's recent orders) counts as answered: fail closed."""
    for mapping in await c.ingest.find_mappings_by_phone(phone_e164, limit=50):
        if mapping.order_gid == order_gid:
            return mapping.status in _AWAITING_ANSWER_STATUSES
    return False


def parse_payload(payload_json: str) -> TemplatePayload | None:
    """Parse the generic outbox payload envelope; None on any bad/missing/malformed field.

    None -> the row is marked undeliverable (it can never render), which also terminally drops any
    legacy row still queued under an OLDER flat-key shape (no top-level ``body_params``) -- an
    already-retired template shape, so retrying it forever would be pointless.
    ``image_url`` is optional: only a public https link is kept (Meta rejects anything else),
    otherwise the header is simply skipped (Q19a graceful degradation). ``buttons`` is optional:
    absence or a non-list value means no button components (e.g. prepaid_order, order_shipped,
    order_delivered all have no Confirm/Cancel component on the WABA).
    """
    try:
        data = json.loads(payload_json)
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    fields: dict[str, str] = {}
    for key in _REQUIRED_PAYLOAD_KEYS:
        value = data.get(key)
        if not isinstance(value, str) or not value:
            return None
        fields[key] = value
    raw_body_params = data.get("body_params")
    body_params: dict[str, str] | list[str]
    if isinstance(raw_body_params, dict):
        if not raw_body_params or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in raw_body_params.items()
        ):
            return None
        body_params = raw_body_params
    elif isinstance(raw_body_params, list):
        if not raw_body_params or not all(isinstance(v, str) for v in raw_body_params):
            return None
        body_params = raw_body_params
    else:
        return None
    image = data.get("image_url")
    image_url = image if isinstance(image, str) and image.startswith("https://") else None
    raw_buttons = data.get("buttons")
    buttons = (
        raw_buttons
        if isinstance(raw_buttons, list) and all(isinstance(b, str) for b in raw_buttons)
        else []
    )
    raw_suffix = data.get("url_suffix")
    url_suffix = raw_suffix if isinstance(raw_suffix, str) and raw_suffix else None
    fallback = data.get("fallback_image_url")
    fallback_image_url = (
        fallback if isinstance(fallback, str) and fallback.startswith("https://") else None
    )
    raw_hi = data.get("body_params_hi")
    body_params_hi = (
        raw_hi
        if isinstance(raw_hi, dict)
        and all(isinstance(k, str) and isinstance(v, str) for k, v in raw_hi.items())
        else None
    )
    return TemplatePayload(
        template=fields["template"],
        language=fields["language"],
        body_params=body_params,
        image_url=image_url,
        buttons=buttons,
        url_suffix=url_suffix,
        fallback_image_url=fallback_image_url,
        body_params_hi=body_params_hi,
    )


def _meta_error_code(error: str | None) -> int | None:
    if not error:
        return None
    match = _META_CODE_RE.search(error)
    return int(match.group(1)) if match else None


# Outcome of processing one row, returned by send_one_outbound so each caller can count/branch
# without re-deriving the row's fate. RETRY covers both a transport error and a non-terminal Meta
# error (the row is bumped but stays queued for a later run_outbox_drain pass) — neither is a
# terminal count in the drain's summary, matching its pre-extraction behaviour.
OUTCOME_SENT = "sent"
OUTCOME_SUPPRESSED = "suppressed"
OUTCOME_UNDELIVERABLE = "undeliverable"
OUTCOME_FAILED = "failed"
OUTCOME_RETRY = "retry"


async def _mark_sent(c: Container, row: OutboundClaim, gid: str, wamid: str | None) -> None:
    """Terminal success write: mark the row sent (with wamid) and, for the order-confirmation
    family only, advance the mapping status. Shielded by the caller so a Meta-accepted send always
    records its wamid even under cancellation/timeout pressure from the surrounding request."""
    await c.ingest.mark_outbound_sent(row.id, wamid)
    # Only the order-confirmation family (original push + its 1-hour reminder) has anything to do
    # with order_mappings' confirm/cancel state machine. A fulfillment notification's `gid` here is
    # a FULFILLMENT gid, not an order gid -- writing it into order_mappings would be wrong even if
    # it happened to not error, so this is gated on the dedupe_key's own prefix family, not on
    # `gid`'s mere presence.
    if row.dedupe_key.startswith(_ORDER_CONFIRMATION_DEDUPE_PREFIXES):
        # B1: a prepaid order's template (prepaid_order) has no Confirm/Cancel component on the
        # WABA, so no tap will ever come -- mark it 'confirmed' straight away (owner decision). A
        # COD order stays 'template_sent' until a Confirm/Cancel tap. A missing is_cod (None)
        # defaults to the conservative 'template_sent', matching the prior unconditional behaviour.
        # The write is CONDITIONAL (advance_mapping_status_from, allowed only from pending/
        # template_sent) so a Confirm/Cancel tap that lands between the reminder's status check and
        # here can never be clobbered back to template_sent/confirmed by this post-send write.
        is_cod = await c.ingest.get_mapping_is_cod(gid)
        new_status = "confirmed" if is_cod is False else "template_sent"
        await c.ingest.advance_mapping_status_from(gid, new_status, _AWAITING_ANSWER_STATUSES)
        if row.dedupe_key.startswith("order_created:"):
            try:
                await c.ingest.set_address_due(gid, datetime.now(UTC) + ADDRESS_PROMPT_DELAY)
            except Exception as exc:  # scheduling the address prompt must never undo a sent push
                logger.warning("address prompt scheduling failed type=%s", type(exc).__name__)


_RESEND_TIMEOUT_ALERT = (
    "Thetavas bot: the {label} update to {phone} timed out twice at WhatsApp and was not sent "
    "again. Please check whether the customer received it."
)
_KIND_LABELS = {KIND_SHIPPED: "shipped", KIND_DELIVERED: "delivered"}


async def _alert_resend_timeout(
    c: Container, cfg: WhatsAppConfig, controls: AdminControls, phone: str, kind: str
) -> None:
    """One owner page for a resend that timed out again (the existing ops_alert_v2 path, under the
    same kill switch as every send). Never raises; logs carry no secret."""
    owner = controls.owner_alert_number
    if not owner:
        return
    if send_decision(controls.send_mode, controls.allowlist_phones, owner) == "suppress":
        return
    text = _RESEND_TIMEOUT_ALERT.format(label=_KIND_LABELS.get(kind, "order"), phone=phone)
    try:
        result = await send_ops_alert(c.http, cfg, owner, text)
    except WhatsAppSendError:
        logger.warning("resend-timeout owner alert failed to send (transport error)")
        return
    if not result.ok:
        logger.warning(
            "resend-timeout owner alert failed: status=%s error=%s",
            result.status_code,
            result.error,
        )


async def send_one_outbound(
    c: Container,
    cfg: WhatsAppConfig,
    controls: AdminControls,
    row: OutboundClaim,
    timeout: float | None = None,
    overall_timeout: float | None = None,
) -> str:
    """Run the full per-row send state machine for ONE claimed outbound row; return its outcome.

    The row is already in state ``processing`` (``claim_queued_outbound`` /
    ``claim_outbound_by_id`` flipped it atomically) by the time this function sees it — this
    function never re-reads or assumes ``state == 'queued'``.
    On success it calls ``mark_outbound_sent`` (``processing -> sent``); on a Meta-undeliverable
    code ``mark_outbound_undeliverable`` (``processing -> undeliverable``); on a transport/retryable
    error ``bump_outbound_attempt``, which moves the row ``processing -> queued`` (or ``failed`` at
    the attempt cap) so a LATER cron run can re-claim it — it is never left stuck in ``processing``.

    ``timeout`` overrides the WhatsApp call's per-request (httpx) timeout. When None (the cron-drain
    path) ``send_template``'s own generous default (20s) applies — a cron invocation has no <5s ack
    constraint. The inline order-confirmation send (``send_inline_outbound``) passes a SHORT httpx
    timeout so the Shopify webhook it runs inside stays well under Shopify's <5s ack budget.

    ``overall_timeout`` (set only by the inline path) bounds ONLY the Meta HTTP send via
    ``asyncio.wait_for`` — NOT the terminal DB writes, which run outside it and are shielded, so a
    Meta-accepted send always reaches ``mark_outbound_sent``. When set, a hung send raises
    ``TimeoutError`` and a transport error re-raises ``WhatsAppSendError``, both propagating to
    ``send_inline_outbound`` which records the row TERMINAL 'failed' (never requeued — Meta may
    already have accepted). When None (cron path) there is no wait_for and the transport error is
    split: a connect-phase failure (ConnectError/ConnectTimeout/PoolTimeout — nothing was written,
    so nothing reached Meta) is bumped back to ``queued`` for a future retry, while an ambiguous
    failure (read/write timeout, remote protocol error — the request may already be in flight) is
    written TERMINAL 'failed' and never resent.

    Nothing here mutates a Shopify order; the outbox only SENDS.
    """
    gid = _gid_from_dedupe_key(row.dedupe_key)
    if gid is None:
        # Corrupt dedupe_key -> terminal failure (max_attempts=1 flips it to 'failed'
        # immediately). Never reaches the sender, so the rest of the queue is unaffected.
        await c.ingest.bump_outbound_attempt(row.id, "bad_dedupe_key", max_attempts=1)
        return OUTCOME_FAILED

    decision = send_decision(controls.send_mode, controls.allowlist_phones, row.phone_e164)
    if decision == "suppress":
        await c.ingest.mark_outbound_suppressed(row.id)
        return OUTCOME_SUPPRESSED

    if row.dedupe_key.startswith("order_reminder:"):
        # C2: a reminder must not go out if the order was ANSWERED (confirmed / cancel_requested /
        # cancelled etc.) after this row was queued/claimed -- e.g. a Confirm/Cancel tap, or the
        # implicit confirm via the address-ok tap (C1), landing in the queued->drain race window.
        # Suppress ONLY on a status that is PRESENT and past 'template_sent' (the owner's explicit
        # answered-states list): a missing mapping (None) or a still-awaiting status (pending /
        # template_sent) is NOT a reason to drop a legitimately-queued reminder.
        try:
            status = await c.ingest.get_mapping_status(gid)
        except Exception as exc:
            logger.warning(
                "outbox drain: reminder status check failed for row %s: %s (retry queued)",
                row.id,
                type(exc).__name__,
            )
            await c.ingest.bump_outbound_attempt(row.id, "stale_check_error")
            return OUTCOME_RETRY
        if status is not None and status not in _AWAITING_ANSWER_STATUSES:
            logger.info(
                "outbox drain: reminder row %s suppressed (order already answered)", row.id
            )
            await c.ingest.mark_outbound_suppressed(row.id, STALE_SUPPRESS_CODE)
            return OUTCOME_SUPPRESSED

    template = _template_name(row.payload_json)
    kind = kind_of(row.dedupe_key)
    stale_check = needs_stale_check(kind, row.retry_count)
    if kind == LANG_RESEND_KIND:
        if template == V2_COD:
            try:
                awaiting = await _order_awaits_answer(c, row.phone_e164, gid)
            except Exception as exc:
                logger.warning(
                    "outbox drain: mapping check failed for row %s: %s (retry queued)",
                    row.id,
                    type(exc).__name__,
                )
                await c.ingest.bump_outbound_attempt(row.id, "stale_check_error")
                return OUTCOME_RETRY
            if not awaiting:
                logger.info("outbox drain: row %s (%s) suppressed as stale", row.id, kind)
                await c.ingest.mark_outbound_suppressed(row.id, STALE_SUPPRESS_CODE)
                return OUTCOME_SUPPRESSED
        original_kind = _LANG_RESEND_FULFILLMENT_KINDS.get(template)
        if original_kind is not None:
            kind = original_kind
            stale_check = True
    if stale_check:
        # A resend, or a proactive message: drop it if the order moved past it meanwhile.
        try:
            notify_state = await c.ingest.get_fulfillment_notify_state(gid)
        except Exception as exc:
            logger.warning(
                "outbox drain: stale check failed for row %s: %s (retry queued)",
                row.id,
                type(exc).__name__,
            )
            await c.ingest.bump_outbound_attempt(row.id, "stale_check_error")
            return OUTCOME_RETRY
        if is_stale_notification(kind, notify_state):
            logger.info("outbox drain: row %s (%s) suppressed as stale", row.id, kind)
            await c.ingest.mark_outbound_suppressed(row.id, STALE_SUPPRESS_CODE)
            return OUTCOME_SUPPRESSED

    payload = parse_payload(row.payload_json)
    if payload is None:
        # Observability (not new behaviour): a None parse is either a corrupt payload or a legacy
        # pre-deploy row (old order_confirmation_cod shape) that can no longer render on the WABA.
        # Both are terminally undeliverable by design — the old template is gone — but log the row
        # id (no payload contents: they may carry customer PII) so a post-deploy undeliverable
        # spike is grep-able in Vercel logs.
        logger.warning(
            "outbox drain: row %s marked undeliverable (bad/legacy payload shape)", row.id
        )
        await c.ingest.mark_outbound_undeliverable(row.id, "bad_payload")
        return OUTCOME_UNDELIVERABLE

    # buttons/body_params now come straight from the payload envelope (Task 1's generalization) --
    # no per-template string check here anymore. Any template with no Confirm/Cancel component on
    # the WABA (prepaid_order, order_shipped, order_delivered) simply carries an empty/absent
    # "buttons" list, which parse_payload already normalized to [].
    buttons = payload.buttons
    body_params = payload.body_params

    async def _send(header_image_url: str | None) -> SendResult:
        # Only pass `timeout` / `url_button_suffix` when set, so v1 payloads and the default (cron)
        # path keep send_template's own defaults untouched — the inline path passes a short httpx
        # timeout; a v2 URL-button template carries its AWB suffix.
        extra: dict[str, float | str] = {}
        if payload.url_suffix is not None:
            extra["url_button_suffix"] = payload.url_suffix
        if timeout is not None:
            extra["timeout"] = timeout
        coro = send_template(
            c.http,
            cfg,
            row.phone_e164,
            payload.template,
            payload.language,
            body_params,
            button_payloads=buttons,
            header_image_url=header_image_url,
            **extra,  # type: ignore[arg-type]
        )
        # Inline path only: bound the HTTP send with a REAL total-elapsed wait_for, so a connection
        # that hangs past the budget (beyond what the smaller httpx per-op timeout catches) cannot
        # hold the Shopify ack. This wraps ONLY the send — the terminal DB writes below run outside
        # it. A wait_for timeout raises TimeoutError, propagated to send_inline_outbound.
        if overall_timeout is not None:
            return await asyncio.wait_for(coro, overall_timeout)
        return await coro

    try:
        result = await _send(payload.image_url)
        # A stale/unfetchable header image (the merchant changed the product photo between
        # order-time and a later reminder replay) makes Meta reject the ENTIRE send with a media
        # code — but the MESSAGE itself is fine, only the header can't be fetched. Retry THIS row
        # once, immediately, WITHOUT the image so the customer still gets the confirmation, rather
        # than counting it as a failed attempt and eventually landing the row `failed` with no
        # message sent (Q19a). Guarded on `payload.image_url` so the image-less retry runs at most
        # once. The retry's result then flows through the SAME classification below.
        if (
            not result.ok
            and payload.image_url is not None
            and _meta_error_code(result.error) in _MEDIA_ERROR_CODES
        ):
            logger.warning(
                "outbox drain: row %s header image unfetchable (Meta media error); "
                "retrying with %s",
                row.id,
                "fallback image" if payload.fallback_image_url else "no image",
            )
            result = await _send(payload.fallback_image_url)
    except WhatsAppSendError as exc:
        # Inline path: any transport error is an AMBIGUOUS-acceptance case (Meta may have received
        # the request but we never read its response), so it must NOT be requeued. Re-raise so
        # send_inline_outbound records the row TERMINAL 'failed' instead of bumping (unchanged).
        if overall_timeout is not None:
            raise
        # Cron path, resend case (chat quality spec 2026-12-09): a shipped/delivered row requeued
        # ONCE after an inline timeout that TIMES OUT AGAIN here is terminal 'resend_timeout' with
        # one owner alert — never a third send. `not exc.connect_phase` is REQUIRED: ConnectTimeout
        # and PoolTimeout are httpx.TimeoutException subclasses but are connect_phase (nothing
        # reached Meta), so without the guard a resend whose connection never opened would falsely
        # page the owner — instead it falls through to the connect-phase arm below and is retried
        # silently. A non-timeout ambiguous failure also falls through, staying terminal like any
        # other ambiguous cron error (no third send, no resend_timeout code).
        if (
            is_resend(kind, row.retry_count)
            and isinstance(exc.__cause__, httpx.TimeoutException)
            and not exc.connect_phase
        ):
            await c.ingest.fail_outbound_if_processing(row.id, RESEND_TIMEOUT_CODE)
            logger.warning("outbox drain: resend of row %s timed out again (terminal)", row.id)
            await _alert_resend_timeout(c, cfg, controls, row.phone_e164, kind)
            return OUTCOME_FAILED
        # Cron path: split connect-phase from ambiguous. A connect-phase failure (ConnectError /
        # ConnectTimeout / PoolTimeout) never wrote the request, so nothing reached Meta -> retry is
        # safe: bump and move on, never abort the drain. The exception text carries no secret but is
        # not logged; the row id is enough to trace.
        if exc.connect_phase:
            logger.warning(
                "outbox drain: connect-phase transport error sending row %s (retry queued)", row.id
            )
            await c.ingest.bump_outbound_attempt(row.id, "transport_error")
            return OUTCOME_RETRY
        # Ambiguous transport failure (read/write timeout, remote protocol error, ...): the
        # request may already be in flight and Meta may have accepted it, so this row must NEVER be
        # resent. Write it TERMINAL 'failed' via the SAME guard + _inline_failure_code the inline
        # path uses, so both send paths agree ('inline_timeout' for a timeout, else 'inline_error').
        # fail_outbound_if_processing is a no-op on any non-'processing' row.
        failure_code = _inline_failure_code(exc)
        await c.ingest.fail_outbound_if_processing(row.id, failure_code)
        logger.warning(
            "outbox drain: ambiguous transport error sending row %s -> %s (terminal, not resent)",
            row.id,
            failure_code,
        )
        return OUTCOME_FAILED

    if result.ok:
        # The terminal success write runs OUTSIDE the wait_for (which bounded only the HTTP send)
        # and is shielded, so a Meta-accepted send always records its wamid + mapping status even
        # if the surrounding request is cancelled or the DB write overruns the inline budget.
        await asyncio.shield(_mark_sent(c, row, gid, result.wamid))
        return OUTCOME_SENT

    code = _meta_error_code(result.error)
    if code in UNDELIVERABLE_META_CODES:
        await c.ingest.mark_outbound_undeliverable(row.id, str(code))
        return OUTCOME_UNDELIVERABLE
    state = await c.ingest.bump_outbound_attempt(row.id, str(result.status_code))
    return OUTCOME_FAILED if state == "failed" else OUTCOME_RETRY


def _now_mono() -> float:
    return asyncio.get_running_loop().time()


async def run_outbox_drain(
    c: Container,
    *,
    time_budget: float = _DRAIN_TIME_BUDGET_SECONDS,
    send_timeout: float = _DRAIN_SEND_TIMEOUT_SECONDS,
) -> dict[str, object]:
    """Send a bounded batch of queued outbound rows; the scheduled ``outbox-retry-sweep`` entry.

    Picks up ONLY rows that are safe to (re)send: a never-attempted row (reminders, a row left
    queued because ``send_mode`` was ``off`` at ingest) and a row whose last attempt was a definite
    retryable failure (Meta 5xx / 429 / network error) that ``bump_outbound_attempt`` moved back to
    ``queued``. It can NEVER re-send a terminal row: an outcome-unknown inline send is written
    terminal ``failed``/``inline_timeout`` and an undeliverable Meta code is written
    ``undeliverable`` -- neither is ``queued``, so ``claim_queued_outbound`` never returns it. The
    send-error classification is the ONE in ``send_one_outbound`` (reused, not duplicated).

    ``time_budget`` is measured from the start of the run (before the sweeps): the two pincode
    sweeps stop starting rows once ``_SWEEP_BUDGET_SHARE`` of it is spent, and the send loop gates
    starting each row on the whole budget. ``send_timeout`` bounds each Meta call; the
    resulting ~61s worst-case run (see the two module constants) fits inside the function's
    maxDuration only once the owner sets maxDuration >= 70s. Both are overridable for tests; the
    cron entry uses the defaults.
    """
    controls = await load_controls(c.config)
    if controls.send_mode == "off":
        return {"drained": 0, "sent": 0, "suppressed": 0, "reason": "send_mode off"}
    cfg = await load_whatsapp_config(c.config)
    if cfg is None:
        return {"drained": 0, "error": "whatsapp not configured"}

    # Computed BEFORE the sweeps so the whole run (sweeps + sends) is measured from its start; the
    # pincode sweeps get their own earlier deadline so they can never starve the sends.
    started = _now_mono()
    deadline = started + time_budget
    sweep_deadline = started + time_budget * _SWEEP_BUDGET_SHARE

    address_result: dict[str, int] | None = None
    try:
        swept = await run_address_prompts(c)
        address_result = swept if swept["due"] else None
    except Exception as exc:  # the address sweep must never stop the drain from sending
        logger.warning("address prompt sweep failed type=%s", type(exc).__name__)

    pincode_result: dict[str, int] | None = None
    try:
        checked = await run_pincode_sweep(c, deadline=sweep_deadline)
        # Also reported when rows only wait for an empty directory (``unknown``); a loaded
        # directory with nothing due still leaves the result shape untouched.
        pincode_result = checked if checked["due"] or checked.get("unknown") else None
    except Exception as exc:  # the pincode sweep must never stop the drain from sending
        logger.warning("pincode sweep failed type=%s", type(exc).__name__)

    # After the flag sweep, so a warning queued here goes out in this same drain and a freshly
    # flagged order (its warning is due 2h10m later) is never warned in the tick that flagged it.
    warnings_result: dict[str, int] | None = None
    try:
        warned = await run_pincode_warnings(c, deadline=sweep_deadline)
        warnings_result = warned if warned["due"] or warned.get("unknown") else None
    except Exception as exc:  # the warning sweep must never stop the drain from sending
        logger.warning("pincode warning sweep failed type=%s", type(exc).__name__)

    rows = await c.ingest.claim_queued_outbound(limit=_CLAIM_LIMIT)
    sent = suppressed = failed = undeliverable = 0
    skipped_ids: list[int] = []
    for row in rows:
        # Per-run time budget backstop: once the wall-clock budget is spent, stop sending. Each
        # remaining claimed row was NEVER sent (its outcome is KNOWN), so it is RELEASED back to
        # 'queued' at end-of-run (see release_skipped_outbound below) for the next tick to re-claim
        # -- a deferral, never a drop and never a double-send. The bounded send_timeout keeps a
        # single hung Meta connection from blowing the budget between these checks.
        if _now_mono() >= deadline:
            skipped_ids.append(row.id)
            continue
        outcome = await send_one_outbound(c, cfg, controls, row, timeout=send_timeout)
        if outcome == OUTCOME_SENT:
            sent += 1
        elif outcome == OUTCOME_SUPPRESSED:
            suppressed += 1
        elif outcome == OUTCOME_UNDELIVERABLE:
            undeliverable += 1
        elif outcome == OUTCOME_FAILED:
            failed += 1
        # OUTCOME_RETRY: bumped but still queued -> not a terminal count, exactly as before.

    if skipped_ids:
        # Release the budget-skipped (claimed-but-never-sent) rows back to 'queued' so the next
        # tick re-claims them. Guarded on state = 'processing' in the store, so a row the send path
        # already moved terminal is never touched.
        await c.ingest.release_skipped_outbound(skipped_ids)

    result: dict[str, object] = {
        "drained": len(rows),
        "sent": sent,
        "suppressed": suppressed,
        "failed": failed,
        "undeliverable": undeliverable,
    }
    if skipped_ids:
        # Only surfaced when the budget actually curtailed the run, so the steady-state result dict
        # (and every existing exact-match assertion on it) is unchanged.
        result["skipped"] = len(skipped_ids)
    if address_result is not None:
        result["address_prompts"] = address_result
    if pincode_result is not None:
        result["pincode_checks"] = pincode_result
    if warnings_result is not None:
        result["pincode_warnings"] = warnings_result
    return result


def _inline_failure_code(exc: BaseException) -> str:
    """Classify a post-claim failure for last_error_code: 'inline_timeout' for a hung/timed-out
    send (the wait_for backstop or an httpx read/connect timeout), 'inline_error' for anything
    else. Both are TERMINAL and never requeued — Meta may already have accepted the message."""
    if isinstance(exc, TimeoutError):  # asyncio.wait_for backstop (asyncio.TimeoutError alias)
        return "inline_timeout"
    if isinstance(exc, WhatsAppSendError) and isinstance(exc.__cause__, httpx.TimeoutException):
        return "inline_timeout"
    return "inline_error"


async def send_inline_outbound(
    c: Container,
    outbound_id: int | None,
    timeout: float = _INLINE_SEND_TIMEOUT_SECONDS,
) -> str | None:
    """Send the JUST-QUEUED row inline within the OVERALL budget ``timeout`` (defaults to
    ``_INLINE_SEND_TIMEOUT_SECONDS``; a caller may pass a smaller budget, e.g. the fulfillment
    notification path). ``timeout`` is the wait_for budget bounding the Meta HTTP send; the httpx
    per-op timeout handed to the sender is a STRICTLY smaller fraction of it
    (``_INLINE_HTTP_TIMEOUT_RATIO``), so a slow-but-responding Meta surfaces as a typed send error
    before the wait_for backstop fires.

    Owner-directed reversal (ADR-001 amendment, 2026-08-15): the external scheduler that drove
    the outbox drain stopped working, so the primary confirmation send now happens inline in the
    Shopify ``orders/create`` webhook request — a genuine ``await`` before the ack, NOT a
    ``BackgroundTask``/``create_task`` (which do not reliably run after the response on Vercel's
    Python runtime). Shopify's ack is therefore legitimately delayed by the send, bounded by the
    budget to keep the handler under the <5s ack requirement.

    Concurrency safety: this operates ONLY on the single row ``ingest_order_created`` just wrote
    (``outbound_id``). It claims exactly that row by id (``queued -> processing``, the same atomic
    discipline as ``claim_queued_outbound``), so the still-available backstop
    ``/internal/jobs/outbox_drain`` can never also claim and double-send it. If the row is already
    claimed (a drain raced it) or not queued, ``claim_outbound_by_id`` returns None and nothing is
    sent.

    Terminal-state invariant (owner decision, 2026-12-01): after a successful claim NO exit path
    may leave the row in 'processing'. On a Meta-accepted send the shielded terminal write marks it
    'sent'; on a timeout/exception after the claim this records it TERMINAL 'failed' with
    last_error_code 'inline_timeout' (hung/timed-out send) or 'inline_error' (other) — NEVER
    requeued, EXCEPT (owner decision 2026-12-09) a ``fulfillment_shipped``/``fulfillment_delivered``
    row that timed out on its first attempt, which is requeued once
    (``requeue_inline_timeout_once``) for the drain; its resend is stale-checked, and a second
    timeout is terminal ``resend_timeout`` with one owner alert. ``order_confirmation`` is never
    requeued, since Meta may already have accepted the message and a resend would duplicate it. A
    genuine Meta error RESPONSE (a 5xx, not a timeout/exception) still flows through
    ``send_one_outbound``'s unchanged bump/undeliverable branches.

    Mirrors ``run_outbox_drain``'s guards: ``send_mode == 'off'`` leaves the row queued and sends
    nothing; the ``send_mode`` kill switch is otherwise enforced per-row inside
    ``send_one_outbound`` (``send_decision`` -> shadow/allowlist-miss suppress with zero Meta
    calls). Returns the per-row outcome (``OUTCOME_FAILED`` on a timeout/exception after the claim),
    or None when nothing was attempted (no fresh row / ``off`` / unconfigured / lost claim).

    Re-raises ``asyncio.CancelledError`` after a shielded best-effort terminal 'failed' write —
    cancellation must never be swallowed. Any other failure is handled in-place and never blocks
    the webhook's 200 ack to Shopify.
    """
    if outbound_id is None:
        return None
    try:
        controls = await load_controls(c.config)
        if controls.send_mode == "off":
            # Leave the row queued for the backstop drain, exactly as run_outbox_drain does.
            return None
        cfg = await load_whatsapp_config(c.config)
        if cfg is None:
            return None
        claim = await c.ingest.claim_outbound_by_id(outbound_id)
        if claim is None:
            return None
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        # Pre-claim setup failure (controls / config / the atomic claim itself). No row is in
        # 'processing' yet — claim_outbound_by_id is atomic, so it either returns a claimed row or
        # leaves the row untouched — so there is nothing to mark terminal. Swallow so a signed
        # webhook still 200-acks, exactly as before (never 500 a signed delivery).
        logger.warning(
            "inline outbox send setup failed for row %s: %s (ack unaffected)",
            outbound_id,
            type(exc).__name__,
        )
        return None
    http_timeout = timeout * _INLINE_HTTP_TIMEOUT_RATIO
    try:
        return await send_one_outbound(
            c,
            cfg,
            controls,
            claim,
            timeout=http_timeout,
            overall_timeout=timeout,
        )
    except asyncio.CancelledError:
        # The surrounding request task was cancelled (client disconnect / platform reclaim). Do a
        # SHIELDED best-effort terminal 'failed' write (a no-op if the shielded 'sent' write already
        # landed), then re-raise — never swallow cancellation.
        await asyncio.shield(c.ingest.fail_outbound_if_processing(claim.id, "inline_error"))
        raise
    except Exception as exc:
        code = _inline_failure_code(exc)
        if should_requeue_inline_timeout(kind_of(claim.dedupe_key), code, claim.retry_count):
            # Owner decision 2026-12-09: a timed-out shipped/delivered notification is requeued
            # ONCE for the drain (a rare duplicate is accepted). Shielded like the terminal write.
            if await asyncio.shield(c.ingest.requeue_inline_timeout_once(claim.id)):
                logger.warning(
                    "inline outbox send timed out for row %s; requeued once (ack unaffected)",
                    outbound_id,
                )
                return OUTCOME_RETRY
        # Timeout or any other post-claim error: write the row TERMINAL 'failed' (shielded, and a
        # no-op if a 'sent' write already landed) — NEVER requeue. The error type name carries no
        # secret; the row id + code are enough to trace. The webhook's 200 ack is unaffected.
        await asyncio.shield(c.ingest.fail_outbound_if_processing(claim.id, code))
        logger.warning(
            "inline outbox send failed for row %s: %s -> %s (ack unaffected)",
            outbound_id,
            type(exc).__name__,
            code,
        )
        return OUTCOME_FAILED
