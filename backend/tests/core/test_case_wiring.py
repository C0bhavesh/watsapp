"""run_turn-level support-case wiring: a handoff opens a case (fixed ack + owner alert) instead
of the old blanket 24h pause, the ack rule keeps a burst quiet, the AI keeps answering facts
while a case is open, and a failing case store degrades to the legacy pause."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from app.admin.controls import AdminControls, save_controls
from app.agents.base import AgentReply
from app.channels.copy import copy_for
from app.channels.whatsapp_sender import SendResult
from app.core import conversation as conv
from app.core.case_alerts import fallback_alert_text
from app.core.case_models import SupportCase
from app.deps import Container
from app.store.memory import InMemoryCaseStore
from tests.core.harness import PHONE, Harness, event

OWNER = "+919925491610"


@pytest.fixture
async def ops(h: Harness) -> list[tuple[str, str]]:
    """Configure the owner alert number; the shared `h` fixture records every ops alert."""
    await save_controls(h.c.config, AdminControls(send_mode="live", owner_alert_number=OWNER))
    return h.ops_alerts


@pytest.fixture
def events(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    seen: list[tuple[str, str]] = []
    real = conv.record_event

    async def spy(c: Container, kind: str, detail: str = "", severity: str = "error") -> None:
        seen.append((kind, detail))
        await real(c, kind, detail, severity)

    monkeypatch.setattr(conv, "record_event", spy)
    return seen


def _store(h: Harness) -> InMemoryCaseStore:
    assert isinstance(h.c.cases, InMemoryCaseStore)
    return h.c.cases


async def _open_case(h: Harness) -> SupportCase:
    h.replies.append(AgentReply("LLM text", handoff=True))
    await conv.run_turn(h.c, event("my courier lost the parcel", "wamid.open"))
    case = await h.c.cases.get_open(await h.conversation_id())
    assert case is not None
    return case


async def test_handoff_opens_a_case_sends_the_fixed_ack_and_alerts_the_owner(
    h: Harness, ops: list[tuple[str, str]]
) -> None:
    h.replies = [AgentReply("LLM text", handoff=True)]
    await conv.run_turn(h.c, event("my courier lost the parcel", "wamid.a"))
    cid = await h.conversation_id()
    assert h.sent == [copy_for("case_opened", "en")]
    case = await h.c.cases.get_open(cid)
    assert case is not None
    assert case.category == "courier"
    assert case.urgency == "normal"
    assert case.last_ack_at is not None
    assert await h.c.conversations.get_paused_until(cid) is None
    assert len(ops) == 1
    assert ops[0][0] == OWNER
    assert ops[0][1].startswith("New customer case")
    assert case.alert_sent_at is not None
    assert await h.c.conversations.get_handoff_attempted_at(cid) is not None
    thread = await h.c.conversations.find_messages_by_user_id(PHONE, limit=10)
    assert [(m.role, m.content) for m in thread][-1] == (
        "assistant", copy_for("case_opened", "en")
    )


async def test_threat_language_opens_an_urgent_case_even_if_the_llm_did_not_hand_off(
    h: Harness, ops: list[tuple[str, str]]
) -> None:
    h.replies = [AgentReply("fine", handoff=False)]
    await conv.run_turn(h.c, event("I will go to consumer court", "wamid.a"))
    case = await h.c.cases.get_open(await h.conversation_id())
    assert case is not None
    assert case.urgency == "urgent"
    assert h.sent == [copy_for("case_opened", "en")]
    assert len(ops) == 1
    assert ops[0][1].startswith("URGENT")


async def test_soft_threat_language_alone_does_not_open_a_case(
    h: Harness, ops: list[tuple[str, str]]
) -> None:
    h.replies = [AgentReply("Sure, happy to help.", handoff=False)]
    await conv.run_turn(h.c, event("I will put this on social media", "wamid.a"))
    assert await h.c.cases.get_open(await h.conversation_id()) is None
    assert h.sent == ["Sure, happy to help."]
    assert ops == []


async def test_soft_threat_language_marks_an_llm_handoff_case_urgent(
    h: Harness, ops: list[tuple[str, str]]
) -> None:
    h.replies = [AgentReply("x", handoff=True)]
    await conv.run_turn(h.c, event("I will put this on social media", "wamid.a"))
    case = await h.c.cases.get_open(await h.conversation_id())
    assert case is not None
    assert case.urgency == "urgent"
    assert ops[0][1].startswith("URGENT")


async def test_second_complaint_in_a_burst_after_the_ack_is_silent(
    h: Harness, ops: list[tuple[str, str]]
) -> None:
    await _open_case(h)
    h.replies = [AgentReply("x", handoff=True)]
    await conv.run_turn(h.c, event("still no parcel!!", "wamid.b"))
    assert h.sent == [copy_for("case_opened", "en")]
    assert await h.unanswered() == []
    thread = await h.c.conversations.find_messages_by_user_id(PHONE, limit=10)
    assert [m.role for m in thread].count("assistant") == 1
    assert h.contexts[-1].open_case is True
    assert len(ops) == 1


async def test_complaint_six_hours_later_gets_the_short_reack(
    h: Harness, ops: list[tuple[str, str]]
) -> None:
    case = await _open_case(h)
    store = _store(h)
    assert case.last_ack_at is not None
    store._cases[case.id] = replace(
        store._cases[case.id], last_ack_at=case.last_ack_at - timedelta(hours=7)
    )
    h.replies = [AgentReply("x", handoff=True)]
    await conv.run_turn(h.c, event("any update on my complaint?", "wamid.b"))
    assert h.sent == [copy_for("case_opened", "en"), copy_for("case_still_open", "en")]
    assert len(ops) == 1
    reacked = await h.c.cases.get_open(await h.conversation_id())
    assert reacked is not None and reacked.last_ack_at is not None
    assert reacked.last_ack_at > case.last_ack_at


async def test_fact_question_during_an_open_case_gets_a_normal_ai_reply(
    h: Harness, ops: list[tuple[str, str]]
) -> None:
    case = await _open_case(h)
    h.replies = [AgentReply("Your parcel is in transit", handoff=False)]
    await conv.run_turn(h.c, event("where is my other order", "wamid.b"))
    assert h.sent[-1] == "Your parcel is in transit"
    assert h.contexts[-1].open_case is True
    touched = await h.c.cases.get_open(await h.conversation_id())
    assert touched is not None
    assert touched.last_customer_msg_at > case.last_customer_msg_at
    assert len(ops) == 1


async def test_no_open_case_means_the_agent_context_says_so(h: Harness) -> None:
    await conv.run_turn(h.c, event("where is my order", "wamid.a"))
    assert h.contexts[-1].open_case is False


async def test_ai_keeps_answering_after_a_human_reply(
    h: Harness, ops: list[tuple[str, str]]
) -> None:
    await _open_case(h)
    cid = await h.conversation_id()
    await h.c.cases.record_human_reply(cid, PHONE, datetime.now(UTC))
    h.replies = [AgentReply("It ships tomorrow", handoff=False)]
    await conv.run_turn(h.c, event("when will it ship", "wamid.b"))
    assert h.sent[-1] == "It ships tomorrow"
    assert await h.c.conversations.get_paused_until(cid) is None


async def test_case_store_failure_falls_back_to_the_legacy_24h_pause_and_still_alerts(
    h: Harness, ops: list[tuple[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def failing_open(*a: object, **k: object) -> tuple[SupportCase, bool]:
        raise RuntimeError("relation support_cases does not exist")

    monkeypatch.setattr(h.c.cases, "open_case", failing_open)
    h.replies = [AgentReply("Connecting you to our team.", handoff=True)]
    before = datetime.now(UTC)
    await conv.run_turn(h.c, event("I want a refund", "wamid.a"))
    cid = await h.conversation_id()
    # The reply was persisted before the case store failed, so the persisted fixed ack is what
    # goes out (it stays true: the owner is paged and the chat is paused for a human).
    assert h.sent == [copy_for("case_opened", "en")]
    paused = await h.c.conversations.get_paused_until(cid)
    assert paused is not None
    assert abs((paused - before) - timedelta(hours=24)) < timedelta(minutes=1)
    assert ops == [(OWNER, fallback_alert_text(PHONE))]
    assert await h.unanswered() == []


async def test_failing_handoff_bookkeeping_never_stops_the_customer_reply(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def boom(*a: object, **k: object) -> None:
        raise RuntimeError("db down")

    async def failing_open(*a: object, **k: object) -> tuple[SupportCase, bool]:
        raise RuntimeError("relation support_cases does not exist")

    monkeypatch.setattr(h.c.conversations, "mark_handoff_attempted", boom)
    monkeypatch.setattr(h.c.conversations, "pause_until", boom)
    monkeypatch.setattr(h.c.cases, "open_case", failing_open)
    h.replies = [AgentReply("Connecting you to our team.", handoff=True)]
    await conv.run_turn(h.c, event("I want a refund", "wamid.a"))
    assert h.sent == [copy_for("case_opened", "en")]


async def test_get_open_failure_does_not_break_the_turn(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def failing_get_open(conversation_id: int) -> SupportCase | None:
        raise RuntimeError("db blip")

    monkeypatch.setattr(h.c.cases, "get_open", failing_get_open)
    await conv.run_turn(h.c, event("where is my order", "wamid.a"))
    assert h.sent == ["reply1"]
    assert await h.unanswered() == []


async def test_failed_persist_with_handoff_opens_no_case(
    h: Harness, ops: list[tuple[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    h.replies = [AgentReply(text="Connecting you.", handoff=True)]

    async def failing_persist(store: object, conversation_id: int, reply: str) -> int:
        raise RuntimeError("db blip")

    monkeypatch.setattr(conv, "persist_turn", failing_persist)
    await conv.run_turn(h.c, event("a person please", "wamid.a"))
    assert h.sent == []
    assert await h.c.cases.get_open(await h.conversation_id()) is None
    assert ops == []
    assert await h.unanswered() == ["a person please"]


async def test_kill_switch_off_mid_turn_opens_no_case_and_sends_no_alert(
    h: Harness, ops: list[tuple[str, str]]
) -> None:
    h.replies = [AgentReply(text="Connecting you.", handoff=True)]

    async def switch_off(n: int) -> None:
        await save_controls(h.c.config, AdminControls(send_mode="off"))

    h.on_agent = switch_off
    await conv.run_turn(h.c, event("a person please", "wamid.a"))
    assert h.sent == []
    assert await h.c.cases.get_open(await h.conversation_id()) is None
    assert ops == []


async def test_failed_owner_alert_releases_the_claim(
    h: Harness, monkeypatch: pytest.MonkeyPatch, events: list[tuple[str, str]]
) -> None:
    await save_controls(h.c.config, AdminControls(send_mode="live", owner_alert_number=OWNER))
    attempts: list[str] = []

    async def failing_ops(
        http: object, cfg: object, to: str, text: str, timeout: float = 10.0
    ) -> SendResult:
        attempts.append(to)
        return SendResult(ok=False, status_code=500, wamid=None, error="boom")

    monkeypatch.setattr(conv, "send_ops_alert", failing_ops)
    case = await _open_case(h)
    assert h.sent == [copy_for("case_opened", "en")]
    assert attempts == [OWNER]
    assert ("turn_fallback", "owner_alert_failed") in events
    assert case.alert_sent_at is None


async def test_owner_alert_is_not_sent_twice_for_an_already_claimed_case(
    h: Harness, ops: list[tuple[str, str]]
) -> None:
    case = await _open_case(h)
    assert len(ops) == 1
    await conv._alert_owner(h.c, await _wa_cfg(h), OWNER, case)
    assert len(ops) == 1


async def test_missing_owner_number_sends_no_alert_and_claims_nothing(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    alerts: list[str] = []

    async def fake_ops(
        http: object, cfg: object, to: str, text: str, timeout: float = 10.0
    ) -> SendResult:
        alerts.append(text)
        return SendResult(ok=True, status_code=200, wamid="wamid.ops", error=None)

    monkeypatch.setattr(conv, "send_ops_alert", fake_ops)
    case = await _open_case(h)
    assert alerts == []
    assert case.alert_sent_at is None


async def test_shadow_mode_opens_no_case_and_sends_no_ack_or_alert(
    h: Harness, ops: list[tuple[str, str]]
) -> None:
    await save_controls(h.c.config, AdminControls(send_mode="shadow", owner_alert_number=OWNER))
    h.replies = [AgentReply("x", handoff=True)]
    await conv.run_turn(h.c, event("I received a damaged kurta", "wamid.a"))
    cid = await h.conversation_id()
    assert await h.c.cases.get_open(cid) is None
    assert await h.c.conversations.get_paused_until(cid) is None
    assert await h.c.conversations.get_handoff_attempted_at(cid) is None
    assert h.sent == []
    assert ops == []
    # The shadow draft still shows what the live bot would have said: the fixed ack.
    thread = await h.c.conversations.find_messages_by_user_id(PHONE, limit=10)
    assert thread[-1].content == copy_for("case_opened", "en")
    assert await h.unanswered() == []


async def test_allowlist_mode_non_allowlisted_customer_opens_no_case_or_alert(
    h: Harness, ops: list[tuple[str, str]]
) -> None:
    await save_controls(
        h.c.config,
        AdminControls(
            send_mode="allowlist", allowlist_phones=["+918000000000"], owner_alert_number=OWNER
        ),
    )
    h.replies = [AgentReply("x", handoff=True)]
    await conv.run_turn(h.c, event("I want a refund", "wamid.a"))
    assert await h.c.cases.get_open(await h.conversation_id()) is None
    assert h.sent == []
    assert ops == []


async def test_shadow_mode_complaint_on_an_open_case_is_persisted_not_swallowed(
    h: Harness, ops: list[tuple[str, str]]
) -> None:
    case = await _open_case(h)
    await save_controls(h.c.config, AdminControls(send_mode="shadow", owner_alert_number=OWNER))
    h.replies = [AgentReply("draft reply", handoff=True)]
    await conv.run_turn(h.c, event("still nothing!!", "wamid.b"))
    assert await h.unanswered() == []
    thread = await h.c.conversations.find_messages_by_user_id(PHONE, limit=10)
    assert thread[-1].content == "draft reply"
    unchanged = await h.c.cases.get_open(await h.conversation_id())
    assert unchanged == case


async def test_quiet_path_mark_failure_records_batch_mark_failed(
    h: Harness,
    ops: list[tuple[str, str]],
    monkeypatch: pytest.MonkeyPatch,
    events: list[tuple[str, str]],
) -> None:
    await _open_case(h)

    async def failing_mark(ids: list[int]) -> None:
        raise RuntimeError("db blip")

    monkeypatch.setattr(h.c.conversations, "mark_answered", failing_mark)
    h.replies = [AgentReply("x", handoff=True)]
    await conv.run_turn(h.c, event("still no parcel!!", "wamid.b"))
    assert ("turn_fallback", "batch_mark_failed") in events
    assert ("turn_fallback", "turn_exception") not in events
    assert h.sent == [copy_for("case_opened", "en")]
    assert await h.unanswered() == ["still no parcel!!"]


async def test_claim_failure_still_sends_the_owner_alert(
    h: Harness, ops: list[tuple[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def failing_claim(*a: object, **k: object) -> bool:
        raise RuntimeError("db blip")

    monkeypatch.setattr(h.c.cases, "claim_notification", failing_claim)
    await _open_case(h)
    assert len(ops) == 1
    assert ops[0][1].startswith("New customer case")


async def test_case_resolved_during_the_llm_call_opens_a_fresh_case_with_the_full_ack(
    h: Harness, ops: list[tuple[str, str]]
) -> None:
    first = await _open_case(h)
    cid = await h.conversation_id()

    async def resolve_meanwhile(n: int) -> None:
        if n == 2:
            await h.c.cases.resolve(first.id, datetime.now(UTC), "admin")

    h.on_agent = resolve_meanwhile
    h.replies = [AgentReply("x", handoff=True)]
    await conv.run_turn(h.c, event("it is damaged too", "wamid.b"))
    fresh = await h.c.cases.get_open(cid)
    assert fresh is not None and fresh.id != first.id
    assert h.sent == [copy_for("case_opened", "en"), copy_for("case_opened", "en")]
    assert len(ops) == 2


async def _wa_cfg(h: Harness) -> conv.WhatsAppConfig:
    cfg = await conv.load_whatsapp_config(h.c.config)
    assert cfg is not None
    return cfg
