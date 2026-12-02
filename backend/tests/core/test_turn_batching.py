"""Unit tests for the burst-batching coordinator, driven by a fake clock/sleep on the in-memory
store (no real waiting)."""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from app.core import turn_batching as tb
from app.core.turn_batching import (
    LEASE_SECONDS,
    MAX_BATCH_CHARS,
    MAX_ROUNDS,
    AnswerBatch,
    Batch,
    collect_batch,
    combine_texts,
    lead_turns,
)
from app.store.base import StoredMessage
from app.store.memory import InMemoryConversationStore

USER = "+919999999999"
Hook = Callable[[], Awaitable[None]]


class FakeTime:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []
        # One hook per sleep call, consumed in order: simulates messages arriving mid-debounce.
        self.on_sleep: list[Hook] = []

    def clock(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds
        if self.on_sleep:
            await self.on_sleep.pop(0)()


@pytest.fixture
def fake_time(monkeypatch: pytest.MonkeyPatch) -> FakeTime:
    ft = FakeTime()
    monkeypatch.setattr(tb, "_sleep", ft.sleep)
    monkeypatch.setattr(tb, "_clock", ft.clock)
    return ft


@pytest.fixture
async def store() -> InMemoryConversationStore:
    return InMemoryConversationStore()


async def _conv(store: InMemoryConversationStore) -> int:
    return await store.get_or_create(USER)


def _marking_answer(
    store: InMemoryConversationStore,
    answered: list[Batch],
    on_answer: Callable[[int], Awaitable[None]] | None = None,
) -> AnswerBatch:
    async def answer(batch: Batch) -> bool:
        answered.append(batch)
        if on_answer is not None:
            await on_answer(len(answered))
        await store.mark_answered(batch.ids)
        return True

    return answer


async def _lease_is_free(store: InMemoryConversationStore, conv: int) -> bool:
    now = datetime.now(UTC)
    claimed = await store.claim_turn(conv, "probe", now, now + timedelta(seconds=90))
    if claimed:
        await store.release_turn(conv, "probe")
    return claimed


async def test_single_message_waits_one_debounce(
    fake_time: FakeTime, store: InMemoryConversationStore
) -> None:
    conv = await _conv(store)
    mid = await store.append_inbound(conv, "hi", None)
    batch = await collect_batch(store, conv, await store.unanswered_user_messages(conv))
    assert fake_time.sleeps == [3.0]
    assert batch == Batch(ids=(mid,), text="hi")


async def test_debounce_restarts_on_new_messages_and_is_capped_at_eight_seconds(
    fake_time: FakeTime, store: InMemoryConversationStore
) -> None:
    conv = await _conv(store)
    first = await store.append_inbound(conv, "one", None)
    texts = iter(["two", "three", "four"])

    async def arrive() -> None:
        await store.append_inbound(conv, next(texts), None)

    fake_time.on_sleep = [arrive, arrive, arrive]
    batch = await collect_batch(store, conv, await store.unanswered_user_messages(conv))
    assert fake_time.sleeps == [3.0, 3.0, 2.0]
    assert batch is not None
    assert batch.text == "one\ntwo\nthree\nfour"
    assert batch.ids[0] == first and len(batch.ids) == 4


async def test_collect_batch_is_none_when_everything_was_answered_meanwhile(
    fake_time: FakeTime, store: InMemoryConversationStore
) -> None:
    conv = await _conv(store)
    mid = await store.append_inbound(conv, "hi", None)

    async def answered_elsewhere() -> None:
        await store.mark_answered([mid])

    fake_time.on_sleep = [answered_elsewhere]
    assert await collect_batch(store, conv, await store.unanswered_user_messages(conv)) is None


def test_combine_texts_joins_in_order_and_truncates() -> None:
    assert combine_texts(["a", "b"]) == "a\nb"
    combined = combine_texts(["x" * 3000, "y" * 3000])
    assert len(combined) == MAX_BATCH_CHARS
    assert combined.startswith("x" * 3000 + "\n")


async def test_non_leader_returns_without_answering(
    fake_time: FakeTime, store: InMemoryConversationStore
) -> None:
    conv = await _conv(store)
    now = datetime.now(UTC)
    assert await store.claim_turn(conv, "other-leader", now, now + timedelta(seconds=90))
    await store.append_inbound(conv, "hi", None)
    answered: list[Batch] = []
    assert await lead_turns(store, conv, _marking_answer(store, answered)) == 0
    assert answered == []
    assert [m.content for m in await store.unanswered_user_messages(conv)] == ["hi"]


async def test_leader_answers_a_burst_once_and_releases_the_lease(
    fake_time: FakeTime, store: InMemoryConversationStore
) -> None:
    conv = await _conv(store)
    await store.append_inbound(conv, "a", None)
    await store.append_inbound(conv, "b", None)
    answered: list[Batch] = []
    assert await lead_turns(store, conv, _marking_answer(store, answered)) == 1
    assert [b.text for b in answered] == ["a\nb"]
    assert await store.unanswered_user_messages(conv) == []
    assert await _lease_is_free(store, conv)


async def test_lease_is_taken_for_lease_seconds(
    fake_time: FakeTime, store: InMemoryConversationStore
) -> None:
    conv = await _conv(store)
    await store.append_inbound(conv, "hi", None)
    leases: list[timedelta] = []
    real_claim = store.claim_turn

    async def spy_claim(cid: int, owner: str, now: datetime, lease_until: datetime) -> bool:
        leases.append(lease_until - now)
        return await real_claim(cid, owner, now, lease_until)

    store.claim_turn = spy_claim  # type: ignore[method-assign]
    await lead_turns(store, conv, _marking_answer(store, []))
    assert leases == [timedelta(seconds=LEASE_SECONDS)]


async def test_message_arriving_mid_answer_gets_a_follow_up_round(
    fake_time: FakeTime, store: InMemoryConversationStore
) -> None:
    conv = await _conv(store)
    await store.append_inbound(conv, "first", None)

    async def arrive_during_first(n: int) -> None:
        if n == 1:
            await store.append_inbound(conv, "second", None)

    answered: list[Batch] = []
    rounds = await lead_turns(store, conv, _marking_answer(store, answered, arrive_during_first))
    assert rounds == 2
    assert [b.text for b in answered] == ["first", "second"]


async def test_rounds_are_capped_and_leftovers_wait_for_the_next_message(
    fake_time: FakeTime, store: InMemoryConversationStore
) -> None:
    conv = await _conv(store)
    await store.append_inbound(conv, "m0", None)

    async def always_another(n: int) -> None:
        await store.append_inbound(conv, f"m{n}", None)

    answered: list[Batch] = []
    rounds = await lead_turns(store, conv, _marking_answer(store, answered, always_another))
    assert rounds == MAX_ROUNDS
    assert [b.text for b in answered] == ["m0", "m1", "m2"]
    assert [m.content for m in await store.unanswered_user_messages(conv)] == ["m3"]
    assert await _lease_is_free(store, conv)


async def test_exception_releases_the_lease_and_leaves_messages_unanswered(
    fake_time: FakeTime, store: InMemoryConversationStore
) -> None:
    conv = await _conv(store)
    await store.append_inbound(conv, "hi", None)

    async def boom(batch: Batch) -> bool:
        raise RuntimeError("llm down")

    with pytest.raises(RuntimeError):
        await lead_turns(store, conv, boom)
    assert [m.content for m in await store.unanswered_user_messages(conv)] == ["hi"]
    assert await _lease_is_free(store, conv)


async def test_answer_returning_false_stops_further_rounds(
    fake_time: FakeTime, store: InMemoryConversationStore
) -> None:
    conv = await _conv(store)
    await store.append_inbound(conv, "first", None)

    async def stop(batch: Batch) -> bool:
        await store.mark_answered(batch.ids)
        await store.append_inbound(conv, "later", None)
        return False

    assert await lead_turns(store, conv, stop) == 1
    assert [m.content for m in await store.unanswered_user_messages(conv)] == ["later"]
    assert await _lease_is_free(store, conv)


async def test_before_round_false_stops_without_answering(
    fake_time: FakeTime, store: InMemoryConversationStore
) -> None:
    conv = await _conv(store)
    await store.append_inbound(conv, "hi", None)
    answered: list[Batch] = []

    async def refuse() -> bool:
        return False

    assert await lead_turns(store, conv, _marking_answer(store, answered), before_round=refuse) == 0
    assert answered == []
    assert fake_time.sleeps == []
    assert await _lease_is_free(store, conv)


async def test_before_round_runs_once_per_round_before_the_debounce(
    fake_time: FakeTime, store: InMemoryConversationStore
) -> None:
    conv = await _conv(store)
    await store.append_inbound(conv, "first", None)
    events: list[str] = []

    async def before() -> bool:
        events.append(f"before@{len(fake_time.sleeps)}")
        return True

    async def arrive_during_first(n: int) -> None:
        if n == 1:
            await store.append_inbound(conv, "second", None)

    await lead_turns(
        store, conv, _marking_answer(store, [], arrive_during_first), before_round=before
    )
    assert events == ["before@0", "before@1"]


class _LateArrivalStore(InMemoryConversationStore):
    """A message lands while the lease is still held, right before the leader releases it, so its
    own invocation's claim fails. The leader must still answer it."""

    def __init__(self) -> None:
        super().__init__()
        self.late_sent = False

    async def release_turn(self, conversation_id: int, owner: str) -> None:
        if not self.late_sent:
            self.late_sent = True
            await self.append_inbound(conversation_id, "late", None)
            now = datetime.now(UTC)
            assert not await self.claim_turn(
                conversation_id, "late-invocation", now, now + timedelta(seconds=90)
            )
        await super().release_turn(conversation_id, owner)


async def test_arrival_racing_the_release_is_still_answered(fake_time: FakeTime) -> None:
    store = _LateArrivalStore()
    conv = await store.get_or_create(USER)
    await store.append_inbound(conv, "first", None)
    answered: list[Batch] = []
    assert await lead_turns(store, conv, _marking_answer(store, answered)) == 2
    assert [b.text for b in answered] == ["first", "late"]
    assert await store.unanswered_user_messages(conv) == []


async def test_answer_returning_true_without_marking_is_not_answered_twice(
    fake_time: FakeTime, store: InMemoryConversationStore
) -> None:
    conv = await _conv(store)
    await store.append_inbound(conv, "hi", None)
    calls: list[Batch] = []

    async def forgetful(batch: Batch) -> bool:
        calls.append(batch)
        return True

    assert await lead_turns(store, conv, forgetful) == 1
    assert len(calls) == 1
    assert [m.content for m in await store.unanswered_user_messages(conv)] == ["hi"]
    assert await _lease_is_free(store, conv)


async def test_partial_marking_failure_with_new_message_is_not_answered_twice(
    fake_time: FakeTime, store: InMemoryConversationStore
) -> None:
    conv = await _conv(store)
    await store.append_inbound(conv, "old", None)
    calls: list[Batch] = []

    async def forgetful(batch: Batch) -> bool:
        calls.append(batch)
        if len(calls) == 1:
            await store.append_inbound(conv, "new", None)
        return True

    assert await lead_turns(store, conv, forgetful) == 1
    assert len(calls) == 1


async def test_guard_does_not_block_a_legitimate_follow_up_round(
    fake_time: FakeTime, store: InMemoryConversationStore
) -> None:
    conv = await _conv(store)
    await store.append_inbound(conv, "first", None)

    async def arrive(n: int) -> None:
        if n == 1:
            await store.append_inbound(conv, "second", None)

    answered: list[Batch] = []
    assert await lead_turns(store, conv, _marking_answer(store, answered, arrive)) == 2
    assert [b.text for b in answered] == ["first", "second"]


class _SlowReleaseStore(InMemoryConversationStore):
    """release_turn parks on a gate, so a test can cancel the leader while it is releasing."""

    def __init__(self) -> None:
        super().__init__()
        self.release_started = asyncio.Event()
        self.release_gate = asyncio.Event()
        self.release_done = False

    async def release_turn(self, conversation_id: int, owner: str) -> None:
        self.release_started.set()
        await self.release_gate.wait()
        await super().release_turn(conversation_id, owner)
        self.release_done = True


async def test_second_cancel_during_release_does_not_abort_the_release(
    fake_time: FakeTime,
) -> None:
    store = _SlowReleaseStore()
    conv = await store.get_or_create(USER)
    await store.append_inbound(conv, "hi", None)
    inside_answer = asyncio.Event()

    async def hang(batch: Batch) -> bool:
        inside_answer.set()
        await asyncio.sleep(60)
        return True

    leader = asyncio.create_task(lead_turns(store, conv, hang))
    await inside_answer.wait()
    leader.cancel()
    await store.release_started.wait()
    leader.cancel()  # a second cancel lands while the release is in flight
    with pytest.raises(asyncio.CancelledError):
        await leader
    store.release_gate.set()
    for _ in range(5):
        await asyncio.sleep(0)
    assert store.release_done
    assert await _lease_is_free(store, conv)


class _FailingReleaseStore(InMemoryConversationStore):
    async def release_turn(self, conversation_id: int, owner: str) -> None:
        raise ConnectionError("secret-dsn-should-not-be-logged")


async def test_failing_release_never_masks_the_turns_exception_and_logs_ids_only(
    fake_time: FakeTime, caplog: pytest.LogCaptureFixture
) -> None:
    store = _FailingReleaseStore()
    conv = await store.get_or_create(USER)
    await store.append_inbound(conv, "private customer text", None)

    async def boom(batch: Batch) -> bool:
        raise RuntimeError("llm down")

    with caplog.at_level("WARNING", logger="app.core.turn_batching"):
        with pytest.raises(RuntimeError, match="llm down"):
            await lead_turns(store, conv, boom)
    text = caplog.text
    assert "turn lease release failed" in text and f"conversation={conv}" in text
    assert "ConnectionError" in text
    assert "secret-dsn" not in text and "private customer text" not in text


class _NoIdStore(InMemoryConversationStore):
    """Returns a row without an id (a defensive case) between two normal rows."""

    async def unanswered_user_messages(self, conversation_id: int) -> list[StoredMessage]:
        rows = await super().unanswered_user_messages(conversation_id)
        return [rows[0], replace(rows[0], id=None, content="ghost"), *rows[1:]]


async def test_messages_without_an_id_are_skipped_from_both_text_and_ids(
    fake_time: FakeTime,
) -> None:
    store = _NoIdStore()
    conv = await store.get_or_create(USER)
    one = await store.append_inbound(conv, "one", None)
    two = await store.append_inbound(conv, "two", None)
    batch = await collect_batch(store, conv, await store.unanswered_user_messages(conv))
    assert batch == Batch(ids=(one, two), text="one\ntwo")


async def test_two_concurrent_invocations_have_exactly_one_leader(
    monkeypatch: pytest.MonkeyPatch, store: InMemoryConversationStore
) -> None:
    async def yielding_sleep(seconds: float) -> None:
        await asyncio.sleep(0)

    monkeypatch.setattr(tb, "_sleep", yielding_sleep)
    conv = await _conv(store)
    await store.append_inbound(conv, "a", None)
    await store.append_inbound(conv, "b", None)
    answered: list[Batch] = []
    results = await asyncio.gather(
        lead_turns(store, conv, _marking_answer(store, answered)),
        lead_turns(store, conv, _marking_answer(store, answered)),
    )
    assert sorted(results) == [0, 1]
    assert [b.text for b in answered] == ["a\nb"]
    assert await _lease_is_free(store, conv)


async def test_cancelled_during_the_debounce_releases_the_lease_and_propagates(
    monkeypatch: pytest.MonkeyPatch, store: InMemoryConversationStore
) -> None:
    async def cancelled_sleep(seconds: float) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(tb, "_sleep", cancelled_sleep)
    conv = await _conv(store)
    await store.append_inbound(conv, "hi", None)
    answered: list[Batch] = []
    with pytest.raises(asyncio.CancelledError):
        await lead_turns(store, conv, _marking_answer(store, answered))
    assert answered == []
    assert [m.content for m in await store.unanswered_user_messages(conv)] == ["hi"]
    assert await _lease_is_free(store, conv)


async def test_everything_answered_elsewhere_means_zero_rounds_and_no_reply(
    fake_time: FakeTime, store: InMemoryConversationStore
) -> None:
    conv = await _conv(store)
    mid = await store.append_inbound(conv, "hi", None)

    async def answered_elsewhere() -> None:
        await store.mark_answered([mid])

    fake_time.on_sleep = [answered_elsewhere]
    answered: list[Batch] = []
    assert await lead_turns(store, conv, _marking_answer(store, answered)) == 0
    assert answered == []
    assert await _lease_is_free(store, conv)


class _PhantomPendingStore(InMemoryConversationStore):
    """Shows an unanswered message only while NOT leading, so every post-release re-check wants
    another attempt but the leader never finds anything to answer."""

    def __init__(self) -> None:
        super().__init__()
        self.leading = False
        self.claims = 0

    async def claim_turn(
        self, conversation_id: int, owner: str, now: datetime, lease_until: datetime
    ) -> bool:
        claimed = await super().claim_turn(conversation_id, owner, now, lease_until)
        if claimed:
            self.leading = True
            self.claims += 1
        return claimed

    async def release_turn(self, conversation_id: int, owner: str) -> None:
        self.leading = False
        await super().release_turn(conversation_id, owner)

    async def unanswered_user_messages(self, conversation_id: int) -> list[StoredMessage]:
        if self.leading:
            return []
        return [StoredMessage(role="user", content="phantom", created_at=None, id=1)]


async def test_outer_attempt_loop_is_bounded(fake_time: FakeTime) -> None:
    store = _PhantomPendingStore()
    conv = await store.get_or_create(USER)
    assert await lead_turns(store, conv, _marking_answer(store, [])) == 0
    assert store.claims == MAX_ROUNDS


async def test_day_old_unanswered_rows_are_marked_answered_and_never_reach_the_prompt(
    fake_time: FakeTime, store: InMemoryConversationStore
) -> None:
    conv = await _conv(store)
    old = datetime.now(UTC) - timedelta(days=1)
    stale = await store.append_inbound(conv, "ancient question", old)
    fresh = await store.append_inbound(conv, "new question", None)
    answered: list[Batch] = []
    assert await lead_turns(store, conv, _marking_answer(store, answered)) == 1
    assert answered == [Batch(ids=(fresh,), text="new question")]
    assert stale not in {i for b in answered for i in b.ids}
    assert await store.unanswered_user_messages(conv) == []


async def test_a_wholly_stale_pending_set_is_cleared_with_no_reply(
    fake_time: FakeTime, store: InMemoryConversationStore
) -> None:
    conv = await _conv(store)
    old = datetime.now(UTC) - timedelta(seconds=tb.STALE_UNANSWERED_SECONDS + 5)
    await store.append_inbound(conv, "old one", old)
    await store.append_inbound(conv, "old two", old)
    answered: list[Batch] = []
    assert await lead_turns(store, conv, _marking_answer(store, answered)) == 0
    assert answered == [] and fake_time.sleeps == []
    assert await store.unanswered_user_messages(conv) == []
    assert await _lease_is_free(store, conv)


async def test_a_row_just_inside_the_stale_window_is_still_answered(
    fake_time: FakeTime, store: InMemoryConversationStore
) -> None:
    conv = await _conv(store)
    recent = datetime.now(UTC) - timedelta(seconds=tb.STALE_UNANSWERED_SECONDS - 60)
    await store.append_inbound(conv, "slowish", recent)
    answered: list[Batch] = []
    assert await lead_turns(store, conv, _marking_answer(store, answered)) == 1
    assert [b.text for b in answered] == ["slowish"]
