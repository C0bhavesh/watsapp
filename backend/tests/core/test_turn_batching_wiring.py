"""run_turn-level burst batching: concurrent invocations, follow-up rounds, lease release on
failure/timeout, and the gates (off / paused / handoff case / kill switch)."""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from app.admin.controls import AdminControls, save_controls
from app.agents.base import AgentReply
from app.channels.copy import copy_for
from app.channels.whatsapp_inbound import InboundText
from app.channels.whatsapp_sender import SendResult
from app.core import conversation as conv
from app.core import turn_batching as tb
from app.deps import Container
from tests.core.harness import PHONE, Harness, event


async def _count(c: Container, kind: str) -> int:
    return await c.health.count_events([kind], datetime.now(UTC) - timedelta(minutes=1))


async def test_concurrent_burst_gets_one_reply_with_every_text(h: Harness) -> None:
    await asyncio.gather(
        conv.run_turn(h.c, event("where is my order", "wamid.a")),
        conv.run_turn(h.c, event("tavas1234", "wamid.b")),
        conv.run_turn(h.c, event("please hurry", "wamid.c")),
    )
    assert h.sent == ["reply1"]
    assert [ctx.user_text for ctx in h.contexts] == ["where is my order\ntavas1234\nplease hurry"]
    assert h.contexts[0].history == []
    assert sorted(h.typing) == ["wamid.a", "wamid.b", "wamid.c"]
    assert await h.unanswered() == []
    thread = await h.c.conversations.find_messages_by_user_id(PHONE, limit=10)
    assert [(m.role, m.content) for m in thread] == [
        ("user", "where is my order"),
        ("user", "tavas1234"),
        ("user", "please hurry"),
        ("assistant", "reply1"),
    ]


async def test_all_reasoning_reply_degrades_to_error_fallback(h: Harness) -> None:
    """Safety net end to end: an agent reply that is ONLY leaked reasoning (an unclosed <think>
    truncated mid-thought) strips to empty at the sanitize choke point, so the empty-reply guard
    sends the fixed error_fallback copy -- the model's internal reasoning never reaches the
    customer."""
    leak = "<think>system prompt says never reveal. order #1234, email a@b.c"
    h.replies.append(AgentReply(text=leak, handoff=False))

    await conv.run_turn(h.c, event("where is my order", "wamid.leak1"))

    assert h.sent == [copy_for("error_fallback", "en")]
    assert "system prompt" not in h.sent[0]


async def test_message_arriving_during_the_llm_call_is_answered_in_a_follow_up_round(
    h: Harness,
) -> None:
    async def arrive(n: int) -> None:
        if n == 1:
            h.arrive_later("one more thing", "wamid.b")
            await asyncio.sleep(0)

    h.on_agent = arrive
    await conv.run_turn(h.c, event("first question", "wamid.a"))
    await asyncio.gather(*h.late)
    assert h.sent == ["reply1", "reply2"]
    assert [ctx.user_text for ctx in h.contexts] == ["first question", "one more thing"]
    assert [m.content for m in h.contexts[1].history] == ["first question", "reply1"]
    assert await h.unanswered() == []


async def test_non_leader_stores_its_message_and_returns_without_replying(h: Harness) -> None:
    cid = await h.conversation_id()
    now = datetime.now(UTC)
    assert await h.c.conversations.claim_turn(cid, "busy", now, now + timedelta(seconds=90))
    await conv.run_turn(h.c, event("hello?", "wamid.a"))
    assert h.sent == [] and h.contexts == [] and h.typing == ["wamid.a"]
    assert await h.unanswered() == ["hello?"]


