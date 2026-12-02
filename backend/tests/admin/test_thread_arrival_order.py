"""Admin thread order (2026-12-02 spec): two customer messages sent in the same second, then the
bot reply, must render as customer 1, customer 2, bot reply."""

from collections.abc import AsyncIterator
from datetime import UTC, datetime

import pytest

from app.admin.router import get_conversation_thread
from app.core.memory import inbound_created_at
from app.deps import Container, get_container, reset_container

PHONE = "+919876500111"


@pytest.fixture
async def c(master_key: str, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Container]:
    monkeypatch.setenv("APP_MASTER_KEY", master_key)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    reset_container()
    yield get_container()
    reset_container()


async def test_thread_lists_both_customer_messages_before_the_bot_reply(c: Container) -> None:
    thread_id = await c.conversations.get_or_create(PHONE)
    received = datetime.now(UTC)
    sent_ts = str(int(received.timestamp()) - 4)
    first = await c.conversations.append_inbound(
        thread_id, "where is my order", inbound_created_at(sent_ts, received)
    )
    second = await c.conversations.append_inbound(
        thread_id, "it is tavas1234", inbound_created_at(sent_ts, received)
    )
    await c.conversations.mark_answered([first, second])
    await c.conversations.append_message(thread_id, "assistant", "Let me check that for you.")

    body = await get_conversation_thread(thread_id)

    entries = body["entries"]
    assert isinstance(entries, list)
    assert [(e["type"], e["text"]) for e in entries] == [
        ("customer_message", "where is my order"),
        ("customer_message", "it is tavas1234"),
        ("ai_reply", "Let me check that for you."),
    ]
