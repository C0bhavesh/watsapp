"""SQL-shape regression tests for PostgresHealthStore (no real DB needed).

claim_alert once used `$2 - $3::interval`, which Postgres cannot prepare against a timestamptz
comparison ("operator does not exist: timestamp with time zone <= interval"). The cutoff is now
computed in Python; these assert the SQL text/args the connection actually receives.
"""

from datetime import UTC, datetime, timedelta
from typing import Any

from app.store.health import PostgresHealthStore

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


class _FakeConn:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    async def fetchrow(self, sql: str, *args: Any) -> dict[str, Any]:
        self.calls.append((sql, args))
        return {"rule_key": "r", "n": 0, "mx": None}

    async def fetchval(self, sql: str, *args: Any) -> int:
        self.calls.append((sql, args))
        return 0

    async def execute(self, sql: str, *args: Any) -> str:
        self.calls.append((sql, args))
        return "UPDATE 1"


class _FakePool:
    def __init__(self, conn: _FakeConn) -> None:
        self._conn = conn

    def acquire(self) -> Any:
        conn = self._conn

        class _Acq:
            async def __aenter__(self) -> _FakeConn:
                return conn

            async def __aexit__(self, *exc: object) -> bool:
                return False

        return _Acq()


async def test_claim_alert_sql_has_no_interval_cast_and_binds_python_cutoff() -> None:
    conn = _FakeConn()
    store = PostgresHealthStore(_FakePool(conn))  # type: ignore[arg-type]
    cooldown = timedelta(hours=1)

    assert await store.claim_alert("r", NOW, cooldown) is True

    sql, args = conn.calls[0]
    assert "::interval" not in sql
    assert "last_alerted_at <= $3" in sql
    assert args == ("r", NOW, NOW - cooldown)


async def test_set_state_sql_never_touches_last_alerted_at() -> None:
    conn = _FakeConn()
    store = PostgresHealthStore(_FakePool(conn))  # type: ignore[arg-type]

    await store.set_state("r", "ok", "firing", NOW)

    sql, _args = conn.calls[0]
    assert "last_alerted_at" not in sql


async def test_peek_rejected_uses_strict_watermark_code_array_and_async_failures() -> None:
    conn = _FakeConn()
    store = PostgresHealthStore(_FakePool(conn))  # type: ignore[arg-type]
    codes = ("131026", "131047", "131049")

    assert await store.peek_rejected(NOW, codes) == (0, None)

    sql, args = conn.calls[0]
    assert "updated_at > $1" in sql  # strict watermark: an already-alerted row never re-counts
    # includes async Meta rejections surfaced by the delivery-status webhook (finding 4)
    assert "state IN ('failed', 'undeliverable') OR delivery_status = 'failed'" in sql
    assert "last_error_code = ANY($2::text[])" in sql
    assert args == (NOW, list(codes))


async def test_commit_rejected_cursor_is_cas_on_old_watermark() -> None:
    conn = _FakeConn()
    store = PostgresHealthStore(_FakePool(conn))  # type: ignore[arg-type]

    assert await store.commit_rejected_cursor("outbound_rejected", NOW, NOW) is True

    sql, args = conn.calls[0]
    assert "last_alerted_at = $2" in sql
    assert "last_alerted_at IS NOT DISTINCT FROM $3" in sql
    assert args == ("outbound_rejected", NOW, NOW)


async def test_ensure_rejected_cursor_seed_falls_back_to_db_now() -> None:
    conn = _FakeConn()
    store = PostgresHealthStore(_FakePool(conn))  # type: ignore[arg-type]

    await store.ensure_rejected_cursor("outbound_rejected", NOW)

    seed_sql = conn.calls[1][0]  # [0] is the INSERT ... ON CONFLICT, [1] the seeding UPDATE
    assert "COALESCE((SELECT max(updated_at) FROM outbound_messages), now())" in seed_sql
    assert "WHERE rule_key = $1 AND last_alerted_at IS NULL" in seed_sql
