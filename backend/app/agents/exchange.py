"""Size-exchange guide agent.

Checks eligibility (app/core/exchange_eligibility.py, computed in Python -- never by the
model), collects the requested size, and creates the exchange record itself once an eligible
order + size are established in conversation (owner-directed: no button-tap confirmation step,
see docs/superpowers/specs/2026-08-20-exchange-guide-agent-design.md's "Mutation-safety note").

Deliberately does NOT use the shared HANDOFF_JSON_CONTRACT from app/agents/base.py: this
agent's JSON reply needs a THIRD field (create_exchange) beyond reply/handoff, and this
session's own error_learnings.md documents exactly the bug class that risks -- a shared
fragment appended after a local instruction can silently override it. customer_support.py
already sets the precedent of writing its own self-contained handoff wording instead of the
shared contract; this agent follows the same precedent, one level further.
"""

import logging
import re
from datetime import UTC, datetime

from app.agents.base import (
    AgentContext,
    AgentReply,
    extract_json_blob,
    extract_reply_text,
    model_asked_for_handoff,
    personality_for,
)
from app.channels.copy import copy_for
from app.core.exchange_eligibility import check_exchange_eligibility
from app.core.exchange_models import ExchangeRequest
from app.core.size_change import SizeChangeFacts
from app.providers.base import Message, ProviderError
from app.shopify.models import AuthorizedOrder, Order
from app.store.base import ExchangeStore

logger = logging.getLogger(__name__)

_SYSTEM_TEMPLATE = """{personality}

The customer wants to exchange an item from their own order for a DIFFERENT SIZE. This store
does NOT offer a color or product exchange -- only a size exchange. If the customer asks for
anything other than a size change, tell them plainly that only size exchanges are available.

Below is each of the customer's orders and whether Thetavas' automated eligibility check
allows an exchange for it right now (delivered within the last 48 hours, order not
cancelled). This fact is already decided -- state the reason faithfully in the customer's own
language (English, Hindi, or Hinglish, per your instructions above), keeping the delivery date
and the 48-hour window exactly as given -- never recompute or guess the window yourself -- and
never offer an exchange for an order marked not eligible.

{order_context}

{size_change_guidance}Once you know BOTH which specific order the customer means AND the exact
size they want, confirm it back to them and describe this process in your own natural words (do
not copy this verbatim, keep your own warm tone):

1. We will initiate the return pickup -- our courier partner collects it within 1-2 business
   days.
2. Our Quality Check team inspects it: it must be unused, undamaged, with all original
   components. A used, torn, damaged, or incomplete item may not be eligible.
3. Once it passes inspection, we dispatch the replacement the SAME DAY.
4. The replacement arrives within 4-7 business days depending on location and courier -- you
   will get a tracking link once it ships.

{existing_requests}

Respond with STRICT JSON only, no other text:
{json_contract}

Only set "handoff" to true if the customer explicitly asks to speak with a person, or you
genuinely cannot help them with what you know -- never merely because one detail is still
missing. When you do set "handoff" to true, your reply must also tell the customer you are
connecting them with the team -- the flag alone tells them nothing, and it is what actually
brings a teammate into this chat. Set "handoff" to false on every reply you handle yourself.
Set "create_exchange" ONLY on the turn where you have confirmed BOTH a specific ELIGIBLE order
and the exact size the customer wants -- otherwise it must be null. Never set both "handoff"
and "create_exchange" together.
"""


# The reply contract WITHOUT the pre-dispatch size change (the feature is off, or not applicable):
# identical to what the agent used before the feature existed.
_JSON_CONTRACT = (
    '{"reply": "<your reply to the customer>", "handoff": <true or false>, "create_exchange": '
    '{"order_gid": "<the exact order gid from the list above>", "size": "<the exact size>"} or '
    "null}"
)
# The reply contract WITH the pre-dispatch size change field (only when the feature is on).
_JSON_CONTRACT_SIZE = (
    '{"reply": "<your reply to the customer>", "handoff": <true or false>, "create_exchange": '
    '{"order_gid": "<the exact order gid from the list above>", "size": "<the exact size>"} or '
    'null, "size_change": {"order_gid": "<the exact order gid from the list above>", '
    '"line": <the item number the customer chose, or null>, "size": "<the exact size>"} or null}'
)
# Added to the prompt only when the feature is on, for an order that has not shipped yet.
_SIZE_CHANGE_GUIDANCE = (
    'For an order marked "not dispatched yet" below, the customer MAY ask to change to a '
    "DIFFERENT SIZE of the SAME item before it ships. Do not say this is impossible and do not "
    "promise anything. Once you know which order and the exact size they want, reply with one "
    'short sentence (for example "Let me check that size for you.") and set "size_change" to '
    '{"order_gid": "<gid>", "line": <the item number the customer chose, or null>, '
    '"size": "<size>"}. The system then checks availability and asks the customer to confirm '
    "with a button -- you never confirm the change yourself. Never set both "
    '"create_exchange" and "size_change", and never set "size_change" for an order that is not '
    'marked "not dispatched yet".'
)

