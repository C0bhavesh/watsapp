"""Characterization tests for the plan/deliver seams carved out of `_answer_batch`.

These pin the contracts Tasks 10-12 build on: `_ReplyPlan`, `_mark_silently`, `_reload_controls`,
`_deliver`, and `_alert_owner`'s new `text=` override. The behaviour they describe is exactly
what `_answer_batch` did inline before the split, so these must pass both before and after the
refactor (together with every existing wiring test, which stays unchanged)."""

import dataclasses
from datetime import UTC, datetime

import pytest

from app.admin.controls import AdminControls, save_controls
from app.core import conversation as conv
from app.core.case_flow import ComplaintDecision
from app.core.case_models import SupportCase
from app.core.turn_batching import Batch
from app.deps import Container
from tests.core.harness import PHONE, Harness, event

OWNER = "+919925491610"


@pytest.fixture
def events(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """Record every health event the module emits (same spy as test_case_wiring)."""
    seen: list[tuple[str, str]] = []
    real = conv.record_event

    async def spy(c: Container, kind: str, detail: str = "", severity: str = "error") -> None:
        seen.append((kind, detail))
        await real(c, kind, detail, severity)

    monkeypatch.setattr(conv, "record_event", spy)
    return seen


async def _wa_cfg(h: Harness) -> conv.WhatsAppConfig:
    cfg = await conv.load_whatsapp_config(h.c.config)
    assert cfg is not None
    return cfg


async def _stored_batch(h: Harness, text: str) -> tuple[int, Batch]:
    """Store one inbound customer message and wrap it as a one-message batch."""
    cid = await h.conversation_id()
    mid = await h.c.conversations.append_inbound(cid, text, datetime.now(UTC))
    return cid, Batch(ids=(mid,), text=text)


# --- _ReplyPlan ---------------------------------------------------------------------------------


def test_reply_plan_defaults_to_no_decision_and_no_case() -> None:
    plan = conv._ReplyPlan("hello")
    assert plan.reply_text == "hello"
    assert plan.decision is None
    assert plan.existing_case is None


def test_reply_plan_is_frozen() -> None:
    plan = conv._ReplyPlan("hello")
    with pytest.raises(dataclasses.FrozenInstanceError):
        plan.reply_text = "changed"  # type: ignore[misc]


# --- _mark_silently -----------------------------------------------------------------------------


async def test_mark_silently_marks_the_batch_and_returns_true(h: Harness) -> None:
    cid, batch = await _stored_batch(h, "ok")
    result = await conv._mark_silently(h.c, cid, batch, "pure acknowledgement not answered")
    assert result is True
    assert await h.unanswered() == []
    assert h.sent == []


async def test_mark_silently_failure_records_the_event_and_raises(
    h: Harness, monkeypatch: pytest.MonkeyPatch, events: list[tuple[str, str]]
) -> None:
    cid, batch = await _stored_batch(h, "ok")

    async def failing_mark(ids: list[int]) -> None:
        raise RuntimeError("db blip")

    monkeypatch.setattr(h.c.conversations, "mark_answered", failing_mark)
    with pytest.raises(conv._BatchMarkFailedError):
        await conv._mark_silently(h.c, cid, batch, "pure acknowledgement not answered")
    assert ("turn_fallback", "batch_mark_failed") in events


# --- _reload_controls ---------------------------------------------------------------------------


async def test_reload_controls_returns_the_fresh_controls_when_still_sending(h: Harness) -> None:
    cid, batch = await _stored_batch(h, "where is my order")
    controls = await conv._reload_controls(h.c, cid, batch)
    assert controls is not None
    assert controls.send_mode == "live"


async def test_reload_controls_returns_none_when_switched_off_mid_turn(h: Harness) -> None:
    cid, batch = await _stored_batch(h, "where is my order")
    await save_controls(h.c.config, AdminControls(send_mode="off"))
    assert await conv._reload_controls(h.c, cid, batch) is None


# --- _deliver -----------------------------------------------------------------------------------


async def test_deliver_persists_marks_and_sends_the_planned_reply(h: Harness) -> None:
    cid, batch = await _stored_batch(h, "where is my order")
    plan = conv._ReplyPlan("Your order is on the way")
    result = await conv._deliver(
        h.c,
        event("where is my order", "wamid.a"),
        AdminControls(send_mode="live"),
        await _wa_cfg(h),
        PHONE,
        cid,
        batch,
        datetime.now(UTC),
        plan,
    )
    assert result is True
    assert h.sent == ["Your order is on the way"]
    assert await h.unanswered() == []
    thread = await h.c.conversations.find_messages_by_user_id(PHONE, limit=10)
    assert thread[-1].content == "Your order is on the way"


async def test_deliver_in_shadow_mode_persists_the_draft_but_sends_nothing(h: Harness) -> None:
    cid, batch = await _stored_batch(h, "where is my order")
    plan = conv._ReplyPlan("Shadow draft")
    result = await conv._deliver(
        h.c,
        event("where is my order", "wamid.a"),
        AdminControls(send_mode="shadow"),
        await _wa_cfg(h),
        PHONE,
        cid,
        batch,
        datetime.now(UTC),
        plan,
    )
    assert result is True
    assert h.sent == []
    assert await h.unanswered() == []
    thread = await h.c.conversations.find_messages_by_user_id(PHONE, limit=10)
    assert thread[-1].content == "Shadow draft"


async def test_deliver_with_a_quiet_decision_returns_true_without_sending(h: Harness) -> None:
    # The rest of a complaint burst within the ack window: the batch is answered and the case
    # records the customer is still waiting, but no reply is sent and no assistant row is added.
    cid, batch = await _stored_batch(h, "still waiting")
    case, _opened = await h.c.cases.open_case(cid, PHONE, "courier", "normal", datetime.now(UTC))
    plan = conv._ReplyPlan("ignored", ComplaintDecision("quiet", None, "courier", "normal"), case)
    result = await conv._deliver(
        h.c,
        event("still waiting", "wamid.q"),
        AdminControls(send_mode="live"),
        await _wa_cfg(h),
        PHONE,
        cid,
        batch,
        datetime.now(UTC),
        plan,
    )
    assert result is True
    assert h.sent == []
    assert await h.unanswered() == []
    thread = await h.c.conversations.find_messages_by_user_id(PHONE, limit=10)
    assert [m for m in thread if m.role == "assistant"] == []


# --- alert_owner text override -----------------------------------------------------------------


async def _fresh_case(h: Harness) -> SupportCase:
    cid = await h.conversation_id()
    case, _opened = await h.c.cases.open_case(cid, PHONE, "courier", "normal", datetime.now(UTC))
    return case


async def test_alert_owner_sends_the_override_text_when_given(h: Harness) -> None:
    case = await _fresh_case(h)
    await conv.alert_owner(h.c, await _wa_cfg(h), OWNER, case, text="custom intake summary")
    assert h.ops_alerts == [(OWNER, "custom intake summary")]


async def test_alert_owner_falls_back_to_open_alert_text_without_override(h: Harness) -> None:
    case = await _fresh_case(h)
    await conv.alert_owner(h.c, await _wa_cfg(h), OWNER, case)
    assert len(h.ops_alerts) == 1
    assert h.ops_alerts[0][0] == OWNER
    assert h.ops_alerts[0][1] == conv.open_alert_text(case)
