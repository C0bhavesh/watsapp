from datetime import UTC, datetime

import pytest

from app.admin.controls import AdminControls, save_controls
from app.agents.base import AgentReply
from app.channels.copy import copy_for
from app.core import conversation as conv
from tests.core.harness import Harness, event

OWNER = "+919925491610"
SORRY = copy_for("emoji_sorry", "en")


@pytest.fixture
async def ops(h: Harness) -> list[tuple[str, str]]:
    await save_controls(h.c.config, AdminControls(send_mode="live", owner_alert_number=OWNER))
    return h.ops_alerts


async def test_negative_emoji_gets_the_fixed_question_and_no_llm_case_or_alert(
    h: Harness, ops: list[tuple[str, str]]
) -> None:
    h.replies = [AgentReply("x", handoff=True)]
    await conv.run_turn(h.c, event("\U0001F44E", "wamid.e1"))
    assert h.sent == [SORRY]
    assert h.contexts == []
    assert await h.c.cases.get_open(await h.conversation_id()) is None
    assert ops == []
    assert await h.unanswered() == []


async def test_repeated_negative_emoji_is_not_asked_twice(h: Harness) -> None:
    await conv.run_turn(h.c, event("\U0001F44E", "wamid.e1"))
    await conv.run_turn(h.c, event("\U0001F621", "wamid.e2"))
    assert h.sent == [SORRY]
    assert await h.unanswered() == []


async def test_neutral_emoji_gets_no_reply(h: Harness) -> None:
    await conv.run_turn(h.c, event("\U0001F914", "wamid.e1"))
    assert h.sent == []
    assert h.contexts == []


async def test_emoji_answering_a_bot_question_reaches_the_ai_but_never_opens_a_case(
    h: Harness, ops: list[tuple[str, str]]
) -> None:
    cid = await h.conversation_id()
    await h.c.conversations.append_message(cid, "assistant", "Should I check your order?")
    h.replies = [AgentReply("Checking now", handoff=True, complaint_kind="damaged")]
    await conv.run_turn(h.c, event("\U0001F44D", "wamid.e1"))
    assert h.sent == ["Checking now"]
    assert await h.c.cases.get_open(cid) is None
    assert await h.c.intakes.get_collecting(cid) is None
    assert ops == []


async def test_text_with_a_negative_emoji_still_goes_to_the_ai(h: Harness) -> None:
    await conv.run_turn(h.c, event("my order is late \U0001F44E", "wamid.e1"))
    assert len(h.contexts) == 1
    assert h.sent == ["reply1"]


async def test_negative_emoji_in_shadow_mode_is_drafted_not_sent(h: Harness) -> None:
    await save_controls(h.c.config, AdminControls(send_mode="shadow"))
    await conv.run_turn(h.c, event("\U0001F44E", "wamid.e1"))
    assert h.sent == []
    cid = await h.conversation_id()
    thread = await h.c.conversations.find_messages_by_user_id("+919999999999", limit=10)
    assert thread[-1].content == SORRY
    assert await h.c.cases.get_open(cid) is None


async def test_negative_emoji_after_a_resolved_case_opens_nothing(
    h: Harness, ops: list[tuple[str, str]]
) -> None:
    h.replies = [AgentReply("x", handoff=True)]
    await conv.run_turn(h.c, event("my courier lost the parcel", "wamid.c1"))
    cid = await h.conversation_id()
    case = await h.c.cases.get_open(cid)
    assert case is not None
    await h.c.cases.resolve(case.id, datetime.now(UTC), "admin")
    h.replies = [AgentReply("x", handoff=True)]
    await conv.run_turn(h.c, event("\U0001F44E", "wamid.c2"))
    assert h.sent[-1] == SORRY
    assert await h.c.cases.get_open(cid) is None
    assert len(ops) == 1  # only the first, real case paged the owner
