"""The pre-dispatch size-change offer step.

After the exchange agent reports FACTS (which order/line + requested size), this re-fetches the
order LIVE, re-checks ownership (``resolve_by_gid``), decides eligibility deterministically, and
builds the Confirm / Keep button message. The LLM never reaches here, and nothing is mutated:
the only mutation happens later, on the deterministic Confirm tap (``core/order_actions.py``).

Pure of adapters: it imports only Protocol/value types, the pure ``core/size_change`` rules and
``resolve_by_gid`` -- never ``app.store.memory``/``postgres``.
"""

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

from app.channels.copy import copy_for
from app.channels.shopify_orders import choose_language
from app.core.order_resolver import resolve_by_gid
from app.core.size_change import (
    SIZE_CHANGE_ACTION,
    SizeChangeFacts,
    SizeChangeReason,
    decide_size_change,
    disposition_for,
    encode_keep_payload,
    encode_size_payload,
    live_lines,
    other_option_values,
    size_of_variant,
)
from app.shopify.errors import ShopifyError
from app.shopify.models import LineItem, Order, ProductVariantInfo

if TYPE_CHECKING:
    from app.store.base import IngestStore

logger = logging.getLogger("app.core.size_change_flow")


@dataclass(frozen=True)
class SizeOutcome:
    text: str
    handoff: bool = False
    buttons: tuple[tuple[str, str], ...] | None = None


class _Shopify(Protocol):
    async def get_order(self, gid: str) -> Order | None: ...
    async def find_order_by_name(self, raw_name: str) -> Order | None: ...
    async def find_customer_orders_by_phone(self, phone_e164: str) -> list[Order]: ...
    async def get_product_variants(self, product_gid: str) -> list[ProductVariantInfo]: ...


async def prior_size_edit(ingest: "IngestStore", order_gid: str) -> bool:
    """True when a size change was already started/committed for this order (one edit per order).

    Keyed on the ORDER + action across EVERY actor (not the tapper's wa_ids): a second authorised
    phone (buyer vs shipping) or a high-activity number's 100-row actor window could otherwise miss
    the started/ok row and wrongly allow a second edit. A store failure returns True -- fail closed:
    never offer/commit a second edit when the audit trail cannot be read.
    """
    try:
        actions = await ingest.find_order_actions_by_order_gid(order_gid, SIZE_CHANGE_ACTION)
    except Exception as exc:
        logger.warning(
            "size-change prior-edit lookup failed type=%s (failing closed)", type(exc).__name__
        )
        return True
    return any(entry.result in {"started", "ok"} for entry in actions)


def _product_label(title: str, old_variant: ProductVariantInfo | None) -> str:
    """ "Kurta (Black)" -- the line title with the fixed (non-size) options folded in."""
    values = other_option_values(old_variant) if old_variant is not None else ()
    return f"{title} ({', '.join(values)})" if values else title


def _ask_which(lines: list[LineItem], language: str) -> SizeOutcome:
    items = "\n".join(f"{i}. {ln.title} ({ln.variant_title})" for i, ln in enumerate(lines, 1))
    return SizeOutcome(copy_for("size_change_ask_which", language).format(items=items))


def _case(reason: SizeChangeReason, size: str, language: str) -> SizeOutcome:
    if reason == "size_unavailable":
        return SizeOutcome(
            copy_for("size_change_unavailable", language).format(new=size), handoff=True
        )
    return SizeOutcome(copy_for("size_change_not_possible", language), handoff=True)


async def evaluate_size_change(
    shopify: _Shopify,
    ingest: "IngestStore",
    wa_id: str,
    facts: SizeChangeFacts,
    language: str,
    *,
    preferred: str | None = None,
) -> SizeOutcome:
    """Re-fetch the order live, decide eligibility, and build the Confirm / Keep offer (or the
    fixed too-late / cancelled / same-size / case reply). Sends nothing itself.

    ``preferred`` is the customer's stored Hindi/English choice; it wins over the order locale."""
    try:
        auth = await resolve_by_gid(shopify, wa_id, facts.order_gid)
    except ShopifyError as exc:
        # resolve_by_gid does a LIVE order read; a ShopifyError here degrades the same consistent
        # way as the variants read below (handoff reply), logged by type name only -- never a crash.
        logger.warning("size-change order read failed type=%s", type(exc).__name__)
        return SizeOutcome(copy_for("size_change_failed", language), handoff=True)
    if auth is None:
        # Not owned or missing: reveal nothing, open nothing (same non-enumerable refusal as a tap).
        return SizeOutcome(copy_for("not_found", language))
    order = auth.order
    # Render the offer in the same language the Confirm tap replies in (dispatch_button: the
    # customer's stored preference, else choose_language(order.customer_locale, default)), so the
    # offer and the tap reply never land in two different languages.
    language = preferred or choose_language(order.customer_locale, language)
    lines = live_lines(order)

    if facts.line is None:
        if len(lines) == 1:
            line = lines[0]
        elif not lines:
            return _case("line_unknown", facts.size, language)
        else:
            return _ask_which(lines, language)
    elif 1 <= facts.line <= len(lines):
        line = lines[facts.line - 1]
    else:
        return _ask_which(lines, language)

    if line.product_gid is None:
        return _case("no_size_option", facts.size, language)
    try:
        variants = await shopify.get_product_variants(line.product_gid)
    except ShopifyError as exc:
        logger.warning("size-change variants read failed type=%s", type(exc).__name__)
        return SizeOutcome(copy_for("size_change_failed", language), handoff=True)

    prior = await prior_size_edit(ingest, order.gid)
    decision = decide_size_change(order, line, facts.size, variants, prior)
    disposition = disposition_for(decision.reason)

    if disposition == "offer":
        target = decision.target
        if target is None or line.gid is None or line.variant_gid is None:
            # Defensive: a genuine "ok" always carries these. Fail safe to a case.
            return _case("no_size_option", facts.size, language)
        old_variant = next((v for v in variants if v.gid == line.variant_gid), None)
        text = copy_for("size_change_ask", language).format(
            order=order.name,
            product=_product_label(line.title, old_variant),
            old=decision.old_size,
            new=size_of_variant(target) or facts.size,
        )
        # encode_size_payload raises ValueError if a gid holds the reserved '|' or the id exceeds
        # 256 chars. It is NOT caught here: it propagates out of this offer step (called inside
        # _agent_reply) and is caught by core/conversation.py's agent-dispatch wrapper, which
        # degrades the turn to the generic error_fallback reply -- never a crash or a half-built
        # offer. (send_buttons also raises ValueError, but only for >3 buttons or an over-long
        # title; this offer always passes exactly 2 fixed, short-title buttons, so that guard
        # cannot fire on the size-change path.)
        buttons = (
            (
                encode_size_payload(order.gid, line.gid, line.variant_gid, target.gid),
                copy_for("size_change_confirm_title", language),
            ),
            (encode_keep_payload(order.gid), copy_for("size_change_keep_title", language)),
        )
        return SizeOutcome(text=text, buttons=buttons)
    if disposition == "too_late":
        return SizeOutcome(copy_for("size_change_too_late", language))
    if disposition == "cancelled":
        return SizeOutcome(copy_for("already_cancelled", language))
    if disposition == "same_size":
        return SizeOutcome(copy_for("size_change_same", language).format(new=facts.size))
    return _case(decision.reason, facts.size, language)