# Appended to an order's context line (feature on only) when the order has not shipped yet, so a
# size change before dispatch is still possible.
_NOT_DISPATCHED_MARKER = (
    " -- not dispatched yet: a size change before dispatch is possible "
    "(use size_change, never create_exchange)."
)


def _not_dispatched(order: Order) -> bool:
    """True when the order is live, unshipped and undelivered, so a size swap is still possible."""
    if order.cancelled_at is not None:
        return False
    if (order.fulfillment_status or "").upper() not in {"", "UNFULFILLED"}:
        return False
    return not any(f.delivered_at for f in order.fulfillments)


def _order_context_line(order: AuthorizedOrder, now: datetime, size_change_enabled: bool) -> str:
    eligibility = check_exchange_eligibility(order.order, now)
    status = "eligible" if eligibility.eligible else "NOT eligible"
    line = f"- order {order.order.name} (gid {order.order.gid}): {status} -- {eligibility.reason}"
    if size_change_enabled and _not_dispatched(order.order):
        line += _NOT_DISPATCHED_MARKER
    return line


def _order_context(orders: list[AuthorizedOrder], now: datetime, size_change_enabled: bool) -> str:
    if not orders:
        return "No order is linked to this WhatsApp number yet. Ask for their order number."
    return "\n".join(_order_context_line(o, now, size_change_enabled) for o in orders)


def _existing_request_line(request: ExchangeRequest) -> str:
    tracking = (
        f", return tracking: {request.return_tracking_url}" if request.return_tracking_url else ""
    )
    return (
        f"- order {request.order_name}: exchange to size {request.requested_size}, "
        f"status: {request.status}, requested {request.requested_at}{tracking}"
    )


def _existing_requests_block(requests: list[ExchangeRequest]) -> str:
    if not requests:
        return ""
    lines = "\n".join(_existing_request_line(r) for r in requests)
    return f"This customer's existing exchange requests, for status questions:\n{lines}"


_MAX_SIZE_LENGTH = 20

# A size is echoed verbatim back to the customer (size_change_same / size_change_unavailable), so
# the size_change size field is restricted to a conservative charset -- letters, digits, space and
# . + / - (covers "XL", "2XL", "38", "M/L", "Free Size") -- 1..20 chars. This blocks URLs, markup
# and the payload '|' delimiter so customer free text cannot smuggle a link or tag into the reply.
_SIZE_CHANGE_SIZE_RE = re.compile(r"[A-Za-z0-9 .+/-]{1,20}\Z")


def _validated_create_exchange(
    data: dict[str, object] | None,
    orders: list[AuthorizedOrder],
    existing_requests: list[ExchangeRequest],
    now: datetime,
) -> tuple[str, str, str] | None:
    """Re-derive (order_gid, order_name, size) ONLY if the model's claim checks out against
    real data -- never trust the model's own claim of eligibility or of which order/gid it
    means. Returns None on any mismatch. Every rejection of an ACTUAL create_exchange claim
    (as opposed to a turn that simply made none) is logged with its reason, so a customer
    told "done" by the model's own reply text never fails silently with zero operator-visible
    signal (final-review fix wave, finding 1)."""
    if data is None:
        return None
    raw = data.get("create_exchange")
    if not isinstance(raw, dict):
        return None
    order_gid = raw.get("order_gid")
    size = raw.get("size")
    if not isinstance(order_gid, str) or not isinstance(size, str):
        logger.warning(
            "exchange create_exchange rejected: order_gid/size not both strings (order_gid=%r)",
            order_gid,
        )
        return None
    stripped_size = size.strip()
    if not stripped_size or len(stripped_size) > _MAX_SIZE_LENGTH:
        logger.warning(
            "exchange create_exchange rejected for order %s: size blank or over %d chars",
            order_gid,
            _MAX_SIZE_LENGTH,
        )
        return None
    matching = next((o for o in orders if o.order.gid == order_gid), None)
    if matching is None:
        logger.warning("exchange create_exchange rejected: unknown order_gid %s", order_gid)
        return None
    if not check_exchange_eligibility(matching.order, now).eligible:
        logger.warning(
            "exchange create_exchange rejected for order %s: order not eligible",
            order_gid,
        )
        return None
    # Repeat-write guard: an eligible order stays eligible for the rest of its 48h window, so
    # without this ANY later turn where the model re-emits create_exchange (a "yes"/"confirm",
    # or the model re-reading its own prior confirmation from history) would pass every check
    # above again and insert a second row -- a real duplicate courier pickup. There is no
    # cancel-and-re-request flow in scope, so any existing request for this order, regardless
    # of status, blocks a new one (a qc_failed predecessor included -- owner decision: that is
    # terminal for this order's bot-driven flow, a human handles any further exchange on it).
    # Backed by a DB-level unique index too, schema.sql.
    if any(r.order_gid == matching.order.gid for r in existing_requests):
        logger.warning(
            "exchange create_exchange rejected for order %s: an exchange request already "
            "exists for it",
            order_gid,
        )
        return None
    return matching.order.gid, matching.order.name, stripped_size


