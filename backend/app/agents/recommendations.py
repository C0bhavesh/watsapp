from app.agents.base import (
    HANDOFF_JSON_CONTRACT,
    AgentContext,
    AgentReply,
    extract_json_blob,
    extract_reply_text,
    model_asked_for_handoff,
    model_complaint_kind,
    personality_for,
)
from app.agents.product_search import ProductSource
from app.channels.copy import copy_for
from app.providers.base import Message, ProviderError
from app.shopify.errors import ShopifyError
from app.shopify.models import Product

_SYSTEM_TEMPLATE = """{personality}

The customer is asking for a recommendation, outfit idea, or suggestion. Below are REAL
products from the store's current catalog -- you may ONLY suggest items listed here, never
invent a product. Recommend naturally (cross-sell, upsell, complete-the-look, matching
accessories) but ALWAYS answer the customer's original question first, and never be pushy --
one or two genuine suggestions is enough.

{results_context}

If nothing suitable is available, say so honestly and offer to connect the customer with the
team instead of forcing a recommendation.

{contract}
"""


def _results_context(products: list[Product]) -> str:
    """Render only what may be recommended. Callers pass an already in-stock-filtered list."""
    if not products:
        return "No matching products were found for this recommendation."
    lines = []
    for p in products:
        price = f"{p.price.amount} {p.price.currency}" if p.price else "price unavailable"
        lines.append(f"- {p.title} ({price}) -- in stock")
    return "\n".join(lines)


async def run(context: AgentContext, shopify: ProductSource) -> AgentReply:
    fallback = copy_for("error_fallback", context.language)
    try:
        # None ("nothing searchable in the message") and [] ("searched, no match") both mean
        # "nothing to recommend" here -- recommendations never broadens or re-searches.
        found = await shopify.search_products(context.user_text, limit=5) or []
    except ShopifyError:
        found = []
    # Recommendations are ALWAYS filtered to currently-available-for-sale (design spec).
    # Labelling an out-of-stock item in the prompt did not stop the model recommending it, so
    # it is dropped outright -- unlike product_search, where the customer asked for that item
    # by name and still deserves to hear it exists.
    products = [p for p in found if p.available]
    system_prompt = _SYSTEM_TEMPLATE.format(
        personality=personality_for(context),
        results_context=_results_context(products),
        contract=HANDOFF_JSON_CONTRACT,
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
        # A transient provider failure is not an escalation -- handing off here would pause the
        # AI for 24h on every blip. Only the model's own judgment escalates.
        return AgentReply(text=fallback)
    data = extract_json_blob(result.text)
    return AgentReply(
        text=extract_reply_text(result.text, fallback),
        handoff=model_asked_for_handoff(data),
        complaint_kind=model_complaint_kind(data),
    )
