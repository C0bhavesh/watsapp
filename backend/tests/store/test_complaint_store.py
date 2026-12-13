"""IntakeStore + MediaStore contract: the same scenarios against the in-memory stores and, when
TEST_DATABASE_URL is set (scratch database, never production), the Postgres stores."""

import os
import pathlib
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import pytest

from app.store.base import CaseStore, IntakeStore, MediaStore
from app.store.memory import InMemoryCaseStore, InMemoryIntakeStore, InMemoryMediaStore
from app.store.pg_factory import LazyPool
from app.store.postgres import (
    PostgresCaseStore,
    PostgresConversationStore,
    PostgresIntakeStore,
    PostgresMediaStore,
)

T0 = datetime(2026, 12, 9, 10, 0, tzinfo=UTC)
DSN = os.environ.get("TEST_DATABASE_URL", "")
_SCHEMA = pathlib.Path(__file__).parent.parent.parent / "app" / "store" / "schema.sql"


@dataclass
class Harness:
    intakes: IntakeStore
    media: MediaStore
    cases: CaseStore
    new_conversation: Callable[[str], Awaitable[int]]
    phone: str
    other_phone: str
    is_postgres: bool = False


def _unique_phone() -> str:
    return f"+91{uuid.uuid4().int % 10**10:010d}"


async def _memory_harness() -> AsyncIterator[Harness]:
    cases = InMemoryCaseStore()
    intakes = InMemoryIntakeStore()
    media = InMemoryMediaStore(intakes=intakes, cases=cases)
    by_phone: dict[str, int] = {}

    async def new_conversation(phone: str) -> int:
        by_phone.setdefault(phone, len(by_phone) + 1)
        return by_phone[phone]

    yield Harness(intakes, media, cases, new_conversation, _unique_phone(), _unique_phone())


async def _postgres_harness() -> AsyncIterator[Harness]:
    pool = LazyPool(DSN)
    sql = _SCHEMA.read_text()
    async with pool.acquire() as conn:
        await conn.execute(sql[sql.index("-- Support cases") :])
    conversations = PostgresConversationStore(pool)
    phones: list[str] = []

    async def new_conversation(phone: str) -> int:
        phones.append(phone)
        return await conversations.get_or_create(phone)

    h = Harness(
        PostgresIntakeStore(pool),
        PostgresMediaStore(pool),
        PostgresCaseStore(pool),
        new_conversation,
        _unique_phone(),
        _unique_phone(),
        is_postgres=True,
    )
    try:
        yield h
    finally:
        async with pool.acquire() as conn:
            for phone in [h.phone, h.other_phone, *phones]:
                owned = "(SELECT id FROM conversations WHERE user_id = $1)"
                await conn.execute(
                    f"DELETE FROM complaint_media WHERE conversation_id IN {owned}", phone
                )
                await conn.execute(
                    f"DELETE FROM complaint_intakes WHERE conversation_id IN {owned}", phone
                )
                await conn.execute(
                    f"DELETE FROM support_cases WHERE conversation_id IN {owned}", phone
                )
                await conn.execute(f"DELETE FROM messages WHERE conversation_id IN {owned}", phone)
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


async def _start(h: Harness, conv: int, now: datetime = T0) -> int:
    intake, created = await h.intakes.start(conv, h.phone, "damaged", True, None, None, now)
    assert created is True
    return intake.id


async def test_start_is_idempotent_while_collecting(h: Harness) -> None:
    conv = await h.new_conversation(h.phone)
    first, created1 = await h.intakes.start(conv, h.phone, "damaged", False, "g1", "tavas1001", T0)
    second, created2 = await h.intakes.start(conv, h.phone, "wrong_item", True, None, None, T0)
    assert (created1, created2) == (True, False)
    assert second.id == first.id
    assert first.status == "collecting"
    assert (first.order_gid, first.order_name, first.order_needed) == ("g1", "tavas1001", False)
    assert first.started_at == T0 and first.last_customer_msg_at == T0
    assert (first.photo_count, first.video_asks, first.case_id) == (0, 0, None)


