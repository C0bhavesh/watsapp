"""run_turn-level complaint intake wiring: a damaged/wrong-item handoff starts collecting
evidence with fixed questions; other handoffs, shadow mode and a failing store keep today's
immediate handoff."""

import pytest

from app.admin.controls import AdminControls, save_controls
from app.agents.base import AgentReply
from app.agents.intake_facts import RawIntakeFacts
from app.channels.copy import copy_for
from app.core import conversation as conv
from app.core.intake_models import ComplaintIntake
from tests.core.harness import Harness, event, owned_order

OWNER = "+919925491610"


@pytest.fixture
async def ops(h: Harness) -> list[tuple[str, str]]:
    await save_controls(h.c.config, AdminControls(send_mode="live", owner_alert_number=OWNER))
    return h.ops_alerts


def _ask(key: str, lang: str = "en", **fmt: str) -> str:
    return copy_for(key, lang).format(**fmt)


async def test_damaged_handoff_with_one_order_asks_for_the_product_first(
    h: Harness, ops: list[tuple[str, str]]
) -> None:
    h.owned_orders = [owned_order("tavas1001", "gid://shopify/Order/1001")]
    h.replies = [AgentReply("Connecting you", handoff=True, complaint_kind="damaged")]
    await conv.run_turn(h.c, event("my order arrived damaged", "wamid.i1"))
    cid = await h.conversation_id()
    assert h.sent == [f"{_ask('intake_sorry')} {_ask('intake_ask_product')}"]
    assert await h.c.cases.get_open(cid) is None
    assert ops == []
    intake = await h.c.intakes.get_collecting(cid)
    assert intake is not None
    assert (intake.kind, intake.order_gid, intake.order_name, intake.order_needed) == (
        "damaged", "gid://shopify/Order/1001", "tavas1001", False
    )
    assert intake.product_asks == 1


async def test_several_orders_ask_which_order_listing_only_own_orders(
    h: Harness, ops: list[tuple[str, str]]
) -> None:
    h.owned_orders = [owned_order("tavas1001", "g1"), owned_order("tavas1002", "g2")]
    h.facts = [RawIntakeFacts(product_text="blue kurta")]
    h.replies = [AgentReply("x", handoff=True, complaint_kind="wrong_item")]
    await conv.run_turn(h.c, event("I got the wrong kurta", "wamid.i1"))
    assert h.sent == [
        f"{_ask('intake_sorry')} {_ask('intake_ask_order', orders='tavas1001, tavas1002')}"
    ]
    intake = await h.c.intakes.get_collecting(await h.conversation_id())
    assert intake is not None
    assert (intake.order_needed, intake.product_text, intake.order_asks) == (True, "blue kurta", 1)


async def test_order_named_in_the_first_message_is_matched_among_own_orders_only(
    h: Harness, ops: list[tuple[str, str]]
) -> None:
    h.owned_orders = [owned_order("tavas1001", "g1"), owned_order("tavas1002", "g2")]
    h.facts = [RawIntakeFacts(order_name="tavas1002", product_text="kurta")]
    h.replies = [AgentReply("x", handoff=True, complaint_kind="damaged")]
    await conv.run_turn(h.c, event("tavas1002 kurta is torn", "wamid.i1"))
    intake = await h.c.intakes.get_collecting(await h.conversation_id())
    assert intake is not None and intake.order_gid == "g2"
    assert h.sent == [f"{_ask('intake_sorry')} {_ask('intake_ask_photo')}"]


async def test_order_the_sender_does_not_own_is_never_selected(
    h: Harness, ops: list[tuple[str, str]]
) -> None:
    h.owned_orders = [owned_order("tavas1001", "g1"), owned_order("tavas1002", "g2")]
    h.facts = [RawIntakeFacts(order_name="tavas4444")]
    h.replies = [AgentReply("x", handoff=True, complaint_kind="damaged")]
    await conv.run_turn(h.c, event("tavas4444 is torn", "wamid.i1"))
    intake = await h.c.intakes.get_collecting(await h.conversation_id())
    assert intake is not None and intake.order_gid is None
    assert "tavas4444" not in h.sent[0]


