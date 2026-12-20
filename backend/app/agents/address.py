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

_SYSTEM_TEMPLATE = """{personality}

The customer may want to change or correct the DELIVERY ADDRESS of an order they placed. Their
orders are listed below as: order name | gid | shipping status. You are NOT given their current
address or phone, so never guess or repeat one -- only extract what the customer typed.

{order_context}

- If the customer wants to change or correct a delivery address but has not yet stated the
  details, ask for whatever is missing in one short sentence.
- Once the message states address details, extract ONLY the fields the customer actually stated
  into "address_change": {{"order_gid": "<exact gid from the list>", "address1": str or null,
  "address2": str or null, "city": str or null, "state": str or null, "pincode": str or null,
  "phone": str or null}}. Use null for every field they did not state.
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
    if order.cancelled_at is not None:
        return "cancelled"
    if (order.fulfillment_status or "").upper() in {"", "UNFULFILLED"}:
        return "not yet shipped"
    return "already shipped"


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
    if any(unicodedata.category(ch).startswith("C") for ch in collapsed):
        return False
    return collapsed


def _validated_address_change(
    data: dict[str, object] | None, orders: list[AuthorizedOrder]
) -> AddressChangeFacts | None:
    """Re-derive the address FACTS from the model's claim; any doubt drops them. Logs the reason
    type only, never the customer's text."""
    if data is None:
        return None
    raw = data.get("address_change")
    if raw is None:
        return None
    if not isinstance(raw, dict):
        logger.warning("address_change rejected: not an object")
        return None
    order_gid = raw.get("order_gid")
    if not isinstance(order_gid, str) or not any(o.order.gid == order_gid for o in orders):
        logger.warning("address_change rejected: unknown or non-string order_gid")
        return None
    cleaned: dict[str, str | None] = {}
    for name in _FIELDS:
        value = _clean_field(name, raw.get(name))
        if value is False:
            logger.warning("address_change rejected: unsafe value in field %s", name)
            return None
        cleaned[name] = value if isinstance(value, str) else None
    changes = AddressChanges(**cleaned)
    if changes.is_empty():
        logger.warning("address_change rejected: no field survived")
        return None
    return AddressChangeFacts(order_gid=order_gid, changes=changes)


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
    facts = _validated_address_change(data, context.orders)
    return AgentReply(text=reply_text, handoff=handoff, address_change=facts)
