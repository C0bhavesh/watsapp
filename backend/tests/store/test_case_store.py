"""CaseStore contract: the same scenarios run against the in-memory store and, when
TEST_DATABASE_URL is set (a scratch database, never production), the Postgres store."""

import os
import pathlib
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import pytest

from app.core.case_models import SupportCase
from app.store.base import CaseStore
from app.store.memory import InMemoryCaseStore
from app.store.pg_factory import LazyPool
from app.store.postgres import PostgresCaseStore, PostgresConversationStore

T0 = datetime(2026, 12, 8, 10, 0, tzinfo=UTC)
DSN = os.environ.get("TEST_DATABASE_URL", "")
_SCHEMA = pathlib.Path(__file__).parent.parent.parent / "app" / "store" / "schema.sql"


@dataclass
class Harness:
    store: CaseStore
    new_conversation: Callable[[str], Awaitable[int]]
    fetch: Callable[[int], Awaitable[SupportCase]]
    phone: str
    other_phone: str


def _unique_phone() -> str:
    return f"+91{uuid.uuid4().int % 10**10:010d}"


async def _memory_harness() -> AsyncIterator[Harness]:
    store = InMemoryCaseStore()
    counter = {"n": 0}
    by_phone: dict[str, int] = {}

    async def new_conversation(phone: str) -> int:
        if phone not in by_phone:
            counter["n"] += 1
            by_phone[phone] = counter["n"]
        return by_phone[phone]

    async def fetch(case_id: int) -> SupportCase:
        return store._cases[case_id]

    yield Harness(store, new_conversation, fetch, _unique_phone(), _unique_phone())


async def _postgres_harness() -> AsyncIterator[Harness]:
    pool = LazyPool(DSN)
    # Only the support_cases block of schema.sql: its siblings already exist in the scratch DB.
    sql = _SCHEMA.read_text()
    async with pool.acquire() as conn:
        await conn.execute(sql[sql.index("-- Support cases"):])
    conversations = PostgresConversationStore(pool)
    phones: list[str] = []

    async def new_conversation(phone: str) -> int:
        phones.append(phone)
        return await conversations.get_or_create(phone)

    async def fetch(case_id: int) -> SupportCase:
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT * FROM support_cases WHERE id = $1", case_id
            )
        assert row is not None
        return SupportCase(**{key: row[key] for key in row.keys()})

    h = Harness(PostgresCaseStore(pool), new_conversation, fetch, _unique_phone(),
                _unique_phone())
    try:
        yield h
    finally:
        async with pool.acquire() as conn:
            for phone in [h.phone, h.other_phone, *phones]:
                await conn.execute("DELETE FROM support_cases WHERE phone_e164 = $1", phone)
                await conn.execute(
                    "DELETE FROM messages WHERE conversation_id IN "
                    "(SELECT id FROM conversations WHERE user_id = $1)", phone,
                )
                await conn.execute("DELETE FROM conversations WHERE user_id = $1", phone)
        await pool.close()


@pytest.fixture(params=["memory", "postgres"])
async def h(request: pytest.FixtureRequest) -> AsyncIterator[Harness]:
    if request.param == "postgres":
        if not DSN:
            pytest.skip("TEST_DATABASE_URL not set")
        gen = _postgres_harness()
    else:
        gen = _memory_harness()
    async for harness in gen:
        yield harness


async def test_open_case_is_idempotent_per_conversation(h: Harness) -> None:
    conv = await h.new_conversation(h.phone)
    first, created1 = await h.store.open_case(conv, h.phone, "courier", "normal", T0)
    second, created2 = await h.store.open_case(
        conv, h.phone, "angry", "urgent", T0 + timedelta(hours=1)
    )
    assert created1 is True and created2 is False
    assert second.id == first.id
    assert second.category == "courier"


async def test_new_case_awaits_a_human_from_the_moment_it_opens(h: Harness) -> None:
    conv = await h.new_conversation(h.phone)
    case, _ = await h.store.open_case(conv, h.phone, "damaged", "normal", T0)
    assert case.awaiting_human_since == T0
    assert case.last_ack_at is None and case.alert_sent_at is None


