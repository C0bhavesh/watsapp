"""Store-agnostic parity scenarios for message batching (2026-12-02 spec).

Each case gets a fresh ConversationStore and a unique user_id and asserts one behavior. The SAME
functions run against InMemoryConversationStore (test_turn_batching_store.py) and, gated on
TEST_DATABASE_URL, PostgresConversationStore (test_turn_batching_store_pg.py), so the two
implementations are held to identical semantics. Not collected by pytest (no test_ prefix).
"""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta

from app.store.base import ConversationStore

T0 = datetime(2026, 12, 2, 10, 0, 0, tzinfo=UTC)


def _at(stamp: str | None) -> datetime:
    assert stamp is not None
    return datetime.fromisoformat(stamp)


async def case_append_inbound_keeps_arrival_order_and_send_time(
    store: ConversationStore, user_id: str
) -> None:
    conv = await store.get_or_create(user_id)
    first = await store.append_inbound(conv, "where is my order", T0)
    second = await store.append_inbound(conv, "tavas1234", T0)
    pending = await store.unanswered_user_messages(conv)
    assert [m.id for m in pending] == [first, second]
    assert [m.content for m in pending] == ["where is my order", "tavas1234"]
    assert [m.role for m in pending] == ["user", "user"]
    assert [_at(m.created_at) for m in pending] == [T0, T0]


async def case_append_inbound_defaults_created_at_to_now(
    store: ConversationStore, user_id: str
) -> None:
    conv = await store.get_or_create(user_id)
    before = datetime.now(UTC) - timedelta(seconds=30)
    await store.append_inbound(conv, "hi", None)
    (message,) = await store.unanswered_user_messages(conv)
    assert before <= _at(message.created_at) <= datetime.now(UTC) + timedelta(seconds=30)


async def case_only_inbound_user_rows_are_unanswered(
    store: ConversationStore, user_id: str
) -> None:
    conv = await store.get_or_create(user_id)
    await store.append_message(conv, "user", "seeded history")
    await store.append_message(conv, "assistant", "a reply")
    fresh = await store.append_inbound(conv, "new question", None)
    assert [m.id for m in await store.unanswered_user_messages(conv)] == [fresh]


async def case_mark_answered_by_ids(store: ConversationStore, user_id: str) -> None:
    conv = await store.get_or_create(user_id)
    one = await store.append_inbound(conv, "one", None)
    two = await store.append_inbound(conv, "two", None)
    await store.mark_answered([one])
    assert [m.id for m in await store.unanswered_user_messages(conv)] == [two]
    await store.mark_answered([])
    assert [m.id for m in await store.unanswered_user_messages(conv)] == [two]
    await store.mark_answered([two])
    assert await store.unanswered_user_messages(conv) == []


async def case_unanswered_is_per_conversation(store: ConversationStore, user_id: str) -> None:
    conv = await store.get_or_create(user_id)
    other = await store.get_or_create(user_id + "-other")
    await store.append_inbound(other, "not mine", None)
    mine = await store.append_inbound(conv, "mine", None)
    assert [m.id for m in await store.unanswered_user_messages(conv)] == [mine]


async def case_claim_turn_is_exclusive_under_concurrency(
    store: ConversationStore, user_id: str
) -> None:
    conv = await store.get_or_create(user_id)
    now = datetime.now(UTC)
    lease = now + timedelta(seconds=90)
    results = await asyncio.gather(
        store.claim_turn(conv, "owner-a", now, lease),
        store.claim_turn(conv, "owner-b", now, lease),
    )
    assert sorted(results) == [False, True]


async def case_expired_lease_can_be_stolen(store: ConversationStore, user_id: str) -> None:
    conv = await store.get_or_create(user_id)
    now = datetime.now(UTC)
    assert await store.claim_turn(conv, "dead-leader", now, now + timedelta(seconds=90))
    assert not await store.claim_turn(
        conv, "next", now + timedelta(seconds=89), now + timedelta(seconds=179)
    )
    assert await store.claim_turn(
        conv, "next", now + timedelta(seconds=90), now + timedelta(seconds=180)
    )


async def case_release_turn_only_by_owner(store: ConversationStore, user_id: str) -> None:
    conv = await store.get_or_create(user_id)
    now = datetime.now(UTC)
    lease = now + timedelta(seconds=90)
    assert await store.claim_turn(conv, "owner-a", now, lease)
    await store.release_turn(conv, "owner-b")
    assert not await store.claim_turn(conv, "owner-c", now, lease)
    await store.release_turn(conv, "owner-a")
    assert await store.claim_turn(conv, "owner-c", now, lease)


