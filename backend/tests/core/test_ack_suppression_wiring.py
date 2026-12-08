# ruff: noqa: F811  (the imported `h` fixture is re-declared as a test parameter)
from app.core import conversation as conv
from tests.core.harness import PHONE, Harness, event, h  # noqa: F401  (h is a fixture)


async def test_pure_acknowledgement_gets_no_reply_and_no_agent_call(h: Harness) -> None:
    await conv.run_turn(h.c, event("Ok didi", "wamid.ack1"))
    assert h.sent == []
    assert h.contexts == []
    assert await h.unanswered() == []
    thread = await h.c.conversations.find_messages_by_user_id(PHONE, limit=10)
    assert [(m.role, m.content) for m in thread] == [("user", "Ok didi")]


async def test_emoji_only_message_gets_no_reply(h: Harness) -> None:
    await conv.run_turn(h.c, event("👍", "wamid.ack2"))
    assert h.sent == []
    assert h.contexts == []


async def test_ok_answering_a_bot_question_still_reaches_the_agent(h: Harness) -> None:
    cid = await h.conversation_id()
    await h.c.conversations.append_message(cid, "assistant", "Should I check your order?")
    await conv.run_turn(h.c, event("ok", "wamid.ack3"))
    assert len(h.contexts) == 1
    assert h.sent == ["reply1"]


async def test_real_message_is_not_suppressed(h: Harness) -> None:
    await conv.run_turn(h.c, event("where is my order", "wamid.ack4"))
    assert h.sent == ["reply1"]


async def test_yes_after_a_statement_style_bot_prompt_still_reaches_the_agent(
    h: Harness,
) -> None:
    cid = await h.conversation_id()
    await h.c.conversations.append_message(cid, "assistant", "Reply YES to confirm")
    await conv.run_turn(h.c, event("yes", "wamid.ack5"))
    assert len(h.contexts) == 1
    assert h.sent == ["reply1"]
