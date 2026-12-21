from typing import Literal

from app.agents.base import extract_json_blob
from app.providers.base import LLMProvider, Message, ProviderError

Intent = Literal[
    "order_tracking",
    "product_search",
    "policy",
    "recommendations",
    "customer_support",
    "exchange",
    "address_change",
]

_INTENTS: tuple[Intent, ...] = (
    "order_tracking",
    "product_search",
    "policy",
    "recommendations",
    "customer_support",
    "exchange",
    "address_change",
)

_ROUTER_PROMPT = """Classify the customer's LATEST WhatsApp message into exactly one category.
Recent conversation history, if provided, is for context only -- classify the newest customer
message, using that context to resolve short or ambiguous replies (for example, a bare number
right after the bot asked for an order number is order_tracking, not customer_support; a plain
"yes" right after the bot offered something is about whatever was just offered).

- order_tracking: asking about an existing order -- its status, cancellation, tracking, or \
when it will arrive / how long delivery will take. A bare delivery-timing question or a short \
follow-up continuing an order conversation ("delivery", "when will it arrive", "how long", \
"any time") belongs here, NOT policy. A question about how much THEY must pay for an order they \
placed ("how much do I pay", "my COD amount", "kitna payment karna hai", "order total") belongs \
here too, not policy.
- product_search: asking whether a specific product/item/size/color is available, or to \
find something specific.
- policy: asking about GENERAL store policy -- return, exchange, or refund rules, COD \
availability (general COD policy only, never the amount of a specific order the customer \
placed), shipping charges, or whether the store ships to a place -- OR a customer stating \
they want to return an item with NO mention of damage/defect/wrong item (the store's answer to \
"I want to return this" IS the return policy itself: this bot does not process returns, only \
states whether one is possible). Never the delivery timing of an order the customer has already \
placed (that is order_tracking), never a customer who actually wants to exchange something from \
an order they placed for a different size (that is `exchange`), and never a report that an item \
arrived damaged, defective, or wrong (that is customer_support, since checking that needs \
photo/video proof this bot cannot yet collect).
- recommendations: asking what to buy, what goes well with something, or for suggestions or \
outfit ideas.
- exchange: the customer wants to actually exchange an item from THEIR OWN order for a \
different size (not just asking about the exchange policy in the abstract -- that is policy), \
OR is asking about the progress of an exchange they already requested ("where is my \
exchange", "exchange update") -- that is this too, not order_tracking. A report that an item \
arrived damaged, defective, or wrong is NOT this -- route those to customer_support instead, \
since checking that needs photo/video proof this bot cannot yet collect.
- address_change: the customer wants to change, correct or update the DELIVERY ADDRESS of an \
order they placed, OR is sending a new/corrected address (house number, street, city, state, \
pincode or phone for delivery), including a reply that gives the address right after the bot \
asked for it. A question about general shipping areas is policy, not this.
- customer_support: greetings, small talk, unclear messages, or explicitly asking for a \
human -- use this for anything that doesn't clearly fit the other six.

Respond with STRICT JSON only, no other text: {"intent": "<one of the seven categories above>"}
"""

# How many of the most recent history messages to include for classification context -- kept
# small on purpose (the design spec calls for "a fast classification call over the message plus
# a LITTLE recent history"): enough to resolve a short/ambiguous reply against what the bot just
# asked, without ballooning the router's prompt size or latency on every single turn.
_HISTORY_MESSAGES_FOR_ROUTING = 2


def _route_reasoning_effort(extra_params: dict[str, object] | None) -> dict[str, object] | None:
    """Return extra_params with reasoning_effort forced to 'low' for the cheap routing call.

    The effort budget may be a TOP-LEVEL litellm kwarg (Vertex) or nested inside ``extra_body``
    (nvidia_nim, which rejects a top-level reasoning_effort). Either way a fresh dict is returned
    so the caller's extra_params -- reused for the heavier specialist call -- is never mutated,
    nor is its nested extra_body dict. Providers with no reasoning_effort (or no extra_params)
    pass through unchanged (the same object)."""
    if extra_params is None:
        return None
    if "reasoning_effort" in extra_params:
        return {**extra_params, "reasoning_effort": "low"}
    body = extra_params.get("extra_body")
    if isinstance(body, dict) and "reasoning_effort" in body:
        return {**extra_params, "extra_body": {**body, "reasoning_effort": "low"}}
    return extra_params


async def classify_intent(
    provider: LLMProvider,
    model: str,
    api_key: str,
    user_text: str,
    *,
    history: list[Message] | None = None,
    timeout: float = 10.0,
    extra_params: dict[str, object] | None = None,
) -> Intent:
    """Classify one customer message into an Intent, using a little recent history to resolve
    short/ambiguous replies (a bare number right after the bot asked for an order number, a
    plain "yes" after an offer) that carry no signal in isolation. Any failure (provider error
    or an unparseable/unrecognized completion) degrades to customer_support -- the safe
    catch-all, never leaving a message unrouted."""
    # Classification is a cheap routing decision, not a reasoning task -- when the provider
    # carries a reasoning_effort budget (top-level for Vertex, nested in extra_body for
    # nvidia_nim), call the model at 'low', overriding the (heavier) setting the specialist
    # agents use. A fresh dict is built so the caller's extra_params, reused for the specialist
    # call, is never mutated. Providers without a reasoning_effort are passed through unchanged.
    extra_params = _route_reasoning_effort(extra_params)
    recent_history = (history or [])[-_HISTORY_MESSAGES_FOR_ROUTING:]
    messages = [
        Message(role="system", content=_ROUTER_PROMPT),
        *recent_history,
        Message(role="user", content=user_text),
    ]
    try:
        result = await provider.complete(
            model, messages, api_key, timeout, extra_params=extra_params
        )
    except ProviderError:
        return "customer_support"
    data = extract_json_blob(result.text)
    if data is None:
        return "customer_support"
    intent = data.get("intent")
    return intent if intent in _INTENTS else "customer_support"
