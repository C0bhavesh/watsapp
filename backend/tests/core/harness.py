"""Shared run_turn test harness: fake clock, fake LLM/agent/sender, and the `h` fixture."""

import asyncio
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field

import pytest

from app.admin.controls import AdminControls, save_controls
from app.agents.base import AgentContext, AgentReply
from app.channels.whatsapp_inbound import InboundText
from app.channels.whatsapp_sender import SendResult
from app.core import conversation as conv
from app.core import turn_batching as tb
from app.deps import Container, get_container, reset_container

PHONE = "+919999999999"
SENT_TS = str(int(time.time()) - 60)


def event(text: str, message_id: str) -> InboundText:
    return InboundText(
        message_id=message_id, wa_id="919999999999", text=text, timestamp=SENT_TS
    )


class _YieldingTime:
    """Fake debounce clock: advances instantly but yields, so concurrent turns interleave."""

    def __init__(self) -> None:
        self.now = 0.0

    def clock(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now += seconds
        await asyncio.sleep(0)


@dataclass
class Harness:
    c: Container
    sent: list[str] = field(default_factory=list)
    typing: list[str] = field(default_factory=list)
    contexts: list[AgentContext] = field(default_factory=list)
    replies: list[AgentReply] = field(default_factory=list)
    on_agent: Callable[[int], Awaitable[None]] | None = None
    late: list[asyncio.Task[None]] = field(default_factory=list)
    time: _YieldingTime = field(default_factory=_YieldingTime)

    async def conversation_id(self) -> int:
        return await self.c.conversations.get_or_create(PHONE)

    async def unanswered(self) -> list[str]:
        cid = await self.conversation_id()
        return [m.content for m in await self.c.conversations.unanswered_user_messages(cid)]

    def arrive_later(self, text: str, message_id: str) -> None:
        self.late.append(asyncio.create_task(conv.run_turn(self.c, event(text, message_id))))


@pytest.fixture
async def h(master_key: str, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Harness]:
    monkeypatch.setenv("APP_MASTER_KEY", master_key)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    reset_container()
    c = get_container()
    await c.config.set_secret("whatsapp:access_token", "tok")
    await c.config.set_secret("whatsapp:app_secret", "sec")
    await c.config.set_secret("whatsapp:verify_token", "vtok")
    await c.config.set_plain("whatsapp:phone_number_id", "123")
    await c.config.set_plain("whatsapp:waba_id", "456")
    await c.config.set_plain("whatsapp:api_version", "v23.0")
    await save_controls(c.config, AdminControls(send_mode="live"))
    await c.config.set_plain("llm:active_provider", "vertex")
    harness = Harness(c=c)
    fake_time = harness.time
    monkeypatch.setattr(tb, "_sleep", fake_time.sleep)
    monkeypatch.setattr(tb, "_clock", fake_time.clock)

    async def fake_classify(*a: object, **k: object) -> str:
        return "customer_support"

    async def fake_assemble(self: object) -> dict[str, str]:
        return {}

    async def fake_run_agent(context: AgentContext, intent: str, container: object) -> AgentReply:
        harness.contexts.append(context)
        if harness.on_agent is not None:
            await harness.on_agent(len(harness.contexts))
        if harness.replies:
            return harness.replies.pop(0)
        return AgentReply(text=f"reply{len(harness.contexts)}", handoff=False)

    async def fake_send_text(
        http: object, cfg: object, to: str, body: str, timeout: float = 20.0
    ) -> SendResult:
        harness.sent.append(body)
        return SendResult(ok=True, status_code=200, wamid=f"wamid.out.{len(harness.sent)}",
                          error=None)

    async def fake_typing(http: object, cfg: object, message_id: str, timeout: float = 3.0) -> None:
        harness.typing.append(message_id)

    monkeypatch.setattr(conv, "classify_intent", fake_classify)
    monkeypatch.setattr(conv.KnowledgeLoader, "assemble_all", fake_assemble)
    monkeypatch.setattr(conv, "_run_agent", fake_run_agent)
    monkeypatch.setattr(conv, "send_text", fake_send_text)
    monkeypatch.setattr(conv, "send_typing_indicator", fake_typing)
    yield harness
    reset_container()
