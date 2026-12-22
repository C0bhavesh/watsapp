"""Gated real-Postgres proof of the pincode directory/alias store. Skips cleanly without
TEST_DATABASE_URL. Needs the add_pincode_verification migration (schema.sql) applied. The directory
test TEMPORARILY REPLACES THE WHOLE pincode_directory table and restores a snapshot of it in a
`finally`; it must only ever target a disposable test database, never production."""

import os
import uuid
from collections.abc import AsyncIterator

import pytest

from app.core.pincode_check import PincodeRow
from app.store.pg_factory import LazyPool
from app.store.postgres import PostgresIngestStore

DSN = os.environ.get("TEST_DATABASE_URL", "")
pytestmark = pytest.mark.skipif(not DSN, reason="TEST_DATABASE_URL not set")


@pytest.fixture
async def pool() -> AsyncIterator[LazyPool]:
    p = LazyPool(DSN)
    yield p
    await p.close()


@pytest.fixture
async def key(pool: LazyPool) -> AsyncIterator[str]:
    k = f"t{uuid.uuid4().hex[:10]}"
    try:
        yield k
    finally:
        async with pool.acquire() as conn:
            await conn.execute("DELETE FROM pincode_aliases WHERE key = $1", k)


def _row(pincode: str, office: str = "Adajan") -> PincodeRow:
    return PincodeRow(pincode, office, "Surat", "GJ", "Gujarat")


async def test_replace_directory_counts_filters_and_replaces(pool: LazyPool) -> None:
    store = PostgresIngestStore(pool)
    async with pool.acquire() as conn:
        snap = await conn.fetch(
            "SELECT pincode, office_name, district, state_code, state_name FROM pincode_directory"
        )
    snapshot = [
        PincodeRow(r["pincode"], r["office_name"], r["district"], r["state_code"], r["state_name"])
        for r in snap
    ]
    try:
        assert await store.replace_pincode_directory([_row("395007"), _row("395007", "Pal")]) == 2
        assert {r.office_name for r in await store.pincode_rows("395007")} == {"Adajan", "Pal"}
        assert await store.pincode_rows("999999") == []
        assert await store.replace_pincode_directory([_row("395009", "Vesu")]) == 1
        assert await store.pincode_rows("395007") == []
        assert len(await store.pincode_rows("395009")) == 1
        assert await store.pincode_directory_loaded() is True
        await store.replace_pincode_directory(
            [
                _row("395007"),
                _row("395009", "Vesu"),
                PincodeRow("395999", "Odd", "Elsewhere", "MH", "Maharashtra"),
            ]
        )
        assert await store.pincode_prefix_state_codes("395") == frozenset({"GJ", "MH"})
        assert await store.pincode_prefix_state_codes("600") == frozenset()
        for bad in ("", "39", "3950", "39%", "3_5", "३९५"):
            assert await store.pincode_prefix_state_codes(bad) == frozenset()
        await store.replace_pincode_directory([])
        assert await store.pincode_directory_loaded() is False
    finally:
        await store.replace_pincode_directory(snapshot)


async def test_alias_idempotent_scoped_and_deletable(pool: LazyPool, key: str) -> None:
    store = PostgresIngestStore(pool)
    await store.add_pincode_alias("pincode", key, "Sunrise")
    await store.add_pincode_alias("pincode", key, "Sunrise")
    await store.add_pincode_alias("district", key + "d", "Suryapur")
    await store.add_pincode_alias("pincode", key + "x", "Other")
    try:
        mine = [a for a in await store.list_pincode_aliases(limit=100000) if a.key.startswith(key)]
        assert len(mine) == 3
        names = await store.pincode_alias_names(key, [key + "d"])
        assert sorted(names) == ["Sunrise", "Suryapur"]
        ids = [a.id for a in mine]
        assert await store.delete_pincode_alias(ids[0]) is True
        assert await store.delete_pincode_alias(ids[0]) is False
    finally:
        async with pool.acquire() as conn:
            await conn.execute("DELETE FROM pincode_aliases WHERE key LIKE $1", key + "%")
