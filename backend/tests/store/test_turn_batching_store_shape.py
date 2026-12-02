"""SQL-shape tests for the message-batching statements in PostgresConversationStore (no DB).

These pin the exact SQL text and bound args so a reviewer can diff them against Postgres'
semantics. They do NOT prove the SQL prepares -- in-memory tests passed the 2026-12-02 interval
bug. The controller additionally PREPAREs these statements on temp tables via the Supabase MCP.
"""

from datetime import UTC, datetime, timedelta
from typing import Any

from app.store.postgres import PostgresConversationStore

NOW = datetime(2026, 12, 2, 10, 0, tzinfo=UTC)


def _row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": 3,
        "role": "user",
        "content": "hi",
        "created_at": NOW,
        "delivery_status": None,
        "sender": None,
    }
    row.update(overrides)
    return row


class _FakeConn:
    def __init__(
        self,
        *,
        row: dict[str, Any] | None = None,
        rows: list[dict[str, Any]] | None = None,
        value: object = None,
    ) -> None:
        self._row = row
        self._rows = rows or []
        self._value = value
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    async def fetchrow(self, sql: str, *args: Any) -> dict[str, Any] | None:
        self.calls.append((sql, args))
        return self._row

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        self.calls.append((sql, args))
        return self._rows

    async def fetchval(self, sql: str, *args: Any) -> object:
        self.calls.append((sql, args))
        return self._value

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


def _store(conn: _FakeConn) -> PostgresConversationStore:
    return PostgresConversationStore(_FakePool(conn))  # type: ignore[arg-type]


async def test_append_inbound_inserts_an_unanswered_user_row_with_a_cast_timestamp() -> None:
    conn = _FakeConn(row={"id": 41})
    assert await _store(conn).append_inbound(7, "hi", NOW) == 41
    sql, args = conn.calls[0]
    assert sql == (
        "INSERT INTO messages (conversation_id, role, content, answered, created_at)"
        " VALUES ($1, 'user', $2, false, COALESCE($3::timestamptz, now())) RETURNING id"
    )
    assert args == (7, "hi", NOW)


async def test_append_inbound_passes_none_so_the_db_clock_stamps_it() -> None:
    conn = _FakeConn(row={"id": 42})
    await _store(conn).append_inbound(7, "hi", None)
    assert conn.calls[0][1] == (7, "hi", None)


async def test_append_message_writes_answered_true_explicitly() -> None:
    conn = _FakeConn(row={"id": 5})
    assert await _store(conn).append_message(7, "assistant", "reply") == 5
    sql, args = conn.calls[0]
    assert sql == (
        "INSERT INTO messages (conversation_id, role, content, sender, answered) VALUES"
        " ($1, $2, $3, $4, true) RETURNING id"
    )
    assert args == (7, "assistant", "reply", None)


async def test_unanswered_reads_user_rows_not_answered_in_id_order() -> None:
    conn = _FakeConn(rows=[_row()])
    messages = await _store(conn).unanswered_user_messages(7)
    sql, args = conn.calls[0]
    assert sql == (
        "SELECT id, role, content, created_at, delivery_status, sender FROM messages"
        " WHERE conversation_id = $1 AND role = 'user' AND NOT answered ORDER BY id"
    )
    assert args == (7,)
    assert messages[0].id == 3
    assert messages[0].content == "hi"
    assert messages[0].created_at == NOW.isoformat()


async def test_mark_answered_uses_a_bigint_array_and_skips_an_empty_list() -> None:
    conn = _FakeConn()
    await _store(conn).mark_answered([])
    assert conn.calls == []
    await _store(conn).mark_answered((3, 4))
    sql, args = conn.calls[0]
    assert sql == "UPDATE messages SET answered = true WHERE id = ANY($1::bigint[])"
    assert args == ([3, 4],)


async def test_claim_turn_is_one_conditional_update_with_python_timestamps() -> None:
    conn = _FakeConn(value=7)
    lease = NOW + timedelta(seconds=90)
    assert await _store(conn).claim_turn(7, "abc", NOW, lease) is True
    assert len(conn.calls) == 1
    sql, args = conn.calls[0]
    assert sql == (
        "UPDATE conversations SET turn_owner = $2, turn_lease_until = $4"
        " WHERE id = $1 AND (turn_owner IS NULL OR turn_lease_until <= $3)"
        " RETURNING id"
    )
    assert "::interval" not in sql and "now()" not in sql
    assert args == (7, "abc", NOW, lease)


async def test_claim_turn_is_false_when_no_row_is_returned() -> None:
    conn = _FakeConn(value=None)
    assert await _store(conn).claim_turn(7, "abc", NOW, NOW + timedelta(seconds=90)) is False


async def test_release_turn_clears_only_the_callers_lease() -> None:
    conn = _FakeConn()
    await _store(conn).release_turn(7, "abc")
    sql, args = conn.calls[0]
    assert sql == (
        "UPDATE conversations SET turn_owner = NULL, turn_lease_until = NULL"
        " WHERE id = $1 AND turn_owner = $2"
    )
    assert args == (7, "abc")


async def test_recent_messages_excludes_ids_and_breaks_ties_by_id() -> None:
    conn = _FakeConn(rows=[_row(id=2, content="b"), _row(id=1, content="a")])
    messages = await _store(conn).recent_messages(7, 8, exclude_ids=[9])
    sql, args = conn.calls[0]
    assert sql == (
        "SELECT id, role, content, created_at, delivery_status, sender FROM messages"
        " WHERE conversation_id = $1 AND NOT (id = ANY($3::bigint[]))"
        " ORDER BY created_at DESC, id DESC LIMIT $2"
    )
    assert args == (7, 8, [9])
    assert [m.content for m in messages] == ["a", "b"]
    await _store(conn).recent_messages(7, 8)
    assert conn.calls[1][1] == (7, 8, [])


async def test_thread_reads_break_created_at_ties_by_id() -> None:
    conn = _FakeConn(rows=[_row(user_id="+911")])
    await _store(conn).find_messages_by_user_id("+911", limit=5)
    find_sql, _ = conn.calls[0]
    assert "SELECT m.id, m.role, m.content, m.created_at, m.delivery_status, m.sender" in find_sql
    assert find_sql.endswith("ORDER BY m.created_at DESC, m.id DESC LIMIT $2")
    latest = await _store(conn).last_messages_by_user_ids(["+911"])
    last_sql, _ = conn.calls[1]
    assert "c.user_id, m.id, m.role" in last_sql
    assert last_sql.endswith("ORDER BY c.user_id, m.created_at DESC, m.id DESC")
    assert latest["+911"].id == 3