async def test_a_new_intake_can_start_after_hand_over(h: Harness) -> None:
    conv = await h.new_conversation(h.phone)
    first = await _start(h, conv)
    assert await h.intakes.mark_handed_over(first, "complete") is True
    assert await h.intakes.get_collecting(conv) is None
    second, created = await h.intakes.start(conv, h.phone, "damaged", False, None, None, T0)
    assert created is True and second.id != first


async def test_save_progress_only_while_collecting(h: Harness) -> None:
    from dataclasses import replace

    conv = await h.new_conversation(h.phone)
    intake, _ = await h.intakes.start(conv, h.phone, "damaged", True, None, None, T0)
    later = T0 + timedelta(minutes=3)
    progressed = replace(
        intake,
        order_gid="g2",
        order_name="tavas1002",
        product_text="kurta",
        photo_count=1,
        video_count=0,
        order_asks=1,
        product_asks=1,
        photo_asks=0,
        video_asks=0,
        last_customer_msg_at=later,
    )
    assert await h.intakes.save_progress(progressed) is True
    got = await h.intakes.get(intake.id)
    assert got is not None
    assert (got.order_gid, got.product_text, got.photo_count, got.order_asks) == (
        "g2",
        "kurta",
        1,
        1,
    )
    assert got.last_customer_msg_at == later
    await h.intakes.mark_handed_over(intake.id, "complete")
    assert await h.intakes.save_progress(replace(progressed, product_text="saree")) is False
    after = await h.intakes.get(intake.id)
    assert after is not None and after.product_text == "kurta"


async def test_declined_items_round_trip(h: Harness) -> None:
    """Task 4 carry-forward: ``declined`` persists as the ``declined_items`` column and round-trips
    (default empty on start, saved by save_progress while collecting) across both stores."""
    from dataclasses import replace

    conv = await h.new_conversation(h.phone)
    intake, _ = await h.intakes.start(conv, h.phone, "damaged", True, None, None, T0)
    assert intake.declined == ()
    progressed = replace(
        intake, declined=("photo", "video"), last_customer_msg_at=T0 + timedelta(minutes=1)
    )
    assert await h.intakes.save_progress(progressed) is True
    got = await h.intakes.get(intake.id)
    assert got is not None and got.declined == ("photo", "video")
    collecting = await h.intakes.get_collecting(conv)
    assert collecting is not None and collecting.declined == ("photo", "video")


async def test_mark_handed_over_is_single_shot_and_reopen_releases_it(h: Harness) -> None:
    conv = await h.new_conversation(h.phone)
    intake_id = await _start(h, conv)
    assert await h.intakes.mark_handed_over(intake_id, "stalled") is True
    assert await h.intakes.mark_handed_over(intake_id, "stalled") is False
    handed = await h.intakes.get(intake_id)
    assert handed is not None
    assert (handed.status, handed.handed_over_reason) == ("handed_over", "stalled")
    await h.intakes.reopen(intake_id)
    reopened = await h.intakes.get_collecting(conv)
    assert reopened is not None and reopened.id == intake_id
    assert reopened.handed_over_reason is None


async def test_reopen_is_a_noop_once_a_case_is_linked(h: Harness) -> None:
    conv = await h.new_conversation(h.phone)
    intake_id = await _start(h, conv)
    case, _ = await h.cases.open_case(conv, h.phone, "damaged", "normal", T0)
    await h.intakes.mark_handed_over(intake_id, "complete")
    await h.intakes.link_case(intake_id, case.id)
    await h.intakes.reopen(intake_id)
    got = await h.intakes.get(intake_id)
    assert got is not None and got.status == "handed_over" and got.case_id == case.id


async def test_abandon_ends_a_collecting_intake(h: Harness) -> None:
    conv = await h.new_conversation(h.phone)
    intake_id = await _start(h, conv)
    await h.intakes.abandon(intake_id)
    got = await h.intakes.get(intake_id)
    assert got is not None and got.status == "abandoned"
    assert await h.intakes.get_collecting(conv) is None


