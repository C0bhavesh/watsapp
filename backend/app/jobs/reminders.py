"""Order-confirmation reminder sweep (Flow A, Q17).

If a customer received the ``cod_confirmation`` template and did not tap Confirm or Cancel
within 1 hour, resend the EXACT same template ONCE as a reminder — and never again for that order.

Design (reuses the existing outbox pipeline, adds no parallel machinery):
- Eligibility = a COD mapping (``is_cod = true``) still at status ``template_sent`` whose template
  was SENT between 1 and 24 hours ago. Prepaid orders are excluded in the store query
  (``find_stale_template_sent``): their template carries no Confirm/Cancel button, so no tap can
  ever arrive and a reminder would be pointless. The window is anchored on
  ``order_mappings.updated_at`` (the moment the drain stamped ``template_sent`` via
  ``set_mapping_status``), NOT ``created_at`` (webhook-ingest time) — otherwise a backlog flushed
  hours after ingest would be reminded the instant its template sends.
  The 24-hour ceiling stops a historically-unanswered order (mappings are kept indefinitely, client
  Q15) from being mass-reminded on the first run after this feature deploys. A Confirm/Cancel tap
  moves the status off ``template_sent`` (``core.order_actions``), so a tapped order is excluded
  automatically — no separate cancellation flag needed.
- The reminder starts from the ORIGINAL push's queued payload (``order_created:{gid}``) and, for a
  v2 payload carrying ``order_amount``, REBUILDS that amount from the stored mirror order so the
  resend shows the figure true NOW -- a partially-prepaid COD order reminds with the balance still
  due (e.g. ₹950), not the ₹1,049 total its first push captured before the balance-amount fix
  (Q17 recompute-at-send, owner decision 2026-12-24). This reads only the mirror ``orders`` row
  (``total_amount`` / ``total_outstanding`` / ``payment_gateway_names``), never a fresh Shopify
  fetch; a missing mirror row or an unparseable amount keeps the original payload unchanged.
- Exactly-once is the SAME UNIQUE ``dedupe_key`` guarantee the whole outbox relies on: the reminder
  is queued under ``order_reminder:{gid}`` with ``ON CONFLICT DO NOTHING``, so this sweep can run
  every tick (or overlap) and still queue at most one reminder per order — no "already reminded"
  flag. Once queued the row flows through the EXISTING atomic-claim -> ``send_one_outbound``
  pipeline unchanged; this job only QUEUES and never sends, so the ``send_mode`` kill switch stays
  enforced in one place (the drain).
"""

import json
import logging
from dataclasses import replace
from datetime import datetime, timedelta, timezone

from app.channels.v2_templates import format_amount
from app.deps import Container
from app.shopify.models import order_confirmation_amount, parse_amount
from app.store.base import OutboundDraft

logger = logging.getLogger(__name__)

# IST (UTC+5:30), computed without a tz dependency (pytz/zoneinfo). India has no DST, so a fixed
# offset is exact year-round.
_IST = timezone(timedelta(hours=5, minutes=30))

# Quiet window in IST: a reminder must never be queued between 22:00 (inclusive) and 08:00
# (exclusive) so a resend never lands late at night. Hardcoded by owner direction -- no admin
# control, no config key.
_QUIET_START_HOUR = 22
_QUIET_END_HOUR = 8

# 1 hour, per the owner-directed Q17 behaviour. A single reminder, then never again.
_REMINDER_THRESHOLD_MINUTES = 60
# 24-hour ceiling: never remind an order more than a day past its template-sent moment. Bounds the
# sweep so a mass of historically-unanswered mappings can't be reminder-blasted on first run.
_REMINDER_CEILING_MINUTES = 24 * 60

_ORIGINAL_PREFIX = "order_created:"
_REMINDER_PREFIX = "order_reminder:"