async def case_claim_turn_unknown_conversation_is_false(
    store: ConversationStore, user_id: str
) -> None:
    now = datetime.now(UTC)
    assert not await store.claim_turn(2**62, "owner", now, now + timedelta(seconds=90))


async def case_recent_messages_excludes_ids(store: ConversationStore, user_id: str) -> None:
    conv = await store.get_or_create(user_id)
    await store.append_message(conv, "user", "earlier question")
    await store.append_message(conv, "assistant", "earlier answer")
    batch = await store.append_inbound(conv, "the batch", None)
    excluded = await store.recent_messages(conv, 10, exclude_ids=[batch])
    assert [m.content for m in excluded] == ["earlier question", "earlier answer"]
    everything = await store.recent_messages(conv, 10)
    assert [m.content for m in everything] == ["earlier question", "earlier answer", "the batch"]


async def case_same_second_messages_keep_arrival_order(
    store: ConversationStore, user_id: str
) -> None:
    conv = await store.get_or_create(user_id)
    sent = datetime.now(UTC).replace(microsecond=0) - timedelta(seconds=5)
    one = await store.append_inbound(conv, "customer one", sent)
    two = await store.append_inbound(conv, "customer two", sent)
    await store.mark_answered([one, two])
    await store.append_message(conv, "assistant", "bot reply")
    expected = ["customer one", "customer two", "bot reply"]
    assert [m.content for m in await store.recent_messages(conv, 10)] == expected
    assert [m.content for m in await store.find_messages_by_user_id(user_id, 10)] == expected
    latest = await store.last_messages_by_user_ids([user_id])
    assert latest[user_id].content == "bot reply"


async def case_reads_carry_message_ids(store: ConversationStore, user_id: str) -> None:
    conv = await store.get_or_create(user_id)
    reply = await store.append_message(conv, "assistant", "hello")
    assert [m.id for m in await store.recent_messages(conv, 10)] == [reply]
    assert [m.id for m in await store.find_messages_by_user_id(user_id, 10)] == [reply]
    assert (await store.last_messages_by_user_ids([user_id]))[user_id].id == reply


async def case_mark_answered_unknown_and_repeated_ids_are_harmless(
    store: ConversationStore, user_id: str
) -> None:
    conv = await store.get_or_create(user_id)
    one = await store.append_inbound(conv, "one", None)
    two = await store.append_inbound(conv, "two", None)
    await store.mark_answered([2**62])
    await store.mark_answered([one, one])
    await store.mark_answered([one])
    assert [m.id for m in await store.unanswered_user_messages(conv)] == [two]


async def case_same_owner_reclaim_while_lease_is_live_is_false(
    store: ConversationStore, user_id: str
) -> None:
    conv = await store.get_or_create(user_id)
    now = datetime.now(UTC)
    lease = now + timedelta(seconds=90)
    assert await store.claim_turn(conv, "owner-a", now, lease)
    assert not await store.claim_turn(conv, "owner-a", now, lease)


async def case_unanswered_orders_by_id_not_created_at(
    store: ConversationStore, user_id: str
) -> None:
    conv = await store.get_or_create(user_id)
    first = await store.append_inbound(conv, "first by arrival", T0 + timedelta(minutes=5))
    second = await store.append_inbound(conv, "second by arrival", T0)
    pending = await store.unanswered_user_messages(conv)
    assert [m.id for m in pending] == [first, second]


Case = Callable[[ConversationStore, str], Awaitable[None]]

CASES: list[Case] = [
    case_append_inbound_keeps_arrival_order_and_send_time,
    case_append_inbound_defaults_created_at_to_now,
    case_only_inbound_user_rows_are_unanswered,
    case_mark_answered_by_ids,
    case_unanswered_is_per_conversation,
    case_claim_turn_is_exclusive_under_concurrency,
    case_expired_lease_can_be_stolen,
    case_release_turn_only_by_owner,
    case_claim_turn_unknown_conversation_is_false,
    case_recent_messages_excludes_ids,
    case_same_second_messages_keep_arrival_order,
    case_reads_carry_message_ids,
    case_mark_answered_unknown_and_repeated_ids_are_harmless,
    case_same_owner_reclaim_while_lease_is_live_is_false,
    case_unanswered_orders_by_id_not_created_at,
]
