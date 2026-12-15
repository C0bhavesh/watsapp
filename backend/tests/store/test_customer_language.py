import json
import pathlib
from datetime import UTC, datetime, timedelta

import pytest

from app.store.base import V2_RESEND_LOOKBACK_DAYS, OutboundDraft
from app.store.memory import InMemoryIngestStore
from app.store.postgres import PostgresIngestStore

PHONE = "+919800000001"


@pytest.mark.asyncio
async def test_language_defaults_to_none_then_upserts() -> None:
    store = InMemoryIngestStore()
    assert await store.get_customer_language(PHONE) is None
    await store.set_customer_language(PHONE, "hi")
    assert await store.get_customer_language(PHONE) == "hi"
    await store.set_customer_language(PHONE, "en")
    assert await store.get_customer_language(PHONE) == "en"


@pytest.mark.asyncio
async def test_set_language_rejects_unknown() -> None:
    with pytest.raises(ValueError):
        await InMemoryIngestStore().set_customer_language(PHONE, "gu")


@pytest.mark.asyncio
async def test_find_last_v2_outbound_picks_newest_sent_v2() -> None:
    store = InMemoryIngestStore()
    for key, template in (
        ("order_created:gid://shopify/Order/1", "v2_cod"),
        ("fulfillment_shipped:gid://shopify/Fulfillment/2", "v2_dispatched"),
        ("fulfillment_delivered:gid://shopify/Fulfillment/3", "order_delivered"),  # v1: ignored
    ):
        row_id = await store.enqueue_outbound(
            OutboundDraft(
                dedupe_key=key,
                kind=key.split(":", 1)[0],
                phone_e164=PHONE,
                payload_json=json.dumps({"template": template, "language": "en"}),
            )
        )
        assert row_id is not None
        await store.mark_outbound_sent(row_id, f"wamid.{row_id}")
    last = await store.find_last_v2_outbound(PHONE)
    assert last is not None
    assert json.loads(last.payload_json)["template"] == "v2_dispatched"
    assert await store.find_last_v2_outbound("+910000000000") is None


@pytest.mark.asyncio
async def test_find_last_v2_outbound_ignores_unsent_rows() -> None:
    store = InMemoryIngestStore()
    await store.enqueue_outbound(
        OutboundDraft(
            dedupe_key="order_created:gid://shopify/Order/9",
            kind="order_created",
            phone_e164=PHONE,
            payload_json=json.dumps({"template": "v2_cod"}),
        )
    )
    assert await store.find_last_v2_outbound(PHONE) is None


_SCHEMA = pathlib.Path(__file__).parent.parent.parent / "app" / "store" / "schema.sql"


def test_customer_language_table_has_row_level_security() -> None:
    sql = _SCHEMA.read_text(encoding="utf-8")
    table_at = sql.index("CREATE TABLE IF NOT EXISTS customer_language")
    assert "ALTER TABLE customer_language ENABLE ROW LEVEL SECURITY;" in sql[table_at:]


async def _sent_v2(store: InMemoryIngestStore, key: str) -> None:
    row_id = await store.enqueue_outbound(
        OutboundDraft(
            dedupe_key=key,
            kind=key.split(":", 1)[0],
            phone_e164=PHONE,
            payload_json=json.dumps({"template": "v2_cod", "language": "en"}),
        )
    )
    assert row_id is not None
    await store.mark_outbound_sent(row_id, f"wamid.{row_id}")


@pytest.mark.asyncio
async def test_find_last_v2_outbound_ignores_rows_older_than_the_lookback() -> None:
    store = InMemoryIngestStore()
    key = "order_created:gid://shopify/Order/1"
    await _sent_v2(store, key)
    store._outbound_meta[key].created_at = datetime.now(UTC) - timedelta(days=8)

    assert await store.find_last_v2_outbound(PHONE) is None


@pytest.mark.asyncio
async def test_find_last_v2_outbound_keeps_a_six_day_old_row() -> None:
    store = InMemoryIngestStore()
    key = "order_created:gid://shopify/Order/1"
    await _sent_v2(store, key)
    store._outbound_meta[key].created_at = datetime.now(UTC) - timedelta(days=6)

    assert await store.find_last_v2_outbound(PHONE) is not None


class _RecordingConn:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[object, ...]]] = []

    async def fetchrow(self, sql: str, *args: object) -> None:
        self.calls.append((" ".join(sql.split()), args))
        return None


class _Acquire:
    def __init__(self, conn: _RecordingConn) -> None:
        self._conn = conn

    async def __aenter__(self) -> _RecordingConn:
        return self._conn

    async def __aexit__(self, *_: object) -> bool:
        return False


class _Pool:
    def __init__(self, conn: _RecordingConn) -> None:
        self._conn = conn

    def acquire(self) -> _Acquire:
        return _Acquire(self._conn)


@pytest.mark.asyncio
async def test_pg_find_last_v2_outbound_bounds_created_at_by_the_lookback() -> None:
    conn = _RecordingConn()
    store = PostgresIngestStore(_Pool(conn))  # type: ignore[arg-type]

    before = datetime.now(UTC)
    assert await store.find_last_v2_outbound(PHONE) is None

    (sql, args) = conn.calls[0]
    assert "AND created_at >= $2" in sql
    assert args[0] == PHONE
    cutoff = args[1]
    assert isinstance(cutoff, datetime)
    expected = before - timedelta(days=V2_RESEND_LOOKBACK_DAYS)
    assert abs((cutoff - expected).total_seconds()) < 5
