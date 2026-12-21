"""Address-change agent: the model only reports FACTS (which order + the fields the customer typed).

It never sees the order's current address or phone, never says the address "has been changed" and
never mutates anything: core/address_flow.py re-fetches the order live, ownership-checks it,
read-backs the merged address and only a deterministic button tap commits it.
"""

import logging
import unicodedata

from app.agents.base import (
    AgentContext,
    AgentReply,
    extract_json_blob,
    extract_reply_text,
    model_asked_for_handoff,
    personality_for,
)
from app.channels.copy import copy_for
from app.core.address_flow import AddressChangeFacts
from app.core.address_rules import AddressChanges
from app.providers.base import Message, ProviderError
from app.shopify.models import AuthorizedOrder, Order

logger = logging.getLogger(__name__)

_FIELDS = ("address1", "address2", "city", "state", "pincode", "phone")
_MAX_LENGTH = 120
_MAX_LENGTH_BY_FIELD = {"pincode": 12, "phone": 20}
# Zero-width (non-)joiner: format characters Indic scripts need; every other control / format
# character (bidi overrides, zero-width space, BOM, NUL) is refused.
_JOINERS = frozenset("\u200c\u200d")
_JOINER_FIELDS = frozenset({"address1", "address2", "city", "state"})

_SYSTEM_TEMPLATE = """{personality}

The customer may want to change or correct the DELIVERY ADDRESS of an order they placed. Their
orders are listed below as: order name | gid | shipping status. You are NOT given their current
address or phone, so never guess or repeat one -- only extract what the customer typed.

{order_context}

- As soon as the customer wants to change or correct a delivery address, set "address_change"
  to {{"order_gid": "<exact gid from the list>", "address1": str or null, "address2": str or
  null, "city": str or null, "state": str or null, "pincode": str or null, "phone": str or
  null}}, even when they have not stated any details yet (then every field is null). Fill ONLY
  the fields the customer actually stated; use null for every field they did not state.
- Include every field the customer stated for THIS change across the recent conversation (the
  earlier messages above too), not only the latest message.
- Write "state" in English (for example Gujarat), even if the customer wrote it in another
  script or language.
- Never say the address "has been changed" or "updated": the system will show the new address
  and ask the customer to confirm with a button.
- If there is more than one order and the customer did not say which, ask which order and do not
  set "address_change".
- Set "address_change" to null for everything else.

Respond with STRICT JSON only, no other text:
{{"reply": "<your reply to the customer>", "handoff": false, "complaint_kind": null,
"address_change": <the object above or null>}}
"""


def _status(order: Order) -> str:
    if order.is_cancelled():
        return "cancelled"
    if order.is_dispatched():
        return "already shipped"
    return "not yet shipped"


def _order_context(orders: list[AuthorizedOrder]) -> str:
    if not orders:
        return "No order is linked to this WhatsApp number yet. Ask for their order number."
    return "\n".join(f"{o.order.name} | {o.order.gid} | {_status(o.order)}" for o in orders)


def _clean_field(name: str, value: object) -> str | None | bool:
    """Collapse whitespace and bound one field. Returns the clean string, None when the field is
    unset or blank (dropped), or False when the value is unsafe (the whole object is rejected)."""
    if value is None:
        return None
    if not isinstance(value, str):
        return False
    collapsed = " ".join(value.split())
    if not collapsed:
        return None
    if len(collapsed) > _MAX_LENGTH_BY_FIELD.get(name, _MAX_LENGTH):
        return False
    allowed = _JOINERS if name in _JOINER_FIELDS else frozenset()
    if any(unicodedata.category(ch).startswith("C") and ch not in allowed for ch in collapsed):
        return False
    return collapsed


def _validated_address_change(
    data: dict[str, object] | None, orders: list[AuthorizedOrder]
) -> tuple[AddressChangeFacts | None, bool]:
    """Re-derive the address FACTS from the model's claim; any doubt drops them. Returns
    (facts, replace_reply): replace_reply is True only when the object itself is bad (non-object or
    an unsafe field value), so the model's wording is swapped for the fixed resend copy. An unknown
    / missing gid keeps the model's own (clarifying) reply. Logs the reason type only."""
    if data is None:
        return None, False
    raw = data.get("address_change")
    if raw is None:
        return None, False
    if not isinstance(raw, dict):
        logger.warning("address_change rejected: not an object")
        return None, True
    order_gid = raw.get("order_gid")
    if not isinstance(order_gid, str) or not any(o.order.gid == order_gid for o in orders):
        logger.warning("address_change rejected: unknown or non-string order_gid")
        return None, False
    cleaned: dict[str, str | None] = {}
    for name in _FIELDS:
        value = _clean_field(name, raw.get(name))
        if value is False:
            logger.warning("address_change rejected: unsafe value in field %s", name)
            return None, True
        cleaned[name] = value if isinstance(value, str) else None
    # A gid-only object (no field stated yet) is valid: core/address_flow.py runs the cancelled /
    # dispatched checks and otherwise asks the customer for the address.
    changes = AddressChanges(**cleaned)
    return AddressChangeFacts(order_gid=order_gid, changes=changes), False


async def run(context: AgentContext) -> AgentReply:
    """Reply to an address-change message and report the typed address fields as facts."""
    fallback = copy_for("error_fallback", context.language)
    system_prompt = _SYSTEM_TEMPLATE.format(
        personality=personality_for(context),
        order_context=_order_context(context.orders),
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
    if reply_text == fallback:
        return AgentReply(text=reply_text, handoff=handoff)
    facts, replace_reply = _validated_address_change(data, context.orders)
    if replace_reply:
        # The object carried an unsafe/invalid value: never pass the model's wording on (it may
        # say "updated"); ask for the address again with fixed copy. A clarifying reply (unknown
        # gid, no linked orders) passes through, otherwise the customer would loop forever.
        reply_text = copy_for("address_send_new", context.language)
    return AgentReply(text=reply_text, handoff=handoff, address_change=facts)
