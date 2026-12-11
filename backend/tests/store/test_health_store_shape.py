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


async def test_advance_rejected_cursor_uses_strict_watermark_and_code_array() -> None:
    conn = _FakeConn()
    store = PostgresHealthStore(_FakePool(conn))  # type: ignore[arg-type]
    codes = ("131026", "131047", "131049")

    assert await store.advance_rejected_cursor("outbound_rejected", NOW, codes) == (0, None)

    sql, args = conn.calls[0]
    assert "updated_at > $1" in sql  # strict watermark: an already-alerted row never re-counts
    assert "state IN ('failed', 'undeliverable')" in sql
    assert "last_error_code = ANY($2::text[])" in sql
    assert args == (NOW, list(codes))


async def test_advance_rejected_cursor_claim_is_cas_on_old_watermark() -> None:
    class _WonConn(_FakeConn):
        async def fetchrow(self, sql: str, *args: Any) -> dict[str, Any]:
            self.calls.append((sql, args))
            if "count(*)" in sql:
                return {"n": 1, "mx": NOW}
            return {"rule_key": "r"}  # the CAS UPDATE returned a row -> this tick won

    conn = _WonConn()
    store = PostgresHealthStore(_FakePool(conn))  # type: ignore[arg-type]

    assert await store.advance_rejected_cursor("outbound_rejected", NOW, ("131026",)) == (1, NOW)

    cas_sql, cas_args = conn.calls[1]
    assert "last_alerted_at IS NOT DISTINCT FROM $3" in cas_sql
    assert cas_args == ("outbound_rejected", NOW, NOW)
