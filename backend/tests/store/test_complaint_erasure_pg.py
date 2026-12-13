"""DPDP: the existing IngestStore erasure and retention purge remove complaint rows via the
conversations FK cascade (no new SQL in those paths). Postgres only."""

import os
import pathlib
import uuid
from datetime import UTC, datetime, timedelta

import pytest

from app.store.pg_factory import LazyPool
from app.store.postgres import (
    PostgresCaseStore,
    PostgresConversationStore,
    PostgresIngestStore,
    PostgresIntakeStore,
    PostgresMediaStore,
)

DSN = os.environ.get("TEST_DATABASE_URL", "")
_SCHEMA = pathlib.Path(__file__).parent.parent.parent / "app" / "store" / "schema.sql"
pytestmark = pytest.mark.skipif(not DSN, reason="TEST_DATABASE_URL not set")


async def _seed(pool: LazyPool, phone: str) -> int:
    sql = _SCHEMA.read_text()
    async with pool.acquire() as conn:
        await conn.execute(sql[sql.index("-- Support cases") :])
    now = datetime.now(UTC)
    conv = await PostgresConversationStore(pool).get_or_create(phone)
    case, _ = await PostgresCaseStore(pool).open_case(conv, phone, "damaged", "normal", now)
    intakes = PostgresIntakeStore(pool)
    intake, _ = await intakes.start(conv, phone, "damaged", False, None, None, now)
    await intakes.mark_handed_over(intake.id, "complete")
    await intakes.link_case(intake.id, case.id)
    await PostgresMediaStore(pool).record(
        conv, phone, intake.id, "video", f"M-{uuid.uuid4().hex}", "video/mp4", now
    )
    return conv


async def _count(pool: LazyPool, conv: int) -> tuple[int, int]:
    async with pool.acquire() as conn:
        intakes = await conn.fetchval(
            "SELECT count(*) FROM complaint_intakes WHERE conversation_id = $1", conv
        )
        media = await conn.fetchval(
            "SELECT count(*) FROM complaint_media WHERE conversation_id = $1", conv
        )
    return int(intakes), int(media)


async def test_ingest_delete_by_phone_cascades_to_complaint_rows() -> None:
    pool = LazyPool(DSN)
    phone = f"+91{uuid.uuid4().int % 10**10:010d}"
    try:
        conv = await _seed(pool, phone)
        assert await _count(pool, conv) == (1, 1)
        await PostgresIngestStore(pool).delete_by_phone(phone)
        assert await _count(pool, conv) == (0, 0)
    finally:
        await pool.close()


async def test_retention_purge_cascades_to_complaint_rows_of_inactive_conversations() -> None:
    pool = LazyPool(DSN)
    phone = f"+91{uuid.uuid4().int % 10**10:010d}"
    try:
        conv = await _seed(pool, phone)
        old = datetime.now(UTC) - timedelta(days=400)
        async with pool.acquire() as conn:
            await conn.execute(
                "UPDATE conversations SET last_active_at = $2 WHERE id = $1", conv, old
            )
        await PostgresIngestStore(pool).purge_older_than(datetime.now(UTC) - timedelta(days=365))
        assert await _count(pool, conv) == (0, 0)
    finally:
        async with pool.acquire() as conn:
            await conn.execute("DELETE FROM conversations WHERE user_id = $1", phone)
        await pool.close()
