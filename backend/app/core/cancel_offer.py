"""Typed "cancel" -> the existing two-phase cancel buttons (deterministic, never a mutation).

The v2 COD template has only a Confirm button and tells the customer to type *cancel*. This
module turns that typed word into buttons WITHOUT the LLM: ``is_cancel_request`` is a pure word
check, and ``offer_cancel`` resolves the sender's OWN orders (phone ownership via order_resolver,
re-fetched live from Shopify) and only ever SENDS buttons or a refusal. The only cancel mutation
stays the ``order:cancel:confirm:{gid}`` button tap in ``order_actions`` (Critical Rule 2).
"""

import logging
import unicodedata
from collections.abc import Awaitable, Callable

from app.admin.controls import AdminControls
from app.channels.copy import copy_for
from app.channels.whatsapp_config import WhatsAppConfig
from app.core.case_triage import is_strong_threat_language, is_threat_language
from app.core.order_resolver import resolve_by_phone
from app.deps import Container
from app.shopify.errors import ShopifyError
from app.shopify.models import AuthorizedOrder

logger = logging.getLogger("app.core.cancel_offer")

# Exact words (case-folded, punctuation stripped) that mean "cancel": English, and the two common
# Devanagari spellings of the loanword plus the native Hindi word.
_CANCEL_WORDS = frozenset({"cancel", "कैंसल", "कैंसिल", "रद्द"})
# A "why" question ("mera order cancel kyu hua") is a question for the agent, not a request.
_WHY_WORDS = frozenset({"why", "kyu", "kyon", "kyun", "क्यों"})
# Longer messages are real sentences ("I cancelled my plans so ...") for the agent, not a command.
_MAX_WORDS = 8
# WhatsApp reply buttons: at most 3 per message, titles at most 20 characters.
_MAX_BUTTONS = 3
_MAX_TITLE_CHARS = 20


def _words(text: str) -> list[str]:
    # Punctuation/symbols become spaces (Unicode-aware, so the Devanagari danda goes too). Not
    # str.isalnum/\w: Devanagari vowel signs are combining marks and would split "कैंसल" apart.
    cleaned = "".join(
        " " if unicodedata.category(ch).startswith(("P", "S")) else ch for ch in text.casefold()
    )
    return cleaned.split()


def is_cancel_request(text: str) -> bool:
    """True for a short message (<= 8 words) containing the exact word cancel/कैंसल/कैंसिल/रद्द.

    Questions ("?" or a why-word) and threat language go to the agent / case flow instead (owner
    decision 2026-12-15). A negation ("don't cancel") still matches on purpose: the button step
    is the safety gate, and tapping "No, keep it" is harmless.
    """
    words = _words(text)
    if not 0 < len(words) <= _MAX_WORDS or not any(w in _CANCEL_WORDS for w in words):
        return False
    if "?" in text or any(w in _WHY_WORDS for w in words):
        return False
    return not (is_threat_language(text) or is_strong_threat_language(text))


def _newest_first(orders: list[AuthorizedOrder]) -> list[AuthorizedOrder]:
    # created_at is raw ISO-8601 from Shopify, so string order is time order; None sorts oldest.
    return sorted(orders, key=lambda a: a.order.created_at or "", reverse=True)


def _prepaid_cancel_alert(order_name: str) -> str:
    """Owner page for a prepaid typed-cancel hand-over (B2). Names the order by its internal Shopify
    name ONLY -- no customer address, phone or email -- so the owner knows which order to cancel
    manually."""
    return (
        f"Prepaid cancel request for order {order_name}. The bot cannot cancel a prepaid order; "
        "please review and cancel it manually."
    )


def _prepaid_dispatched_alert(order_name: str) -> str:
    """Owner page for a DISPATCHED prepaid order where the customer insists on cancelling (owner
    decision 2026-12-22). Names the order by its internal Shopify name ONLY -- no customer address,
    phone or email."""
    return (
        f"Prepaid order {order_name} already dispatched, customer insists on cancel. "
        "Please review."
    )


# Audit action recorded on the FIRST typed cancel of an already-dispatched prepaid order. Its
# presence on a later typed cancel for the same order is the "customer insists" signal (owner
# decision 2026-12-22) -- no new state, reusing the durable order_actions audit keyed on the gid,
# so it survives interleaved messages and is read back across turns.
_PREPAID_DISPATCHED_REFUSAL_ACTION = "cancel_prepaid_dispatched"


async def _prepaid_dispatched_insisted(c: Container, order_gid: str) -> bool:
    """True when this dispatched prepaid order was already refused once (so a repeat typed cancel is
    the customer insisting). Reads the order_actions audit by gid. A store read failure returns
    False -- fail to the plain refusal, never a spurious hand-over on a read error."""
    try:
        actions = await c.ingest.find_order_actions_by_order_gid(
            order_gid, _PREPAID_DISPATCHED_REFUSAL_ACTION
        )
    except Exception as exc:
        logger.warning("prepaid dispatched insist lookup failed type=%s", type(exc).__name__)
        return False
    return len(actions) > 0


async def _record_prepaid_dispatched_refusal(c: Container, order_gid: str, wa_id: str) -> None:
    """Record the first dispatched-prepaid refusal so a later typed cancel for the same order is
    seen as an insist. Best-effort: a write failure only means a repeat may refuse again (safe),
    never a crash -- and it is NOT re-recorded on the insist path, so no per-message growth."""
    try:
        await c.ingest.record_order_action(
            order_gid, _PREPAID_DISPATCHED_REFUSAL_ACTION, wa_id, None, "refused", None
        )
    except Exception as exc:
        logger.warning("prepaid dispatched refusal record failed type=%s", type(exc).__name__)