async def test_list_stalled_returns_only_old_collecting_intakes(h: Harness) -> None:
    conv_a = await h.new_conversation(h.phone)
    conv_b = await h.new_conversation(h.other_phone)
    old = await _start(h, conv_a, T0)
    fresh, _ = await h.intakes.start(
        conv_b, h.other_phone, "damaged", False, None, None, T0 + timedelta(hours=5)
    )
    cutoff = T0 + timedelta(hours=6) - timedelta(hours=6)  # == T0: boundary is inclusive
    stalled_ids = {i.id for i in await h.intakes.list_stalled(cutoff)}
    assert old in stalled_ids and fresh.id not in stalled_ids
    await h.intakes.mark_handed_over(old, "stalled")
    assert old not in {i.id for i in await h.intakes.list_stalled(cutoff)}


async def test_latest_for_conversation_is_the_newest(h: Harness) -> None:
    conv = await h.new_conversation(h.phone)
    first = await _start(h, conv)
    await h.intakes.mark_handed_over(first, "complete")
    second, _ = await h.intakes.start(conv, h.phone, "wrong_item", False, None, None, T0)
    latest = await h.intakes.latest_for_conversation(conv)
    assert latest is not None and latest.id == second.id
    assert await h.intakes.latest_for_conversation(987654321) is None


async def test_media_record_is_idempotent_per_wa_media_id(h: Harness) -> None:
    conv = await h.new_conversation(h.phone)
    intake_id = await _start(h, conv)
    wa_id = f"MEDIA-{uuid.uuid4().hex}"
    media_id = await h.media.record(conv, h.phone, intake_id, "video", wa_id, "video/mp4", T0)
    assert media_id is not None
    assert await h.media.record(conv, h.phone, intake_id, "video", wa_id, "video/mp4", T0) is None
    rows = await h.media.list_for_conversation(conv)
    assert [(m.id, m.kind, m.status, m.intake_id, m.attempts) for m in rows] == [
        (media_id, "video", "pending", intake_id, 0)
    ]
    got = await h.media.get(media_id)
    assert got is not None and got.created_at == T0 and got.storage_path is None


async def test_delete_by_phone_removes_intakes_and_media_of_that_phone_only(h: Harness) -> None:
    conv = await h.new_conversation(h.phone)
    other = await h.new_conversation(h.other_phone)
    await _start(h, conv)
    await h.intakes.start(other, h.other_phone, "damaged", False, None, None, T0)
    await h.media.record(conv, h.phone, None, "video", f"M-{uuid.uuid4().hex}", "video/mp4", T0)
    await h.media.record(
        other, h.other_phone, None, "video", f"M-{uuid.uuid4().hex}", "video/mp4", T0
    )
    assert await h.media.delete_by_phone(h.phone) == 1
    assert await h.intakes.delete_by_phone(h.phone) == 1
    assert await h.media.list_for_conversation(conv) == []
    assert await h.intakes.latest_for_conversation(conv) is None
    assert len(await h.media.list_for_conversation(other)) == 1
    assert await h.intakes.latest_for_conversation(other) is not None


def test_schema_indexes_complaint_intakes_by_conversation() -> None:
    """Task 7 carry-forward: latest_for_conversation (WHERE conversation_id ORDER BY id DESC) and
    the conversations ON DELETE CASCADE must not sequentially scan complaint_intakes. The index is
    additive and idempotent (IF NOT EXISTS), like every other statement in schema.sql."""
    sql = _SCHEMA.read_text()
    stmt = (
        "CREATE INDEX IF NOT EXISTS idx_complaint_intakes_conversation "
        "ON complaint_intakes (conversation_id, id);"
    )
    assert stmt in sql


async def test_delete_by_phone_also_covers_rows_whose_own_phone_differs(h: Harness) -> None:
    if not h.is_postgres:
        pytest.skip("in-memory stores have no conversation->phone link")
    conv = await h.new_conversation(h.phone)
    await h.intakes.start(conv, h.other_phone, "damaged", False, None, None, T0)
    await h.media.record(
        conv, h.other_phone, None, "video", f"M-{uuid.uuid4().hex}", "video/mp4", T0
    )
    assert await h.media.delete_by_phone(h.phone) == 1
    assert await h.intakes.delete_by_phone(h.phone) == 1