def _validated_size_change(
    data: dict[str, object] | None, orders: list[AuthorizedOrder]
) -> SizeChangeFacts | None:
    """Re-derive the size-change FACTS from the model's claim, trusting only ids/size it could
    not invent: the order_gid must be one the sender already owns, the size is a short string
    with no payload delimiter, and the line (if given) is a positive integer. Anything else is
    dropped (logged). The LLM never decides eligibility -- that is the deterministic offer step.
    """
    if data is None:
        return None
    raw = data.get("size_change")
    if raw is None:
        return None
    if not isinstance(raw, dict):
        logger.warning("exchange size_change rejected: not an object")
        return None
    order_gid = raw.get("order_gid")
    if not isinstance(order_gid, str) or not any(o.order.gid == order_gid for o in orders):
        logger.warning("exchange size_change rejected: unknown or non-string order_gid")
        return None
    size = raw.get("size")
    if not isinstance(size, str):
        logger.warning("exchange size_change rejected for order %s: size not a string", order_gid)
        return None
    stripped = size.strip()
    if not _SIZE_CHANGE_SIZE_RE.fullmatch(stripped):
        logger.warning(
            "exchange size_change rejected for order %s: size blank, too long or has "
            "disallowed characters",
            order_gid,
        )
        return None
    line = raw.get("line")
    if line is None:
        line_value: int | None = None
    elif isinstance(line, bool) or not isinstance(line, int) or line < 1:
        logger.warning(
            "exchange size_change rejected for order %s: line is not a positive int or null",
            order_gid,
        )
        return None
    else:
        line_value = line
    return SizeChangeFacts(order_gid=order_gid, line=line_value, size=stripped)


async def run(context: AgentContext, exchanges: ExchangeStore) -> AgentReply:
    """Handle a size-exchange conversation: relay eligibility, collect the size, create the
    request once both are confirmed, and answer status questions from existing requests."""
    fallback = copy_for("error_fallback", context.language)
    now = datetime.now(UTC)
    enabled = context.size_change_enabled
    system_prompt = _SYSTEM_TEMPLATE.format(
        personality=personality_for(context),
        order_context=_order_context(context.orders, now, enabled),
        existing_requests=_existing_requests_block(context.exchange_requests),
        size_change_guidance=f"{_SIZE_CHANGE_GUIDANCE}\n\n" if enabled else "",
        json_contract=_JSON_CONTRACT_SIZE if enabled else _JSON_CONTRACT,
    )
    messages = [
        Message(role="system", content=system_prompt),
        *context.history,
        Message(role="user", content=context.user_text),
    ]
    try:
        result = await context.provider.complete(
            context.model,
            messages,
            context.api_key,
            context.timeout,
            extra_params=context.extra_params,
        )
    except ProviderError:
        return AgentReply(text=fallback)

    data = extract_json_blob(result.text)
    reply_text = extract_reply_text(result.text, fallback)
    handoff = model_asked_for_handoff(data)

    # Never write on a turn where the customer is shown the generic fallback reply -- a
    # completion with a usable create_exchange but a missing/blank reply would otherwise create
    # a record the customer was never told succeeded (a phantom write behind an error message).
    if reply_text != fallback:
        # Size-change facts (feature on only) win over create_exchange and write nothing here:
        # the deterministic offer step in core/conversation.py re-fetches the order, checks
        # availability and sends a Confirm button. The LLM never mutates.
        if enabled:
            facts = _validated_size_change(data, context.orders)
            if facts is not None:
                return AgentReply(text=reply_text, handoff=False, size_change=facts)
        validated = _validated_create_exchange(
            data,
            context.orders,
            context.exchange_requests,
            now,
        )
        if validated is not None:
            order_gid, order_name, size = validated
            try:
                await exchanges.create(order_gid, order_name, context.phone_e164, size)
            except Exception:
                # A store failure must not sacrifice the reply the model already composed for
                # this turn -- the customer still gets `reply_text`; whether the write actually
                # landed is unknown to them either way, same as any other silent-reject case
                # above. Logged (not swallowed) so it is operator-discoverable.
                logger.exception(
                    "exchange request write failed for order %s (%s)",
                    order_name,
                    order_gid,
                )
            else:
                # The admin panel only surfaces an exchange request by joining onto a MIRRORED
                # order (find_mirrored_orders_by_phone) -- but this agent resolves orders via
                # LIVE Shopify, not the mirror (see the mirror-first-breaks-eligibility error
                # learning), so a create can land for an order the mirror never ingested,
                # invisible to that view forever. Logging every successful create unconditionally
                # keeps it discoverable via log search regardless of mirror status (final-review
                # fix wave, finding 4).
                logger.info(
                    "exchange request created for order %s (%s)",
                    order_name,
                    order_gid,
                )

    return AgentReply(text=reply_text, handoff=handoff)
