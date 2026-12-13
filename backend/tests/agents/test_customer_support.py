import json

from app.agents import customer_support
from app.agents.base import AgentContext
from app.agents.customer_support import HANDOFF_MESSAGE, run
from app.channels.copy import copy_for
from app.providers.base import CompletionResult, Message, ProviderError, ProviderErrorKind


class _FixedProvider:
    def __init__(self, text: str | None = None, raises: Exception | None = None) -> None:
        self._text = text
        self._raises = raises
        self.called = False

    async def complete(
        self,
        model: str,
        messages: list[Message],
        api_key: str,
        timeout: float,
        *,
        extra_params: dict[str, object] | None = None,
    ) -> CompletionResult:
        self.called = True
        if self._raises is not None:
            raise self._raises
        return CompletionResult(text=self._text or "", model=model)


class _CapturingProvider:
    def __init__(self, text: str) -> None:
        self._text = text
        self.captured_messages: list[Message] | None = None

    async def complete(
        self,
        model: str,
        messages: list[Message],
        api_key: str,
        timeout: float,
        *,
        extra_params: dict[str, object] | None = None,
    ) -> CompletionResult:
        self.captured_messages = messages
        return CompletionResult(text=self._text, model=model)


def _context(
    provider: _FixedProvider | _CapturingProvider,
    user_text: str,
    knowledge: dict[str, str] | None = None,
) -> AgentContext:
    return AgentContext(
        wa_id="919999999999",
        phone_e164="+919999999999",
        user_text=user_text,
        history=[],
        orders=[],
        is_vip=False,
        knowledge=knowledge or {},
        provider=provider,
        model="m",
        api_key="k",
        extra_params=None,
    )


async def test_greeting_replies_normally_no_handoff() -> None:
    provider = _FixedProvider(
        text='{"reply": "Hello! How can I help you today?", "handoff": false}'
    )
    result = await run(_context(provider, "hi"))
    assert result.handoff is False
    assert result.text == "Hello! How can I help you today?"


async def test_first_human_request_hands_off_immediately_without_calling_the_llm() -> None:
    """No free first attempt: the first explicit ask for a person hands off (design spec)."""
    provider = _FixedProvider(text="should not be called")
    result = await run(_context(provider, "I want to talk to a human"))
    assert result.handoff is True
    assert result.text == HANDOFF_MESSAGE
    assert provider.called is False


async def test_model_judged_handoff_is_honored() -> None:
    """The multilingual path: the phrase list misses "मुझे किसी व्यक्ति से बात करनी है",
    but the model's own handoff judgment still escalates."""
    provider = _FixedProvider(
        text=json.dumps({"reply": "Main aapko team se connect karta hoon.", "handoff": True})
    )
    result = await run(_context(provider, "मुझे किसी व्यक्ति से बात करनी है"))
    assert result.handoff is True
    assert "Main aapko team se connect karta hoon." in result.text
    assert HANDOFF_MESSAGE in result.text


async def test_model_handoff_flag_as_string_true_is_honored() -> None:
    provider = _FixedProvider(text='{"reply": "Let me get someone.", "handoff": "true"}')
    assert (await run(_context(provider, "kisi se baat karwao"))).handoff is True


async def test_model_handoff_flag_as_string_false_does_not_hand_off() -> None:
    provider = _FixedProvider(text='{"reply": "Happy to help!", "handoff": "false"}')
    assert (await run(_context(provider, "hi"))).handoff is False


async def test_missing_handoff_key_does_not_hand_off() -> None:
    provider = _FixedProvider(text='{"reply": "Happy to help!"}')
    assert (await run(_context(provider, "hi"))).handoff is False


async def test_provider_failure_returns_the_plain_fallback_without_handoff() -> None:
    """A transient provider error is not an escalation: no case, no owner page (spec 2026-12-09).
    The retry and backup model already ran inside the provider wrapper."""
    provider = _FixedProvider(raises=ProviderError("down", ProviderErrorKind.TIMEOUT))
    result = await run(_context(provider, "hi"))
    assert result.handoff is False
    assert HANDOFF_MESSAGE not in result.text
    assert result.text == copy_for("error_fallback", "en")


async def test_safe_fallback_degradation_also_triggers_handoff() -> None:
    """The LLM's own fallback (unparseable/broken JSON reply) is "could not help" too."""
    provider = _FixedProvider(text="```{not valid json")
    result = await run(_context(provider, "hi"))
    assert result.handoff is True
    assert HANDOFF_MESSAGE in result.text


async def test_run_renders_knowledge_in_system_prompt() -> None:
    """Defensive fix: customer_support must carry the same faq/business knowledge slot policy.py
    already has, so a future router miss on a policy-adjacent message doesn't strip policy
    content again (mirrors test_policy.py::test_run_renders_knowledge_in_system_prompt)."""
    faq_content = '[{"q": "What is the return policy?", "a": "Returns accepted within 30 days."}]'
    business_content = '{"store_name": "Thetavas", "return_window": "30 days"}'
    knowledge = {"faq": faq_content, "business": business_content}
    provider = _CapturingProvider('{"reply": "Our return window is 30 days.", "handoff": false}')
    await run(_context(provider, "can I return items", knowledge))

    assert provider.captured_messages is not None
    system_message = provider.captured_messages[0]
    assert system_message.role == "system"
    assert faq_content in system_message.content
    assert business_content in system_message.content


class _OneShot:
    def __init__(self, payload: dict[str, object]) -> None:
        self.payload = payload
        self.system = ""

    async def complete(
        self,
        model: str,
        messages: list[Message],
        api_key: str,
        timeout: float,
        *,
        extra_params: dict[str, object] | None = None,
    ) -> CompletionResult:
        self.system = messages[0].content
        return CompletionResult(text=json.dumps(self.payload), model=model)


def _ctx(provider: object, text: str) -> AgentContext:
    return AgentContext(
        wa_id="919999999999",
        phone_e164="+919999999999",
        user_text=text,
        history=[],
        orders=[],
        is_vip=False,
        knowledge={},
        provider=provider,
        model="m",  # type: ignore[arg-type]
        api_key="k",
        extra_params=None,
    )


async def test_customer_support_returns_the_models_complaint_kind() -> None:
    provider = _OneShot({"reply": "Sorry", "handoff": True, "complaint_kind": "damaged"})
    reply = await customer_support.run(_ctx(provider, "my kurta arrived torn"))
    assert reply.handoff is True
    assert reply.complaint_kind == "damaged"
    assert '"complaint_kind"' in provider.system


async def test_customer_support_without_complaint_kind_returns_none() -> None:
    provider = _OneShot({"reply": "Hi there", "handoff": False})
    reply = await customer_support.run(_ctx(provider, "hello"))
    assert reply.complaint_kind is None


def test_system_template_nulls_complaint_kind_for_anger_or_person_requests() -> None:
    assert "angry or abusive, or asks to speak to a person" in customer_support._SYSTEM_TEMPLATE
    assert '"complaint_kind" to null even when' in customer_support._SYSTEM_TEMPLATE