async def _in_current_language(c: Container, original: OutboundDraft) -> str:
    """Return the payload to remind with: a v2 payload is switched to Hindi when the customer's
    current preference is ``hi`` and the payload carries ``body_params_hi``. Anything else (v1,
    no Hindi params, preference not ``hi``, any read/parse failure) keeps the payload verbatim."""
    try:
        payload = json.loads(original.payload_json)
        template = payload.get("template")
        hindi = payload.get("body_params_hi")
        if not (isinstance(template, str) and template.startswith("v2_") and hindi):
            return original.payload_json
        if await c.ingest.get_customer_language(original.phone_e164) != "hi":
            return original.payload_json
        return json.dumps({**payload, "language": "hi", "body_params": hindi})
    except Exception as exc:  # fail soft: a language lookup must never block the reminder
        logger.warning("reminder language switch skipped: %s", type(exc).__name__)
        return original.payload_json


async def _with_recomputed_amount(c: Container, order_gid: str, payload_json: str) -> str:
    """Rebuild ``order_amount`` from the stored mirror order so a reminder shows the figure true
    NOW (Q17 recompute-at-send). Only a payload carrying ``order_amount`` in BOTH ``body_params``
    and ``body_params_hi`` is touched, using the SAME ``order_confirmation_amount`` rule the push
    applies (COD-by-gateway with a non-zero outstanding -> balance; else the total). A missing
    mirror row, a missing total, an unparseable amount, or any read/parse failure keeps the payload
    verbatim -- never a fresh Shopify fetch, never a blocked reminder."""
    try:
        payload = json.loads(payload_json)
        en = payload.get("body_params")
        hi = payload.get("body_params_hi")
        if not (isinstance(en, dict) and isinstance(hi, dict)):
            return payload_json
        if "order_amount" not in en or "order_amount" not in hi:
            return payload_json
        order = await c.ingest.get_mirrored_order(order_gid)
        if order is None or order.total is None:
            return payload_json
        raw = order_confirmation_amount(
            order.total.amount,
            order.total_outstanding,
            is_cod_by_gateway=order.is_cod_by_gateway(),
        )
        if parse_amount(raw) is None:
            return payload_json
        amount = format_amount(raw)
        return json.dumps(
            {
                **payload,
                "body_params": {**en, "order_amount": amount},
                "body_params_hi": {**hi, "order_amount": amount},
            }
        )
    except Exception as exc:  # fail soft: a recompute must never block the reminder
        logger.warning("reminder amount recompute skipped: %s", type(exc).__name__)
        return payload_json


def _now_ist() -> datetime:
    """Current wall-clock time in IST. Isolated so the quiet-hours guard is deterministically
    testable without patching the whole datetime module."""
    return datetime.now(_IST)


def _in_quiet_hours(now: datetime) -> bool:
    """True inside the 22:00 (inclusive) - 08:00 (exclusive) IST quiet window."""
    return now.hour >= _QUIET_START_HOUR or now.hour < _QUIET_END_HOUR


async def run_send_reminders(c: Container) -> dict[str, object]:
    # Quiet-hours guard: skip entirely (never touch the DB) during the IST night window so a
    # reminder resend never lands late at night.
    if _in_quiet_hours(_now_ist()):
        return {"swept": 0, "queued": 0, "skipped": "quiet_hours"}
    stale = await c.ingest.find_stale_template_sent(
        older_than_minutes=_REMINDER_THRESHOLD_MINUTES,
        max_age_minutes=_REMINDER_CEILING_MINUTES,
    )
    # Fetch every original push payload in ONE batched round-trip, not one query per stale row.
    originals = await c.ingest.find_outbound_by_dedupe_keys(
        [f"{_ORIGINAL_PREFIX}{m.order_gid}" for m in stale]
    )
    queued = 0
    for mapping in stale:
        gid = mapping.order_gid
        original = originals.get(f"{_ORIGINAL_PREFIX}{gid}")
        if original is None:
            # The original push row is gone (e.g. erased) — nothing to reuse; skip rather than
            # fabricate a payload.
            continue
        # Rebuild order_amount from the stored mirror order FIRST (Q17 recompute-at-send), then
        # switch the result to the customer's current language.
        recomputed = replace(
            original, payload_json=await _with_recomputed_amount(c, gid, original.payload_json)
        )
        reminder = replace(
            recomputed,
            dedupe_key=f"{_REMINDER_PREFIX}{gid}",
            payload_json=await _in_current_language(c, recomputed),
        )
        if await c.ingest.enqueue_outbound(reminder) is not None:
            queued += 1
    return {"swept": len(stale), "queued": queued}
