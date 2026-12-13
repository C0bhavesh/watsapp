"""Regression replay of the 2026-12-09 live drill (complaint intake spec, Problem 1-3)."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from app.admin.controls import AdminControls, save_controls
from app.agents.base import AgentReply
from app.agents.intake_facts import RawIntakeFacts
from app.channels.copy import copy_for
from app.channels.whatsapp_sender import SendResult
from app.core import conversation as conv
from app.jobs import intake_stall
from app.jobs.case_reminders import run_case_reminders
from app.store.memory import InMemoryIntakeStore
from tests.core.harness import PHONE, Harness, event, media_event, owned_order

OWNER = "+919925491610"


def c(key: str, **fmt: str) -> str:
    return copy_for(key, "en").format(**fmt)


@pytest.fixture
async def ops(h: Harness) -> list[tuple[str, str]]:
    await save_controls(h.c.config, AdminControls(send_mode="live", owner_alert_number=OWNER))
    return h.ops_alerts


async def test_drill_2_thumbs_down_after_a_resolved_case_opens_nothing(
    h: Harness, ops: list[tuple[str, str]]
) -> None:
    h.replies = [AgentReply("x", handoff=True)]
    await conv.run_turn(h.c, event("my courier lost the parcel", "wamid.d1"))
    cid = await h.conversation_id()
    first = await h.c.cases.get_open(cid)
    assert first is not None
    await h.c.cases.resolve(first.id, datetime.now(UTC), "admin")
    agent_calls = len(h.contexts)
    h.replies = [AgentReply("x", handoff=True)]  # what the LLM did in the drill
    await conv.run_turn(h.c, event("\U0001f44e", "wamid.d2"))
    assert h.sent == [c("case_opened"), c("emoji_sorry")]
    assert len(h.contexts) == agent_calls
    assert await h.c.cases.get_open(cid) is None
    assert len(ops) == 1
    # A real problem described afterwards starts the evidence intake, not a blind page.
    h.owned_orders = [owned_order("tavas1001", "g1")]
    h.facts = [RawIntakeFacts(product_text="kurta")]
    h.replies = [AgentReply("x", handoff=True, complaint_kind="damaged")]
    await conv.run_turn(h.c, event("the kurta came torn", "wamid.d3"))
    assert h.sent[-1] == f"{c('intake_sorry')} {c('intake_ask_photo')}"
    assert len(ops) == 1


async def test_drill_1_damaged_item_with_several_orders_collects_everything_then_pages_once(
    h: Harness, ops: list[tuple[str, str]]
) -> None:
    h.owned_orders = [owned_order("tavas1001", "g1"), owned_order("tavas1002", "g2")]
    h.facts = [RawIntakeFacts(product_text="kurta"), RawIntakeFacts(order_name="tavas1001")]
    h.replies = [AgentReply("Connecting you to the team", handoff=True, complaint_kind="damaged")]
    await conv.run_turn(h.c, event("my kurta arrived damaged", "wamid.m1"))
    await conv.run_turn(h.c, event("tavas1001", "wamid.m2"))
    await conv.run_turn(h.c, media_event("photo", "wamid.m3"))
    await conv.run_turn(h.c, media_event("video", "wamid.m4", caption="unboxing"))
    assert h.sent == [
        f"{c('intake_sorry')} {c('intake_ask_order', orders='tavas1001, tavas1002')}",
        f"{c('intake_thanks')} {c('intake_ask_photo')}",
        f"{c('intake_thanks')} {c('intake_ask_video')}",
        c("case_opened"),
    ]
    assert len(h.contexts) == 1
    cid = await h.conversation_id()
    case = await h.c.cases.get_open(cid)
    assert case is not None and case.category == "damaged" and case.urgency == "normal"
    assert len(ops) == 1
    alert = ops[0][1]
    for part in (
        "Order: tavas1001.",
        "Product: kurta.",
        "Photo: received (1).",
        "Video: received (1).",
        "Intake: all evidence collected.",
    ):
        assert part in alert
    assert "tavas1002" not in alert
    media = await h.c.media.list_for_conversation(cid)
    assert [(m.kind, m.status) for m in media] == [("video", "pending")]


async def test_drill_stall_silent_customer_is_handed_over_after_six_hours(
    h: Harness, ops: list[tuple[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    h.owned_orders = [owned_order("tavas1001", "g1")]
    h.facts = [RawIntakeFacts(product_text="kurta")]
    h.replies = [AgentReply("x", handoff=True, complaint_kind="damaged")]
    await conv.run_turn(h.c, event("my kurta arrived damaged", "wamid.t1"))
    cid = await h.conversation_id()
    store = h.c.intakes
    assert isinstance(store, InMemoryIntakeStore)
    intake = await store.get_collecting(cid)
    assert intake is not None
    store._rows[intake.id] = replace(
        intake, last_customer_msg_at=intake.last_customer_msg_at - timedelta(hours=7)
    )
    texts: list[str] = []

    async def fake_text(http, cfg, to, body, timeout=20.0) -> SendResult:
        texts.append(body)
        return SendResult(ok=True, status_code=200, wamid="w", error=None)

    async def fake_ops(http, cfg, to, text, timeout=10.0) -> SendResult:
        h.ops_alerts.append((to, text))
        return SendResult(ok=True, status_code=200, wamid="w", error=None)

    monkeypatch.setattr(intake_stall, "send_text", fake_text)
    monkeypatch.setattr(intake_stall, "send_ops_alert", fake_ops)
    out = await run_case_reminders(h.c)
    assert out["intakes_handed_over"] == 1
    assert texts == [c("case_opened")]
    assert len(ops) == 1
    assert "Photo: missing. Video: missing." in ops[0][1]
    assert "customer stopped replying" in ops[0][1]
    case = await h.c.cases.get_open(cid)
    assert case is not None and case.awaiting_human_since is not None
    thread = await h.c.conversations.find_messages_by_user_id(PHONE, limit=10)
    assert thread[-1].content == c("case_opened")


async def test_drill_3_a_video_is_never_silently_dropped(h: Harness) -> None:
    await conv.run_turn(h.c, media_event("video", "wamid.v1"))
    cid = await h.conversation_id()
    assert len(h.sent) == 1  # the customer got a reply
    assert [m.status for m in await h.c.media.list_for_conversation(cid)] == ["pending"]
    thread = await h.c.conversations.find_messages_by_user_id(PHONE, limit=10)
    assert "[Customer sent a video]" in thread[0].content
