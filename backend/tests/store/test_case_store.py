from datetime import UTC, datetime, timedelta

import pytest

from app.store.memory import InMemoryCaseStore

T0 = datetime(2026, 12, 8, 10, 0, tzinfo=UTC)
PHONE = "+919821078882"


@pytest.fixture
def store() -> InMemoryCaseStore:
    return InMemoryCaseStore()


async def test_open_case_is_idempotent_per_conversation(store: InMemoryCaseStore) -> None:
    first, created1 = await store.open_case(7, PHONE, "courier", "normal", T0)
    second, created2 = await store.open_case(7, PHONE, "angry", "urgent", T0 + timedelta(hours=1))
    assert created1 is True and created2 is False
    assert second.id == first.id
    assert second.category == "courier"


async def test_new_case_awaits_a_human_from_the_moment_it_opens(store: InMemoryCaseStore) -> None:
    case, _ = await store.open_case(7, PHONE, "damaged", "normal", T0)
    assert case.awaiting_human_since == T0
    assert case.last_ack_at is None and case.alert_sent_at is None


async def test_human_reply_stops_awaiting_and_follow_up_complaint_restarts_it(
    store: InMemoryCaseStore,
) -> None:
    case, _ = await store.open_case(7, PHONE, "courier", "normal", T0)
    await store.claim_notification(case.id, "4h", T0 + timedelta(hours=4))
    await store.record_human_reply(7, PHONE, T0 + timedelta(hours=5))
    replied = await store.get_open(7)
    assert replied is not None
    assert replied.awaiting_human_since is None
    assert replied.last_human_reply_at == T0 + timedelta(hours=5)
    await store.touch_customer(case.id, T0 + timedelta(hours=20), complaint=True)
    again = await store.get_open(7)
    assert again is not None
    assert again.awaiting_human_since == T0 + timedelta(hours=20)
    assert again.reminder_4h_at is None  # flags reset for the new wait


async def test_non_complaint_touch_only_moves_last_customer_msg(store: InMemoryCaseStore) -> None:
    case, _ = await store.open_case(7, PHONE, "courier", "normal", T0)
    await store.record_human_reply(7, PHONE, T0 + timedelta(hours=1))
    await store.touch_customer(case.id, T0 + timedelta(hours=2), complaint=False)
    got = await store.get_open(7)
    assert got is not None
    assert got.awaiting_human_since is None
    assert got.last_customer_msg_at == T0 + timedelta(hours=2)


async def test_human_reply_without_a_case_opens_a_manual_case(store: InMemoryCaseStore) -> None:
    await store.record_human_reply(9, PHONE, T0)
    case = await store.get_open(9)
    assert case is not None
    assert case.category == "manual"
    assert case.awaiting_human_since is None
    assert case.alert_sent_at == T0


async def test_claim_notification_is_single_shot_and_releasable(store: InMemoryCaseStore) -> None:
    case, _ = await store.open_case(7, PHONE, "courier", "normal", T0)
    assert await store.claim_notification(case.id, "alert", T0) is True
    assert await store.claim_notification(case.id, "alert", T0) is False
    await store.release_notification(case.id, "alert")
    assert await store.claim_notification(case.id, "alert", T0) is True


async def test_resolve_closes_the_case_and_allows_a_new_one(store: InMemoryCaseStore) -> None:
    case, _ = await store.open_case(7, PHONE, "courier", "normal", T0)
    assert await store.resolve_open_for_conversation(7, T0 + timedelta(hours=2), "admin") is True
    assert await store.get_open(7) is None
    assert await store.claim_notification(case.id, "4h", T0) is False  # resolved: no claims
    _, created = await store.open_case(7, PHONE, "refund", "normal", T0 + timedelta(days=1))
    assert created is True
    assert await store.resolve_open_for_conversation(8, T0, "admin") is False


async def test_list_open_excludes_resolved_and_delete_by_phone_removes_all(
    store: InMemoryCaseStore,
) -> None:
    a, _ = await store.open_case(1, PHONE, "courier", "normal", T0)
    await store.open_case(2, "+910000000000", "refund", "normal", T0)
    await store.resolve(a.id, T0, "auto")
    assert [c.conversation_id for c in await store.list_open()] == [2]
    assert await store.delete_by_phone(PHONE) == 1
    assert await store.delete_by_phone(PHONE) == 0