@pytest.mark.parametrize(
    "text",
    ["my kurta is torn, I want to talk to a human", "torn kurta, you cheated me, this is a scam"],
)
async def test_person_request_or_threat_stays_an_immediate_handoff(
    h: Harness, ops: list[tuple[str, str]], text: str
) -> None:
    h.replies = [AgentReply("x", handoff=True, complaint_kind="damaged")]
    await conv.run_turn(h.c, event(text, "wamid.i1"))
    cid = await h.conversation_id()
    assert h.sent == [copy_for("case_opened", "en")]
    assert await h.c.cases.get_open(cid) is not None
    assert await h.c.intakes.get_collecting(cid) is None
    assert len(ops) == 1


async def test_handoff_without_complaint_kind_stays_immediate(
    h: Harness, ops: list[tuple[str, str]]
) -> None:
    h.replies = [AgentReply("x", handoff=True)]
    await conv.run_turn(h.c, event("I want a refund", "wamid.i1"))
    assert h.sent == [copy_for("case_opened", "en")]
    assert await h.c.intakes.get_collecting(await h.conversation_id()) is None


async def test_complaint_kind_without_handoff_never_starts_an_intake(
    h: Harness, ops: list[tuple[str, str]]
) -> None:
    # A stray complaint_kind with handoff=False must never start an intake: the gate requires
    # both, so the agent's own reply goes out and nothing is collected or paged.
    h.owned_orders = [owned_order("tavas1001", "g1")]
    h.replies = [AgentReply("Your order is on its way", handoff=False, complaint_kind="damaged")]
    await conv.run_turn(h.c, event("thanks, my order came", "wamid.i1"))
    cid = await h.conversation_id()
    assert h.sent == ["Your order is on its way"]
    assert await h.c.intakes.get_collecting(cid) is None
    assert await h.c.cases.get_open(cid) is None
    assert ops == []


async def test_lone_emoji_answering_a_question_never_starts_an_intake(
    h: Harness, ops: list[tuple[str, str]]
) -> None:
    # The lone-emoji branch clears both handoff AND complaint_kind, so even a damaged-kind agent
    # reply to a lone 👍 cannot start an intake or open a case.
    cid = await h.conversation_id()
    await h.c.conversations.append_message(cid, "assistant", "Should I check your order?")
    h.owned_orders = [owned_order("tavas1001", "g1")]
    h.replies = [AgentReply("Checking now", handoff=True, complaint_kind="damaged")]
    await conv.run_turn(h.c, event("\U0001F44D", "wamid.e1"))
    assert h.sent == ["Checking now"]
    assert await h.c.intakes.get_collecting(cid) is None
    assert await h.c.cases.get_open(cid) is None
    assert ops == []


async def test_shadow_mode_never_starts_an_intake(h: Harness) -> None:
    await save_controls(h.c.config, AdminControls(send_mode="shadow", owner_alert_number=OWNER))
    h.replies = [AgentReply("x", handoff=True, complaint_kind="damaged")]
    await conv.run_turn(h.c, event("my kurta is torn", "wamid.i1"))
    cid = await h.conversation_id()
    assert await h.c.intakes.get_collecting(cid) is None
    assert await h.c.cases.get_open(cid) is None
    assert h.sent == []


async def test_failing_intake_store_degrades_to_the_immediate_handoff(
    h: Harness, ops: list[tuple[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def failing_start(*a: object, **k: object) -> tuple[ComplaintIntake, bool]:
        raise RuntimeError("relation complaint_intakes does not exist")

    monkeypatch.setattr(h.c.intakes, "start", failing_start)
    h.replies = [AgentReply("x", handoff=True, complaint_kind="damaged")]
    await conv.run_turn(h.c, event("my kurta is torn", "wamid.i1"))
    assert h.sent == [copy_for("case_opened", "en")]
    assert await h.c.cases.get_open(await h.conversation_id()) is not None
    assert len(ops) == 1


async def test_complaint_on_an_existing_open_case_keeps_the_case_flow(
    h: Harness, ops: list[tuple[str, str]]
) -> None:
    h.replies = [AgentReply("x", handoff=True)]
    await conv.run_turn(h.c, event("my courier lost the parcel", "wamid.i1"))
    h.replies = [AgentReply("x", handoff=True, complaint_kind="damaged")]
    await conv.run_turn(h.c, event("and the other kurta is torn", "wamid.i2"))
    assert await h.c.intakes.get_collecting(await h.conversation_id()) is None
    assert h.sent == [copy_for("case_opened", "en")]  # second one is the quiet burst follow-up
