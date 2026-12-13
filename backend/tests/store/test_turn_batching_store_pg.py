"""Gated real-Postgres run of the message-batching parity scenarios (see batching_cases.py).
Skips cleanly without TEST_DATABASE_URL (never point it at production). The fixture applies the
same idempotent DDL as schema.sql to the scratch database."""

import os
import uuid
from collections.abc import AsyncIterator

import pytest

from app.store.pg_factory import LazyPool
from app.store.postgres import PostgresConversationStore
from tests.pg_cleanup import cleanup_pg
from tests.store.batching_cases import CASES, Case

DSN = os.environ.get("TEST_DATABASE_URL", "")
pytestmark = pytest.mark.skipif(not DSN, reason="TEST_DATABASE_URL not set")

_DDL = """
ALTER TABLE messages ADD COLUMN IF NOT EXISTS answered boolean NOT NULL DEFAULT true;
CREATE INDEX IF NOT EXISTS idx_messages_unanswered ON messages (conversation_id)
    WHERE role = 'user' AND NOT answered;
ALTER TABLE conversations ADD COLUMN IF NOT EXISTS turn_owner text;
ALTER TABLE conversations ADD COLUMN IF NOT EXISTS turn_lease_until timestamptz;
"""


@pytest.fixture
async def pool() -> AsyncIterator[LazyPool]:
    p = LazyPool(DSN)
    async with p.acquire() as conn:
        await conn.execute(_DDL)
    yield p
    await p.close()


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.__name__)
async def test_parity_postgres(pool: LazyPool, case: Case) -> None:
    user_id = f"test-batching-{uuid.uuid4().hex}"
    try:
        await case(PostgresConversationStore(pool), user_id)
    finally:
        # case_unanswered_is_per_conversation also opens `user_id + "-other"`; deleting a user_id
        # that a given case never created is a harmless no-op.
        await cleanup_pg(pool, user_ids=[user_id, f"{user_id}-other"])