async def test_human_reply_stops_awaiting_and_follow_up_complaint_restarts_it(
    h: Harness,
) -> None:
    conv = await h.new_conversation(h.phone)
    case, _ = await h.store.open_case(conv, h.phone, "courier", "normal", T0)
    await h.store.claim_notification(case.id, "4h", T0 + timedelta(hours=4))
    await h.store.record_human_reply(conv, h.phone, T0 + timedelta(hours=5))
    replied = await h.store.get_open(conv)
    assert replied is not None
    assert replied.awaiting_human_since is None
    assert replied.last_human_reply_at == T0 + timedelta(hours=5)
    await h.store.touch_customer(case.id, T0 + timedelta(hours=20), complaint=True)
    again = await h.store.get_open(conv)
    assert again is not None
    assert again.awaiting_human_since == T0 + timedelta(hours=20)
    assert again.reminder_4h_at is None  # flags reset for the new wait


async def test_non_complaint_touch_only_moves_last_customer_msg(h: Harness) -> None:
    conv = await h.new_conversation(h.phone)
    case, _ = await h.store.open_case(conv, h.phone, "courier", "normal", T0)
    await h.store.record_human_reply(conv, h.phone, T0 + timedelta(hours=1))
    await h.store.touch_customer(case.id, T0 + timedelta(hours=2), complaint=False)
    got = await h.store.get_open(conv)
    assert got is not None
    assert got.awaiting_human_since is None
    assert got.last_customer_msg_at == T0 + timedelta(hours=2)


async def test_complaint_touch_while_already_awaiting_keeps_the_wait_and_flags(
    h: Harness,
) -> None:
    conv = await h.new_conversation(h.phone)
    case, _ = await h.store.open_case(conv, h.phone, "courier", "normal", T0)
    await h.store.claim_notification(case.id, "1h", T0 + timedelta(hours=1))
    await h.store.touch_customer(case.id, T0 + timedelta(hours=2), complaint=True)
    got = await h.store.get_open(conv)
    assert got is not None
    assert got.awaiting_human_since == T0
    assert got.reminder_1h_at == T0 + timedelta(hours=1)
    assert got.last_customer_msg_at == T0 + timedelta(hours=2)


async def test_touch_customer_is_a_noop_on_resolved_or_missing_case(h: Harness) -> None:
    conv = await h.new_conversation(h.phone)
    case, _ = await h.store.open_case(conv, h.phone, "courier", "normal", T0)
    await h.store.resolve(case.id, T0 + timedelta(hours=1), "admin")
    before = await h.fetch(case.id)
    await h.store.touch_customer(case.id, T0 + timedelta(hours=9), complaint=True)
    assert await h.fetch(case.id) == before
    await h.store.touch_customer(987654321, T0, complaint=True)  # missing: no error


async def test_human_reply_without_a_case_opens_a_manual_case(h: Harness) -> None:
    conv = await h.new_conversation(h.phone)
    await h.store.record_human_reply(conv, h.phone, T0)
    case = await h.store.get_open(conv)
    assert case is not None
    assert case.category == "manual"
    assert case.urgency == "normal"
    assert case.awaiting_human_since is None
    assert case.alert_sent_at == T0
    assert case.last_human_reply_at == T0
    assert case.last_customer_msg_at == T0


async def test_human_reply_after_resolution_opens_a_new_manual_case(h: Harness) -> None:
    conv = await h.new_conversation(h.phone)
    old, _ = await h.store.open_case(conv, h.phone, "courier", "normal", T0)
    await h.store.resolve(old.id, T0 + timedelta(hours=1), "admin")
    await h.store.record_human_reply(conv, h.phone, T0 + timedelta(hours=2))
    fresh = await h.store.get_open(conv)
    assert fresh is not None
    assert fresh.id != old.id
    assert fresh.category == "manual"


async def test_claim_notification_is_single_shot_and_releasable(h: Harness) -> None:
    conv = await h.new_conversation(h.phone)
    case, _ = await h.store.open_case(conv, h.phone, "courier", "normal", T0)
    assert await h.store.claim_notification(case.id, "alert", T0) is True
    assert await h.store.claim_notification(case.id, "alert", T0) is False
    await h.store.release_notification(case.id, "alert")
    assert await h.store.claim_notification(case.id, "alert", T0) is True