async def offer_cancel(
    c: Container,
    cfg: WhatsAppConfig,
    wa_id: str,
    lang: str,
    *,
    controls: AdminControls | None = None,
    before_send: Callable[[], Awaitable[None]] | None = None,
) -> bool:
    """Answer a typed cancel request with buttons, a human hand-over, or a refusal. Never mutates.

    One eligible (COD, not dispatched, not cancelled) order -> the two-phase "are you sure?"
    buttons naming the order; several -> one pick button per order (``order:cancel:{gid}``,
    newest three), whose tap runs the normal two-phase flow; an UNDISPATCHED prepaid order -> the
    request is handed to a human (``hand_over_to_team``) who cancels it manually, with a fixed ack
    (the bot never cancels a prepaid order itself, B2); a DISPATCHED prepaid order -> the first
    request only refuses (naming the order), and a repeat (the customer insisting) hands the case
    to a human with a 48-hour-reply ack (owner decision 2026-12-22); other non-eligible -> the
    newest order's named refusal (dispatched / already cancelled), or not_found when none owned.

    Returns True when it answered the turn (the agent does not run). Returns False -- having sent
    nothing and without calling ``before_send`` -- when Shopify failed during resolution (full or
    partial outage), so the caller lets the agent answer instead of deciding on missing orders.
    ``controls`` (always supplied by the live conversation caller) is required only for the prepaid
    hand-over; ``before_send`` runs once, after resolution and before the first send (the caller
    marks the batch answered there).
    """
    # Imported here, not at module top: order_actions -> case_handover -> conversation, and
    # conversation imports this module, so a top-level import is a circular import.
    from app.core.order_actions import (
        ask_cancel_confirmation,
        is_cancel_eligible,
        safe_send_buttons,
        safe_send_text,
    )

    try:
        resolved = await resolve_by_phone(c.shopify, c.ingest, wa_id, strict=True)
    except ShopifyError:
        logger.warning("typed cancel: Shopify unavailable during resolution; agent answers")
        return False
    orders = _newest_first(resolved)
    eligible = [a for a in orders if is_cancel_eligible(a.order)]
    if before_send is not None:
        await before_send()
    if len(eligible) > 1:
        buttons = [
            (f"order:cancel:{a.order.gid}", a.order.name[:_MAX_TITLE_CHARS])
            for a in eligible[:_MAX_BUTTONS]
        ]
        await safe_send_buttons(c, cfg, wa_id, copy_for("cancel_pick_order", lang), buttons)
        return True
    if not orders:
        await safe_send_text(c, cfg, wa_id, copy_for("not_found", lang))
        return True
    # The single eligible order gets the buttons; with none, the newest live (else newest) order
    # gets its exact refusal. ask_cancel_confirmation re-checks eligibility itself either way.
    live = [a for a in orders if not a.order.is_cancelled()]
    target = eligible[0] if eligible else (live or orders)[0]
    if (
        controls is not None
        and not target.order.is_cancelled()
        and not target.order.is_cod_by_gateway()
    ):
        # A prepaid order is never cancellable by the bot and its template has no Cancel button, so
        # a typed cancel is NEVER an LLM/bot mutation (Critical Rule 2). Imported here for the same
        # circular-import reason as the order_actions import above (case_handover -> conversation
        # -> this module).
        from app.core.case_handover import hand_over_to_team

        order = target.order
        if order.is_dispatched():
            # A dispatched prepaid order (owner decision 2026-12-22): the FIRST typed cancel only
            # refuses (naming the order) and records that refusal; a later typed cancel for the
            # same order is the customer INSISTING, which hands the case to a human who replies
            # within 48 h. The insist signal is the durable order_actions refusal row (keyed on the
            # gid), so interleaved messages don't matter and hand_over_to_team pages the owner only
            # on the first (newly-opened) case -- not on every repeat.
            if await _prepaid_dispatched_insisted(c, order.gid):
                await hand_over_to_team(
                    c,
                    cfg,
                    controls,
                    wa_id,
                    lang,
                    owner_alert_text=_prepaid_dispatched_alert(order.name),
                )
                await safe_send_text(
                    c,
                    cfg,
                    wa_id,
                    copy_for("cancel_dispatched_handoff", lang).format(order_name=order.name),
                )
            else:
                await _record_prepaid_dispatched_refusal(c, order.gid, wa_id)
                await safe_send_text(
                    c,
                    cfg,
                    wa_id,
                    copy_for("cancel_too_late_named", lang).format(order_name=order.name),
                )
            return True
        # B2: an undispatched prepaid order is handed to a human to cancel manually, with the fixed
        # ack. hand_over_to_team opens/reuses a support case and pages the owner; it sends nothing
        # to the customer, so we send the ack ourselves.
        await hand_over_to_team(
            c, cfg, controls, wa_id, lang, owner_alert_text=_prepaid_cancel_alert(order.name)
        )
        await safe_send_text(c, cfg, wa_id, copy_for("cancel_prepaid_handoff", lang))
        return True
    await ask_cancel_confirmation(c, cfg, wa_id, target, lang, target.order.gid, named=True)
    return True
