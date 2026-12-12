from app.agents.base import (
    AgentContext,
    AgentReply,
    extract_json_blob,
    extract_reply_text,
    model_asked_for_handoff,
    model_complaint_kind,
    personality_for,
)
from app.channels.copy import copy_for
from app.providers.base import Message, ProviderError

HANDOFF_MESSAGE = (
    "I'm connecting you with our team -- they'll continue helping you right here in this chat."
)

_HUMAN_REQUEST_PHRASES = (
    "talk to a human",
    "speak to a human",
    "real person",
    "human agent",
    "talk to someone",
    "speak to someone",
    "human please",
    "connect me to",
    "escalate",
)

_SYSTEM_TEMPLATE = """{personality}

The customer's message didn't clearly match order tracking, product search, policy, or
recommendations -- help with greetings, small talk, or general questions as best you can.

Relevant store policy/FAQ information, if any of it applies to this conversation:
{faq}

Store information:
{business}

You get ONE attempt. If you cannot genuinely resolve what the customer needs -- or if they
ask to speak to a person, in any language -- do not try to persuade them to stay with you:
set "handoff" to true and a teammate will take over this same chat.

If you set "handoff" to true because the customer reports a damaged or defective item they
received, also set "complaint_kind" to "damaged"; if they received the wrong item, set it to
"wrong_item"; otherwise set it to null.
If the customer is angry or abusive, or asks to speak to a person, set
"complaint_kind" to null even when they also mention a damaged or wrong item.

Respond with STRICT JSON only, no other text:
{{"reply": "<your reply to the customer>", "handoff": <true or false>, \
"complaint_kind": <"damaged", "wrong_item" or null>}}
"""


def _wants_human(text: str) -> bool:
    lowered = text.lower()
    return any(phrase in lowered for phrase in _HUMAN_REQUEST_PHRASES)


async def run(context: AgentContext) -> AgentReply:
    """One AI attempt, then handoff -- no second attempt, no persuasion (design spec).

    An explicit English request for a person is matched deterministically and hands off
    immediately, skipping the LLM call entirely. Everything else gets exactly one attempt: if
    the model judges it cannot resolve the issue it returns ``handoff: true`` itself, which is
    how a Hindi/Hinglish/Gujarati request the phrase list cannot match still escalates. The
    model's own safe-fallback degradation is "could not help" too; a provider failure is not
    (it returns the plain fallback, no handoff).

    Setting the conversation pause is NOT this agent's job -- it returns ``handoff`` and
    ``core.conversation`` opens (or updates) the support case for whichever agent asked for it.
    """
    fallback = copy_for("error_fallback", context.language)
    if _wants_human(context.user_text):
        return AgentReply(text=HANDOFF_MESSAGE, handoff=True)

    system_prompt = _SYSTEM_TEMPLATE.format(
        personality=personality_for(context),
        faq=context.knowledge.get("faq", ""),
        business=context.knowledge.get("business", ""),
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
        # A provider error is not "could not help": the retry and the backup model already ran
        # inside the provider wrapper (providers/resilient.py). Opening a case here paged the
        # owner on every outage (spec 2026-12-09), so this degrades to the plain fallback only.
        return AgentReply(text=fallback)

    reply = extract_reply_text(result.text, fallback)
    data = extract_json_blob(result.text)
    kind = model_complaint_kind(data)
    if reply == fallback or model_asked_for_handoff(data):
        return AgentReply(text=f"{reply} {HANDOFF_MESSAGE}", handoff=True, complaint_kind=kind)
    return AgentReply(text=reply)