async def test_claim_notification_kinds_map_to_their_own_columns(h: Harness) -> None:
    conv = await h.new_conversation(h.phone)
    case, _ = await h.store.open_case(conv, h.phone, "courier", "normal", T0)
    assert await h.store.claim_notification(case.id, "1h", T0 + timedelta(hours=1)) is True
    assert await h.store.claim_notification(case.id, "36h", T0 + timedelta(hours=36)) is True
    got = await h.store.get_open(conv)
    assert got is not None
    assert got.reminder_1h_at == T0 + timedelta(hours=1)
    assert got.reminder_36h_at == T0 + timedelta(hours=36)
    assert got.reminder_4h_at is None and got.alert_sent_at is None


async def test_claim_notification_on_a_missing_case_returns_false(h: Harness) -> None:
    assert await h.store.claim_notification(987654321, "alert", T0) is False


async def test_resolve_closes_the_case_and_allows_a_new_one(h: Harness) -> None:
    conv = await h.new_conversation(h.phone)
    other = await h.new_conversation(h.other_phone)
    case, _ = await h.store.open_case(conv, h.phone, "courier", "normal", T0)
    assert await h.store.resolve_open_for_conversation(
        conv, T0 + timedelta(hours=2), "admin"
    ) is True
    assert await h.store.get_open(conv) is None
    assert await h.store.claim_notification(case.id, "4h", T0) is False  # resolved: no claims
    _, created = await h.store.open_case(conv, h.phone, "refund", "normal", T0 + timedelta(days=1))
    assert created is True
    assert await h.store.resolve_open_for_conversation(other, T0, "admin") is False


async def test_resolve_stamps_resolved_at_and_resolved_by(h: Harness) -> None:
    conv = await h.new_conversation(h.phone)
    case, _ = await h.store.open_case(conv, h.phone, "courier", "normal", T0)
    await h.store.resolve(case.id, T0 + timedelta(hours=3), "admin")
    got = await h.fetch(case.id)
    assert got.status == "resolved"
    assert got.resolved_at == T0 + timedelta(hours=3)
    assert got.resolved_by == "admin"


async def test_resolve_is_a_noop_on_an_already_resolved_case(h: Harness) -> None:
    conv = await h.new_conversation(h.phone)
    case, _ = await h.store.open_case(conv, h.phone, "courier", "normal", T0)
    await h.store.resolve(case.id, T0 + timedelta(hours=1), "admin")
    await h.store.resolve(case.id, T0 + timedelta(hours=9), "auto")
    got = await h.fetch(case.id)
    assert got.resolved_at == T0 + timedelta(hours=1)
    assert got.resolved_by == "admin"


async def test_mark_acked_stamps_open_cases_and_skips_resolved_ones(h: Harness) -> None:
    conv = await h.new_conversation(h.phone)
    case, _ = await h.store.open_case(conv, h.phone, "courier", "normal", T0)
    await h.store.mark_acked(case.id, T0 + timedelta(minutes=1))
    assert (await h.fetch(case.id)).last_ack_at == T0 + timedelta(minutes=1)
    await h.store.resolve(case.id, T0 + timedelta(hours=1), "admin")
    await h.store.mark_acked(case.id, T0 + timedelta(hours=2))
    assert (await h.fetch(case.id)).last_ack_at == T0 + timedelta(minutes=1)


async def test_list_open_excludes_resolved_and_delete_by_phone_removes_all(h: Harness) -> None:
    conv_a = await h.new_conversation(h.phone)
    conv_b = await h.new_conversation(h.other_phone)
    a, _ = await h.store.open_case(conv_a, h.phone, "courier", "normal", T0)
    await h.store.open_case(conv_b, h.other_phone, "refund", "normal", T0)
    await h.store.resolve(a.id, T0, "auto")
    open_for_pair = [
        c.conversation_id for c in await h.store.list_open()
        if c.conversation_id in (conv_a, conv_b)
    ]
    assert open_for_pair == [conv_b]
    assert await h.store.delete_by_phone(h.phone) == 1
    assert await h.store.delete_by_phone(h.phone) == 0


async def test_unknown_notification_kind_is_rejected(h: Harness) -> None:
    conv = await h.new_conversation(h.phone)
    case, _ = await h.store.open_case(conv, h.phone, "courier", "normal", T0)
    with pytest.raises(KeyError):
        await h.store.claim_notification(case.id, "1h; DROP TABLE x", T0)  # type: ignore[arg-type]
