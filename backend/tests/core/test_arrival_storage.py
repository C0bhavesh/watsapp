"""Arrival-time storage (2026-12-02 spec, Problem 1): the customer message is stored when it
arrives, stamped with Meta's send time, marked answered once the reply is persisted."""

import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import pytest

from app.admin.controls import AdminControls, save_controls
from app.agents.base import AgentContext, AgentReply
from app.channels.whatsapp_inbound import InboundText
from app.channels.whatsapp_sender import SendResult
from app.core import conversation as conv
from app.deps import Container, get_container, reset_container

PHONE = "+919999999999"
SENT_TS = str(int(time.time()) - 5)
SENT = datetime.fromtimestamp(int(SENT_TS), UTC)


def _event(text: str, timestamp: str = SENT_TS) -> InboundText:
    return InboundText(
        message_id="wamid.in.1", wa_id="919999999999", text=text, timestamp=timestamp
    )


@dataclass
class _Harness:
    c: Container
    sent: list[str] = field(default_factory=list)
    contexts: list[AgentContext] = field(default_factory=list)
    unanswered_during_agent: list[list[str]] = field(default_factory=list)


@pytest.fixture
async def h(master_key: str, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_Harness]:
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
    # "vertex" is an env-auth provider -- active_llm resolves without a stored key.
    await c.config.set_plain("llm:active_provider", "vertex")
    harness = _Harness(c=c)

    async def fake_classify(*a: object, **k: object) -> str:
        return "customer_support"

    async def fake_assemble(self: object) -> dict[str, str]:
        return {}

    async def fake_run_agent(context: AgentContext, intent: str, container: object) -> AgentReply:
        harness.contexts.append(context)
        conversation_id = await c.conversations.get_or_create(PHONE)
        pending = await c.conversations.unanswered_user_messages(conversation_id)
        harness.unanswered_during_agent.append([m.content for m in pending])
        return AgentReply(text="hi there", handoff=False)

    async def fake_send_text(
        http: object, cfg: object, to: str, body: str, timeout: float = 20.0
    ) -> SendResult:
        harness.sent.append(body)
        return SendResult(ok=True, status_code=200, wamid="wamid.out", error=None)

    async def fake_typing(*a: object, **k: object) -> None:
        return None

    monkeypatch.setattr(conv, "classify_intent", fake_classify)
    monkeypatch.setattr(conv.KnowledgeLoader, "assemble_all", fake_assemble)
    monkeypatch.setattr(conv, "_run_agent", fake_run_agent)
    monkeypatch.setattr(conv, "send_text", fake_send_text)
    monkeypatch.setattr(conv, "send_typing_indicator", fake_typing)
    yield harness
    reset_container()


async def test_inbound_is_stored_before_the_llm_runs_with_the_meta_send_time(
    h: _Harness,
) -> None:
    await conv.run_turn(h.c, _event("where is my order"))
    assert h.unanswered_during_agent == [["where is my order"]]
    conversation_id = await h.c.conversations.get_or_create(PHONE)
    assert await h.c.conversations.unanswered_user_messages(conversation_id) == []
    stored = await h.c.conversations.recent_messages(conversation_id, 10)
    assert [(m.role, m.content) for m in stored] == [
        ("user", "where is my order"),
        ("assistant", "hi there"),
    ]
    assert stored[0].created_at == SENT.isoformat()
    assert h.sent == ["hi there"]


async def test_unparseable_timestamp_falls_back_to_receipt_time(h: _Harness) -> None:
    before = datetime.now(UTC) - timedelta(seconds=5)
    await conv.run_turn(h.c, _event("where is my order", timestamp=""))
    conversation_id = await h.c.conversations.get_or_create(PHONE)
    first = (await h.c.conversations.recent_messages(conversation_id, 10))[0]
    assert first.created_at is not None
    assert datetime.fromisoformat(first.created_at) >= before


async def test_paused_inbound_is_stored_and_marked_answered(h: _Harness) -> None:
    conversation_id = await h.c.conversations.get_or_create(PHONE)
    await h.c.conversations.pause_until(conversation_id, datetime.now(UTC) + timedelta(hours=1))
    await conv.run_turn(h.c, _event("still there?"))
    assert h.sent == [] and h.contexts == []
    assert await h.c.conversations.unanswered_user_messages(conversation_id) == []
    stored = await h.c.conversations.recent_messages(conversation_id, 10)
    assert [m.content for m in stored] == ["still there?"]


async def test_muted_inbound_is_stored_and_marked_answered(h: _Harness) -> None:
    # "No more AI" mute (owner decision 2026-12-13): a muted chat stays COMPLETELY SILENT to the
    # customer's inbound free-text -- no AI reply AND no holding ack -- but the message is still
    # stored. Mirrors the paused short-circuit: no send, no agent call, marked answered.
    conversation_id = await h.c.conversations.get_or_create(PHONE)
    await h.c.conversations.set_ai_muted(conversation_id, True)
    await conv.run_turn(h.c, _event("please cancel my order"))
    assert h.sent == [] and h.contexts == []
    assert await h.c.conversations.unanswered_user_messages(conversation_id) == []
    stored = await h.c.conversations.recent_messages(conversation_id, 10)
    assert [m.content for m in stored] == ["please cancel my order"]


async def test_unmuting_restores_ai_replies(h: _Harness) -> None:
    # Regression: clearing the mute (what "Resume AI" does) returns the chat to normal AI answering.
    conversation_id = await h.c.conversations.get_or_create(PHONE)
    await h.c.conversations.set_ai_muted(conversation_id, True)
    await conv.run_turn(h.c, _event("where is my order"))
    assert h.sent == []

    await h.c.conversations.set_ai_muted(conversation_id, False)
    await conv.run_turn(h.c, _event("where is my order"))
    assert h.sent == ["hi there"]


async def test_history_excludes_the_new_message_but_keeps_earlier_turns(h: _Harness) -> None:
    conversation_id = await h.c.conversations.get_or_create(PHONE)
    await h.c.conversations.append_message(conversation_id, "user", "earlier question")
    await h.c.conversations.append_message(conversation_id, "assistant", "earlier answer")
    await conv.run_turn(h.c, _event("new question"))
    (context,) = h.contexts
    assert context.user_text == "new question"
    assert [m.content for m in context.history] == ["earlier question", "earlier answer"]


async def test_shadow_mode_persists_the_reply_and_marks_the_message_answered(
    h: _Harness,
) -> None:
    await save_controls(h.c.config, AdminControls(send_mode="shadow"))
    await conv.run_turn(h.c, _event("where is my order"))
    assert h.sent == []
    conversation_id = await h.c.conversations.get_or_create(PHONE)
    assert await h.c.conversations.unanswered_user_messages(conversation_id) == []
    assert len(await h.c.conversations.recent_messages(conversation_id, 10)) == 2