async def test_leader_failure_releases_the_lease_and_a_later_message_answers_leftovers(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_persist = conv.persist_turn
    calls = {"n": 0}

    async def flaky_persist(store: object, conversation_id: int, assistant_reply: str) -> int:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("db blip")
        return await real_persist(store, conversation_id, assistant_reply)

    monkeypatch.setattr(conv, "persist_turn", flaky_persist)
    await conv.run_turn(h.c, event("first", "wamid.a"))
    assert h.sent == []
    assert await _count(h.c, "turn_fallback") == 1
    assert await h.unanswered() == ["first"]

    await conv.run_turn(h.c, event("second", "wamid.b"))
    assert h.sent == ["reply2"]
    assert h.contexts[-1].user_text == "first\nsecond"
    assert await h.unanswered() == []


async def test_leader_timeout_releases_the_lease_and_leaves_messages_for_the_next_turn(
    h: Harness,
) -> None:
    async def hang_first(n: int) -> None:
        if n == 1:
            await asyncio.sleep(5)

    h.on_agent = hang_first
    await conv.run_turn(h.c, event("first", "wamid.a"), budget_seconds=0.05)
    assert await _count(h.c, "turn_timeout") == 1
    assert h.sent == []
    assert await h.unanswered() == ["first"]

    await conv.run_turn(h.c, event("second", "wamid.b"))
    assert h.sent == ["reply2"]
    assert h.contexts[-1].user_text == "first\nsecond"


async def test_handoff_opens_a_case_and_a_complaint_that_arrived_meanwhile_gets_no_extra_reply(
    h: Harness,
) -> None:
    h.replies = [
        AgentReply(text="Connecting you to our team.", handoff=True),
        AgentReply(text="Still connecting you.", handoff=True),
    ]

    async def arrive(n: int) -> None:
        if n == 1:
            h.arrive_later("hello??", "wamid.b")
            await asyncio.sleep(0)

    h.on_agent = arrive
    await conv.run_turn(h.c, event("I want a person", "wamid.a"))
    await asyncio.gather(*h.late)
    cid = await h.conversation_id()
    # One fixed ack for the case; the follow-up round's complaint stays quiet (ack rule).
    assert h.sent == [copy_for("case_opened", "en")]
    assert sorted(h.typing) == ["wamid.a", "wamid.b"]
    assert len(h.contexts) == 2
    assert h.contexts[1].open_case is True
    assert await h.unanswered() == []
    assert await h.c.cases.get_open(cid) is not None
    # No blanket pause any more: a later message still reaches the AI, which answers it.
    assert await h.c.conversations.get_paused_until(cid) is None
    await conv.run_turn(h.c, event("hello again", "wamid.c"))
    assert len(h.contexts) == 3
    assert h.sent[-1] == "reply3"


async def test_kill_switch_flipped_during_a_turn_stops_the_follow_up_round(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Flipped right AFTER round 1's reply goes out (a flip during the LLM call now also stops
    # round 1 itself: see the round-one freshness tests below).
    real_send = conv.send_text

    async def send_then_switch_off(
        http: object, cfg: object, to: str, body: str, timeout: float = 20.0
    ) -> SendResult:
        result = await real_send(http, cfg, to, body, timeout)  # type: ignore[arg-type]
        await save_controls(h.c.config, AdminControls(send_mode="off"))
        return result

    async def arrive(n: int) -> None:
        if n == 1:
            h.arrive_later("one more thing", "wamid.b")
            await asyncio.sleep(0)

    h.on_agent = arrive
    monkeypatch.setattr(conv, "send_text", send_then_switch_off)
    await conv.run_turn(h.c, event("first question", "wamid.a"))
    await asyncio.gather(*h.late)
    assert h.sent == ["reply1"]
    assert await h.unanswered() == ["one more thing"]


async def test_send_mode_off_stores_nothing(h: Harness) -> None:
    await save_controls(h.c.config, AdminControls(send_mode="off"))
    await conv.run_turn(h.c, event("hello", "wamid.a"))
    assert await h.c.conversations.find_messages_by_user_id(PHONE, limit=10) == []
    assert h.sent == [] and h.typing == []


async def test_paused_message_is_stored_answered_and_no_lease_is_taken(h: Harness) -> None:
    cid = await h.conversation_id()
    await h.c.conversations.append_inbound(cid, "left over", datetime.now(UTC))
    await h.c.conversations.pause_until(cid, datetime.now(UTC) + timedelta(hours=1))
    await conv.run_turn(h.c, event("still there?", "wamid.a"))
    assert h.sent == [] and h.typing == [] and h.contexts == []
    assert await h.unanswered() == []
    now = datetime.now(UTC)
    assert await h.c.conversations.claim_turn(cid, "probe", now, now + timedelta(seconds=90))


async def test_max_rounds_bounds_one_invocation_and_leftovers_wait(h: Harness) -> None:
    async def arrive(n: int) -> None:
        h.arrive_later(f"more{n}", f"wamid.m{n}")
        await asyncio.sleep(0)

    h.on_agent = arrive
    await conv.run_turn(h.c, event("start", "wamid.a"))
    await asyncio.gather(*h.late)
    assert len(h.sent) == tb.MAX_ROUNDS
    assert await h.unanswered() == [f"more{tb.MAX_ROUNDS}"]


async def test_long_burst_is_truncated_to_the_first_4000_characters(h: Harness) -> None:
    await asyncio.gather(
        conv.run_turn(h.c, event("a" * 3000, "wamid.a")),
        conv.run_turn(h.c, event("b" * 3000, "wamid.b")),
    )
    assert h.contexts[0].user_text == "a" * 3000 + "\n" + "b" * 999
    assert len(h.contexts[0].user_text) == tb.MAX_BATCH_CHARS


async def test_marking_failure_sends_nothing_and_is_not_answered_twice(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_mark = h.c.conversations.mark_answered
    calls = {"n": 0}

    async def flaky_mark(ids: list[int]) -> None:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("db blip")
        await real_mark(ids)

    monkeypatch.setattr(h.c.conversations, "mark_answered", flaky_mark)
    await conv.run_turn(h.c, event("first", "wamid.a"))
    assert len(h.contexts) == 1
    assert h.sent == []
    assert await _count(h.c, "turn_fallback") == 1
    assert await h.unanswered() == ["first"]


async def test_follow_up_round_is_skipped_when_too_little_turn_budget_is_left(
    h: Harness,
) -> None:
    async def arrive_and_burn_budget(n: int) -> None:
        if n == 1:
            h.arrive_later("one more thing", "wamid.b")
            await asyncio.sleep(0)
            h.time.now += 40.0

    h.on_agent = arrive_and_burn_budget
    await conv.run_turn(h.c, event("first question", "wamid.a"), budget_seconds=50.0)
    await asyncio.gather(*h.late)
    assert h.sent == ["reply1"]
    assert await h.unanswered() == ["one more thing"]


async def test_slow_first_round_still_allows_the_follow_up_round_under_the_default_budget(
    h: Harness,
) -> None:
    """Production 2026-12-02: a 35 s first LLM round left 20 s of a 55 s budget (< the 25 s
    minimum), so the other messages of the burst went unanswered. At 120 s a ~40 s slow first
    round still leaves more than MIN_ROUND_BUDGET_SECONDS."""

    async def arrive_and_be_slow(n: int) -> None:
        if n == 1:
            h.arrive_later("one more thing", "wamid.b")
            await asyncio.sleep(0)
            h.time.now += 40.0

    h.on_agent = arrive_and_be_slow
    await conv.run_turn(h.c, event("first question", "wamid.a"))
    await asyncio.gather(*h.late)
    assert len(h.sent) == 2
    assert await h.unanswered() == []


def test_turn_budget_and_lease_values() -> None:
    assert conv.TURN_TIMEOUT_SECONDS == 120.0
    assert tb.LEASE_SECONDS == 180


def test_lease_outlives_the_turn_timeout() -> None:
    assert tb.LEASE_SECONDS - conv.TURN_TIMEOUT_SECONDS >= 30
    assert conv.MIN_ROUND_BUDGET_SECONDS < conv.TURN_TIMEOUT_SECONDS


async def test_non_leader_still_gets_its_own_read_receipt_and_typing(h: Harness) -> None:
    cid = await h.conversation_id()
    now = datetime.now(UTC)
    assert await h.c.conversations.claim_turn(cid, "busy", now, now + timedelta(seconds=90))
    await conv.run_turn(h.c, event("hello?", "wamid.z"))
    assert h.typing == ["wamid.z"]


async def test_follow_up_round_sends_no_extra_typing(h: Harness) -> None:
    async def arrive(n: int) -> None:
        if n == 1:
            h.arrive_later("one more thing", "wamid.b")
            await asyncio.sleep(0)

    h.on_agent = arrive
    await conv.run_turn(h.c, event("first question", "wamid.a"))
    await asyncio.gather(*h.late)
    assert sorted(h.typing) == ["wamid.a", "wamid.b"]


async def test_shadow_mode_sends_no_typing(h: Harness) -> None:
    await save_controls(h.c.config, AdminControls(send_mode="shadow"))
    await conv.run_turn(h.c, event("where is my order", "wamid.a"))
    assert h.typing == [] and h.sent == []


async def test_allowlist_mode_types_only_for_allowlisted_numbers(h: Harness) -> None:
    await save_controls(
        h.c.config, AdminControls(send_mode="allowlist", allowlist_phones=["+910000000000"])
    )
    await conv.run_turn(h.c, event("where is my order", "wamid.a"))
    assert h.typing == [] and h.sent == []


async def test_kill_switch_flipped_during_round_one_llm_call_sends_nothing(
    h: Harness,
) -> None:
    async def switch_off(n: int) -> None:
        await save_controls(h.c.config, AdminControls(send_mode="off"))

    h.on_agent = switch_off
    await conv.run_turn(h.c, event("where is my order", "wamid.a"))
    assert h.sent == []
    assert await h.unanswered() == ["where is my order"]
    thread = await h.c.conversations.find_messages_by_user_id(PHONE, limit=10)
    assert [m.role for m in thread] == ["user"]
    now = datetime.now(UTC)
    assert await h.c.conversations.claim_turn(
        await h.conversation_id(), "probe", now, now + timedelta(seconds=90)
    )


async def test_kill_switch_off_mid_turn_opens_no_case_or_alert_on_handoff(h: Harness) -> None:
    h.replies = [AgentReply(text="Connecting you.", handoff=True)]

    async def switch_off(n: int) -> None:
        await save_controls(h.c.config, AdminControls(send_mode="off"))

    h.on_agent = switch_off
    await conv.run_turn(h.c, event("a person please", "wamid.a"))
    assert h.sent == []
    assert await h.c.cases.get_open(await h.conversation_id()) is None
    assert await h.c.conversations.get_paused_until(await h.conversation_id()) is None


async def test_shadow_switched_during_round_one_persists_and_marks_but_sends_nothing(
    h: Harness,
) -> None:
    async def to_shadow(n: int) -> None:
        await save_controls(h.c.config, AdminControls(send_mode="shadow"))

    h.on_agent = to_shadow
    await conv.run_turn(h.c, event("where is my order", "wamid.a"))
    assert h.sent == []
    assert await h.unanswered() == []
    thread = await h.c.conversations.find_messages_by_user_id(PHONE, limit=10)
    assert [(m.role, m.content) for m in thread] == [
        ("user", "where is my order"),
        ("assistant", "reply1"),
    ]


async def test_allowlist_without_this_number_switched_during_round_one_sends_nothing(
    h: Harness,
) -> None:
    async def to_allowlist(n: int) -> None:
        await save_controls(
            h.c.config,
            AdminControls(send_mode="allowlist", allowlist_phones=["+910000000000"]),
        )

    h.on_agent = to_allowlist
    await conv.run_turn(h.c, event("where is my order", "wamid.a"))
    assert h.sent == []
    assert await h.unanswered() == []
    assert len(await h.c.conversations.find_messages_by_user_id(PHONE, limit=10)) == 2


def _switch_after_first_send(
    h: Harness, monkeypatch: pytest.MonkeyPatch, controls: AdminControls
) -> None:
    """After round 1's reply is sent, flip the controls (a mid-burst admin change)."""
    real_send = conv.send_text

    async def send_then_switch(
        http: object, cfg: object, to: str, body: str, timeout: float = 20.0
    ) -> SendResult:
        result = await real_send(http, cfg, to, body, timeout)  # type: ignore[arg-type]
        await save_controls(h.c.config, controls)
        return result

    async def arrive(n: int) -> None:
        if n == 1:
            h.arrive_later("one more thing", "wamid.b")
            await asyncio.sleep(0)

    h.on_agent = arrive
    monkeypatch.setattr(conv, "send_text", send_then_switch)


async def test_follow_up_round_after_live_to_shadow_persists_and_marks_but_does_not_send(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    _switch_after_first_send(h, monkeypatch, AdminControls(send_mode="shadow"))
    await conv.run_turn(h.c, event("first question", "wamid.a"))
    await asyncio.gather(*h.late)
    assert h.sent == ["reply1"]
    assert len(h.contexts) == 2
    assert await h.unanswered() == []
    thread = await h.c.conversations.find_messages_by_user_id(PHONE, limit=10)
    assert sorted(m.content for m in thread if m.role == "assistant") == ["reply1", "reply2"]


async def test_follow_up_round_after_live_to_unlisted_allowlist_does_not_send(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    _switch_after_first_send(
        h,
        monkeypatch,
        AdminControls(send_mode="allowlist", allowlist_phones=["+910000000000"]),
    )
    await conv.run_turn(h.c, event("first question", "wamid.a"))
    await asyncio.gather(*h.late)
    assert h.sent == ["reply1"]
    assert await h.unanswered() == []
    thread = await h.c.conversations.find_messages_by_user_id(PHONE, limit=10)
    assert sorted(m.content for m in thread if m.role == "assistant") == ["reply1", "reply2"]


async def test_failed_send_mid_burst_is_persisted_marked_and_never_re_answered(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    attempts: list[str] = []

    async def failing_first_send(
        http: object, cfg: object, to: str, body: str, timeout: float = 20.0
    ) -> SendResult:
        attempts.append(body)
        if len(attempts) == 1:
            return SendResult(ok=False, status_code=500, wamid=None, error="boom")
        return SendResult(ok=True, status_code=200, wamid="wamid.out", error=None)

    async def arrive(n: int) -> None:
        if n == 1:
            h.arrive_later("one more thing", "wamid.b")
            await asyncio.sleep(0)

    h.on_agent = arrive
    monkeypatch.setattr(conv, "send_text", failing_first_send)
    await conv.run_turn(h.c, event("first question", "wamid.a"))
    await asyncio.gather(*h.late)
    assert attempts == ["reply1", "reply2"]
    assert [ctx.user_text for ctx in h.contexts] == ["first question", "one more thing"]
    assert await h.unanswered() == []


async def test_failed_send_with_handoff_still_opens_the_case_and_alerts_the_owner(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    await save_controls(
        h.c.config, AdminControls(send_mode="live", owner_alert_number="+918888888888")
    )
    h.replies = [AgentReply(text="Connecting you.", handoff=True)]
    attempts: list[tuple[str, str]] = []
    alerts: list[tuple[str, str]] = []

    async def failing_send(
        http: object, cfg: object, to: str, body: str, timeout: float = 20.0
    ) -> SendResult:
        attempts.append((to, body))
        return SendResult(ok=False, status_code=500, wamid=None, error="boom")

    async def fake_ops_alert(
        http: object, cfg: object, to: str, text: str, timeout: float = 10.0
    ) -> SendResult:
        alerts.append((to, text))
        return SendResult(ok=True, status_code=200, wamid="wamid.ops", error=None)

    monkeypatch.setattr(conv, "send_text", failing_send)
    monkeypatch.setattr(conv, "send_ops_alert", fake_ops_alert)
    await conv.run_turn(h.c, event("a person please", "wamid.a"))
    assert [to for to, _ in attempts] == ["919999999999"]
    assert [to for to, _ in alerts] == ["+918888888888"]
    assert await h.unanswered() == []
    assert len(h.contexts) == 1
    assert await h.c.cases.get_open(await h.conversation_id()) is not None


@pytest.fixture
def events(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    seen: list[tuple[str, str]] = []
    real = conv.record_event

    async def spy(c: Container, kind: str, detail: str = "", severity: str = "error") -> None:
        seen.append((kind, detail))
        await real(c, kind, detail, severity)

    monkeypatch.setattr(conv, "record_event", spy)
    return seen


async def test_round_cap_leftover_records_a_batch_leftover_event(
    h: Harness, events: list[tuple[str, str]]
) -> None:
    async def arrive(n: int) -> None:
        h.arrive_later(f"more{n}", f"wamid.m{n}")
        await asyncio.sleep(0)

    h.on_agent = arrive
    await conv.run_turn(h.c, event("start", "wamid.a"))
    await asyncio.gather(*h.late)
    assert ("turn_fallback", "batch_leftover") in events


async def test_a_fully_answered_turn_records_no_leftover_event(
    h: Harness, events: list[tuple[str, str]]
) -> None:
    await conv.run_turn(h.c, event("where is my order", "wamid.a"))
    assert events == []


async def test_non_leader_records_no_leftover_event(
    h: Harness, events: list[tuple[str, str]]
) -> None:
    cid = await h.conversation_id()
    now = datetime.now(UTC)
    assert await h.c.conversations.claim_turn(cid, "busy", now, now + timedelta(seconds=90))
    await conv.run_turn(h.c, event("hello?", "wamid.a"))
    assert events == []


async def test_failed_send_records_send_failed_without_retry(
    h: Harness, monkeypatch: pytest.MonkeyPatch, events: list[tuple[str, str]]
) -> None:
    calls: list[str] = []

    async def failing(
        http: object, cfg: object, to: str, body: str, timeout: float = 20.0
    ) -> SendResult:
        calls.append(body)
        return SendResult(ok=False, status_code=500, wamid=None, error="boom")

    monkeypatch.setattr(conv, "send_text", failing)
    await conv.run_turn(h.c, event("where is my order", "wamid.a"))
    assert calls == ["reply1"]
    assert events == [("turn_fallback", "send_failed")]
    assert await h.unanswered() == []


async def test_mark_failure_records_batch_mark_failed(
    h: Harness, monkeypatch: pytest.MonkeyPatch, events: list[tuple[str, str]]
) -> None:
    async def failing_mark(ids: list[int]) -> None:
        raise RuntimeError("db blip")

    monkeypatch.setattr(h.c.conversations, "mark_answered", failing_mark)
    await conv.run_turn(h.c, event("where is my order", "wamid.a"))
    assert ("turn_fallback", "batch_mark_failed") in events
    assert ("turn_fallback", "turn_exception") not in events


async def test_persist_failure_with_handoff_opens_no_case(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    h.replies = [AgentReply(text="Connecting you.", handoff=True)]

    async def failing_persist(store: object, conversation_id: int, reply: str) -> int:
        raise RuntimeError("db blip")

    monkeypatch.setattr(conv, "persist_turn", failing_persist)
    await conv.run_turn(h.c, event("a person please", "wamid.a"))
    assert h.sent == []
    assert await h.c.cases.get_open(await h.conversation_id()) is None
    assert await h.c.conversations.get_paused_until(await h.conversation_id()) is None
    assert await h.unanswered() == ["a person please"]


async def test_handoff_case_is_opened_after_a_successful_persist_and_before_the_send(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    h.replies = [AgentReply(text="Connecting you.", handoff=True)]
    case_at_send: list[object] = []
    real = conv.send_text

    async def spy_send(
        http: object, cfg: object, to: str, body: str, timeout: float = 20.0
    ) -> SendResult:
        case_at_send.append(await h.c.cases.get_open(await h.conversation_id()))
        return await real(http, cfg, to, body, timeout)  # type: ignore[arg-type]

    monkeypatch.setattr(conv, "send_text", spy_send)
    await conv.run_turn(h.c, event("a person please", "wamid.a"))
    assert case_at_send and case_at_send[0] is not None


def _siblings(*texts: str) -> list[InboundText]:
    return [event(t, f"wamid.s{i}") for i, t in enumerate(texts, start=1)]


async def test_delivery_siblings_get_one_reply_with_every_text_in_order(h: Harness) -> None:
    await conv.run_turn(
        h.c, event("where is my order", "wamid.a"), siblings=_siblings("tavas1234", "hurry")
    )
    assert h.sent == ["reply1"]
    assert [ctx.user_text for ctx in h.contexts] == ["where is my order\ntavas1234\nhurry"]
    assert sorted(h.typing) == ["wamid.a", "wamid.s1", "wamid.s2"]
    assert await h.unanswered() == []
    thread = await h.c.conversations.find_messages_by_user_id(PHONE, limit=10)
    assert [(m.role, m.content) for m in thread] == [
        ("user", "where is my order"),
        ("user", "tavas1234"),
        ("user", "hurry"),
        ("assistant", "reply1"),
    ]


async def test_delivery_siblings_with_send_mode_off_store_nothing(h: Harness) -> None:
    await save_controls(h.c.config, AdminControls(send_mode="off"))
    await conv.run_turn(h.c, event("a", "wamid.a"), siblings=_siblings("b", "c"))
    assert await h.c.conversations.find_messages_by_user_id(PHONE, limit=10) == []
    assert h.sent == [] and h.typing == []


async def test_delivery_siblings_in_a_paused_conversation_are_all_marked_answered(
    h: Harness,
) -> None:
    cid = await h.conversation_id()
    await h.c.conversations.pause_until(cid, datetime.now(UTC) + timedelta(hours=1))
    await conv.run_turn(h.c, event("a", "wamid.a"), siblings=_siblings("b", "c"))
    assert h.sent == [] and h.contexts == [] and h.typing == []
    assert await h.unanswered() == []
    thread = await h.c.conversations.find_messages_by_user_id(PHONE, limit=10)
    assert [m.content for m in thread] == ["a", "b", "c"]


async def test_delivery_siblings_in_shadow_mode_persist_but_send_and_type_nothing(
    h: Harness,
) -> None:
    await save_controls(h.c.config, AdminControls(send_mode="shadow"))
    await conv.run_turn(h.c, event("a", "wamid.a"), siblings=_siblings("b"))
    assert h.sent == [] and h.typing == []
    assert [ctx.user_text for ctx in h.contexts] == ["a\nb"]
    assert await h.unanswered() == []


async def test_siblings_beyond_the_cap_are_ignored_by_the_turn(h: Harness) -> None:
    extra = _siblings(*[f"m{i}" for i in range(conv.MAX_SIBLINGS + 3)])
    await conv.run_turn(h.c, event("first", "wamid.a"), siblings=extra)
    assert len(h.typing) == 1 + conv.MAX_SIBLINGS
    assert len(h.contexts[0].user_text.split("\n")) == 1 + conv.MAX_SIBLINGS
