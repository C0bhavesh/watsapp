"""Typed "cancel" -> the existing two-phase cancel buttons (deterministic, never a mutation).

The v2 COD template has only a Confirm button and tells the customer to type *cancel*. This
module turns that typed word into buttons WITHOUT the LLM: ``is_cancel_request`` is a pure word
check, and ``offer_cancel`` resolves the sender's OWN orders (phone ownership via order_resolver,
re-fetched live from Shopify) and only ever SENDS buttons or a refusal. The only cancel mutation
stays the ``order:cancel:confirm:{gid}`` button tap in ``order_actions`` (Critical Rule 2).
"""

import logging
import unicodedata

from app.channels.copy import copy_for
from app.channels.whatsapp_config import WhatsAppConfig
from app.channels.whatsapp_sender import WhatsAppSendError, send_buttons, send_text
from app.core.order_resolver import resolve_by_phone
from app.deps import Container
from app.shopify.models import AuthorizedOrder

logger = logging.getLogger("app.core.cancel_offer")

# Exact words (case-folded, punctuation stripped) that mean "cancel": English, and the two common
# Devanagari spellings of the loanword plus the native Hindi word.
_CANCEL_WORDS = frozenset({"cancel", "कैंसल", "कैंसिल", "रद्द"})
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

    A negation ("don't cancel") still matches on purpose: the button step is the safety gate,
    and tapping "No, keep it" is harmless.
    """
    words = _words(text)
    return 0 < len(words) <= _MAX_WORDS and any(w in _CANCEL_WORDS for w in words)


def _newest_first(orders: list[AuthorizedOrder]) -> list[AuthorizedOrder]:
    # created_at is raw ISO-8601 from Shopify, so string order is time order; None sorts oldest.
    return sorted(orders, key=lambda a: a.order.created_at or "", reverse=True)


async def offer_cancel(c: Container, cfg: WhatsAppConfig, wa_id: str, lang: str) -> bool:
    """Answer a typed cancel request with buttons or a refusal. Never mutates.

    One eligible (COD, not dispatched, not cancelled) order -> the two-phase "are you sure?"
    buttons; several -> one pick button per order (``order:cancel:{gid}``, newest three), whose
    tap runs the normal two-phase flow; none -> the newest order's refusal (prepaid / dispatched /
    already cancelled), or not_found when the sender owns no order. Returns True when it answered
    the turn (the agent does not run).
    """
    # Imported here, not at module top: order_actions -> case_handover -> conversation, and
    # conversation imports this module, so a top-level import is a circular import.
    from app.core.order_actions import ask_cancel_confirmation, is_cancel_eligible

    orders = _newest_first(await resolve_by_phone(c.shopify, c.ingest, wa_id))
    eligible = [a for a in orders if is_cancel_eligible(a.order)]
    if len(eligible) > 1:
        buttons = [
            (f"order:cancel:{a.order.gid}", a.order.name[:_MAX_TITLE_CHARS])
            for a in eligible[:_MAX_BUTTONS]
        ]
        try:
            await send_buttons(c.http, cfg, wa_id, copy_for("cancel_pick_order", lang), buttons)
        except WhatsAppSendError:
            logger.warning("typed cancel: order picker send failed (transport)")
        return True
    if not orders:
        try:
            await send_text(c.http, cfg, wa_id, copy_for("not_found", lang))
        except WhatsAppSendError:
            logger.warning("typed cancel: not_found send failed (transport)")
        return True
    # The single eligible order gets the buttons; with none, the newest live (else newest) order
    # gets its exact refusal. ask_cancel_confirmation re-checks eligibility itself either way.
    live = [a for a in orders if not a.order.is_cancelled()]
    target = eligible[0] if eligible else (live or orders)[0]
    await ask_cancel_confirmation(c, cfg, wa_id, target, lang, target.order.gid)
    return True
