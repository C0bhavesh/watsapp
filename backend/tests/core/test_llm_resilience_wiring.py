"""run_turn-level LLM resilience: retry, backup model, and a plain fallback with no case."""

import pytest

from app.admin.controls import AdminControls, save_controls
from app.agents import customer_support
from app.agents.base import AgentContext, AgentReply
from app.channels.copy import copy_for
from app.core import conversation as conv
from app.deps import Container
from app.providers.base import CompletionResult, Message, ProviderError, ProviderErrorKind
from app.providers.resilient import ResilientProvider
from tests.core.harness import Harness, event

PRIMARY = "vertex_ai/gemini-3.5-flash"
BACKUP = "vertex_ai/gemini-2.5-flash"
OWNER = "+919925491610"


class _Flaky:
    """Fails the first `fail_first` calls, and every call to a model in `always_fail`."""

    def __init__(self, fail_first: int = 0, always_fail: frozenset[str] = frozenset()) -> None:
        self.fail_first = fail_first
        self.always_fail = always_fail
        self.calls: list[str] = []

    async def complete(
        self,
        model: str,
        messages: list[Message],
        api_key: str,
        timeout: float,
        *,
        extra_params: dict[str, object] | None = None,
    ) -> CompletionResult:
        self.calls.append(model)
        if len(self.calls) <= self.fail_first or model in self.always_fail:
            raise ProviderError("InternalServerError", ProviderErrorKind.UNKNOWN)
        return CompletionResult(text='{"reply": "From the model", "handoff": false}', model=model)

    async def describe_image(self, *args: object, **kwargs: object) -> str:
        return ""


@pytest.fixture
def events(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    seen: list[tuple[str, str]] = []
    real = conv.record_event

    async def spy(c: Container, kind: str, detail: str = "", severity: str = "error") -> None:
        seen.append((kind, detail))
        await real(c, kind, detail, severity)

    monkeypatch.setattr(conv, "record_event", spy)
    return seen


@pytest.fixture(autouse=True)
def no_retry_delay(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.providers.resilient.RETRY_DELAY_SECONDS", 0.0)


def _use(monkeypatch: pytest.MonkeyPatch, provider: _Flaky) -> None:
    async def fake_active_llm(settings: object, config: object) -> tuple[object, str, str, None]:
        return provider, PRIMARY, "", None

    async def real_support_agent(context: AgentContext, intent: str, c: Container) -> AgentReply:
        return await customer_support.run(context)

    monkeypatch.setattr(conv, "active_llm", fake_active_llm)
    monkeypatch.setattr(conv, "_run_agent", real_support_agent)


async def test_agents_get_a_resilient_provider(h: Harness) -> None:
    await conv.run_turn(h.c, event("do you ship to Pune", "wamid.r0"))
    assert isinstance(h.contexts[0].provider, ResilientProvider)


async def test_one_provider_error_is_retried_and_the_model_reply_goes_out(
    h: Harness, monkeypatch: pytest.MonkeyPatch, events: list[tuple[str, str]]
) -> None:
    flaky = _Flaky(fail_first=1)
    _use(monkeypatch, flaky)
    await conv.run_turn(h.c, event("do you ship to Pune", "wamid.r1"))
    assert flaky.calls == [PRIMARY, PRIMARY]
    assert h.sent == ["From the model"]
    assert ("turn_fallback", "llm_unavailable") not in events


async def test_backup_model_answers_after_two_primary_failures(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    await save_controls(h.c.config, AdminControls(send_mode="live", llm_backup_model=BACKUP))
    flaky = _Flaky(always_fail=frozenset({PRIMARY}))
    _use(monkeypatch, flaky)
    await conv.run_turn(h.c, event("do you ship to Pune", "wamid.r2"))
    assert flaky.calls == [PRIMARY, PRIMARY, BACKUP]
    assert h.sent == ["From the model"]


async def test_total_outage_sends_the_plain_fallback_with_no_case_and_no_page(
    h: Harness, monkeypatch: pytest.MonkeyPatch, events: list[tuple[str, str]]
) -> None:
    await save_controls(h.c.config, AdminControls(send_mode="live", owner_alert_number=OWNER))
    _use(monkeypatch, _Flaky(always_fail=frozenset({PRIMARY})))
    await conv.run_turn(h.c, event("do you ship to Pune", "wamid.r3"))
    assert h.sent == [copy_for("error_fallback", "en")]
    assert await h.c.cases.get_open(await h.conversation_id()) is None
    assert h.ops_alerts == []
    assert events.count(("turn_fallback", "llm_unavailable")) == 1
