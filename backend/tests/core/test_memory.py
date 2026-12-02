from datetime import UTC, datetime, timedelta

from app.core.memory import (
    history_for,
    inbound_created_at,
    open_conversation,
    persist_turn,
)
from app.store.memory import InMemoryConversationStore

RECEIVED = datetime(2026, 12, 2, 10, 0, 5, tzinfo=UTC)


async def test_first_load_creates_conversation_with_empty_history() -> None:
    store = InMemoryConversationStore()
    conversation_id = await open_conversation(store, "919999999999")
    assert conversation_id is not None
    assert await history_for(store, conversation_id) == []


async def test_persist_turn_stores_only_the_assistant_reply() -> None:
    store = InMemoryConversationStore()
    conversation_id = await open_conversation(store, "919999999999")
    inbound = await store.append_inbound(conversation_id, "where is my order", None)
    await store.mark_answered([inbound])
    await persist_turn(store, conversation_id, "let me check")
    history = await history_for(store, conversation_id)
    assert [m.content for m in history] == ["where is my order", "let me check"]
    assert [m.role for m in history] == ["user", "assistant"]


async def test_persist_turn_returns_the_assistant_message_id() -> None:
    store = InMemoryConversationStore()
    conversation_id = await open_conversation(store, "919876500060")
    msg_id = await persist_turn(store, conversation_id, "hello there")
    (stored,) = await store.recent_messages(conversation_id, 10)
    assert stored.id == msg_id and stored.role == "assistant"


async def test_same_wa_id_reuses_conversation() -> None:
    store = InMemoryConversationStore()
    id1 = await open_conversation(store, "919999999999")
    id2 = await open_conversation(store, "919999999999")
    assert id1 == id2


async def test_window_limits_history_length() -> None:
    store = InMemoryConversationStore()
    conversation_id = await open_conversation(store, "919999999999")
    for i in range(10):
        await store.append_message(conversation_id, "user", f"msg{i}")
        await persist_turn(store, conversation_id, f"reply{i}")
    assert len(await history_for(store, conversation_id, window=4)) == 4


async def test_history_for_excludes_the_batch_being_answered() -> None:
    store = InMemoryConversationStore()
    conversation_id = await open_conversation(store, "919999999999")
    await store.append_message(conversation_id, "user", "earlier")
    batch = await store.append_inbound(conversation_id, "now", None)
    history = await history_for(store, conversation_id, exclude_ids=[batch])
    assert [m.content for m in history] == ["earlier"]


def test_inbound_created_at_uses_the_meta_send_time() -> None:
    sent = RECEIVED - timedelta(seconds=4)
    assert inbound_created_at(str(int(sent.timestamp())), RECEIVED) == sent


def test_inbound_created_at_falls_back_to_receipt_time_when_unparseable() -> None:
    assert inbound_created_at("", RECEIVED) == RECEIVED
    assert inbound_created_at("not-a-number", RECEIVED) == RECEIVED
    assert inbound_created_at("9" * 30, RECEIVED) == RECEIVED


def test_inbound_created_at_clamps_a_future_stamp_to_receipt_time() -> None:
    future = RECEIVED + timedelta(minutes=5)
    assert inbound_created_at(str(int(future.timestamp())), RECEIVED) == RECEIVED


def test_inbound_created_at_never_raises_on_none_negative_or_huge_input() -> None:
    assert inbound_created_at(None, RECEIVED) == RECEIVED  # type: ignore[arg-type]
    assert inbound_created_at("-5", RECEIVED) == RECEIVED
    assert inbound_created_at("-99999999999999999999", RECEIVED) == RECEIVED
    assert inbound_created_at("99999999999999999", RECEIVED) == RECEIVED
    assert inbound_created_at("1.5e9", RECEIVED) == RECEIVED
    assert inbound_created_at("[]", RECEIVED) == RECEIVED


def test_inbound_created_at_floors_a_huge_but_valid_past_stamp() -> None:
    assert inbound_created_at("0", RECEIVED) == RECEIVED - timedelta(seconds=60)
    assert inbound_created_at("1", RECEIVED) == RECEIVED - timedelta(seconds=60)


def test_inbound_created_at_backdates_at_most_sixty_seconds() -> None:
    floor = RECEIVED - timedelta(seconds=60)
    early = RECEIVED - timedelta(seconds=2)
    assert inbound_created_at(str(int(early.timestamp())), RECEIVED) == early
    ten_min = RECEIVED - timedelta(minutes=10)
    assert inbound_created_at(str(int(ten_min.timestamp())), RECEIVED) == floor
    hours = RECEIVED - timedelta(hours=7)
    assert inbound_created_at(str(int(hours.timestamp())), RECEIVED) == floor
    assert inbound_created_at("0", RECEIVED) == floor


def test_inbound_created_at_keeps_the_order_of_a_short_burst() -> None:
    stamps = [RECEIVED - timedelta(seconds=n) for n in (3, 2, 1)]
    out = [inbound_created_at(str(int(t.timestamp())), RECEIVED) for t in stamps]
    assert out == sorted(out) == stamps
