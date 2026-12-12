"""Fast unit test: the Postgres atomic-claim SQL shape (no real DB needed).

`claim_queued_outbound` must, in ONE round trip inside an explicit transaction, both select the
oldest queued rows AND flip them to 'processing' — with `FOR UPDATE SKIP LOCKED` so two overlapping
cron runs can never both claim the same row. A real-DB concurrency proof lives in
`tests/store/test_outbox_drain_pg.py`; this asserts the exact SQL the code sends so a review can
diff it against Postgres' semantics without a live database (cf. the 2026-08-12 "has tests !=
matches the real schema" learning — mock-backed tests validate request shape, not the live engine).
"""

from typing import Any

from app.store.base import NEVER_SENT_EXPIRED_CODE, STALE_PROCESSING_CODE, OutboundClaim
from app.store.postgres import PostgresIngestStore


class _FakeConn:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows
        self.fetch_calls: list[tuple[str, tuple[Any, ...], bool]] = []
        self.execute_calls: list[tuple[str, tuple[Any, ...], bool]] = []
        self._in_txn = False

    def transaction(self) -> Any:
        conn = self

        class _Txn:
            async def __aenter__(self) -> "_Txn":
                conn._in_txn = True
                return self

            async def __aexit__(self, *exc: object) -> bool:
                conn._in_txn = False
                return False

        return _Txn()

    async def execute(self, sql: str, *args: Any) -> str:
        self.execute_calls.append((sql, args, self._in_txn))
        return "UPDATE 0"

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        self.fetch_calls.append((sql, args, self._in_txn))
        return self._rows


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


async def test_claim_sql_is_atomic_transactional_and_skip_locked() -> None:
    row = {
        "id": 7,
        "dedupe_key": "order_created:gid://shopify/Order/1",
        "phone_e164": "+911111111111",
        "payload_json": "{}",
        "attempts": 0,
    }
    conn = _FakeConn([row])
    store = PostgresIngestStore(_FakePool(conn))  # type: ignore[arg-type]

    claims = await store.claim_queued_outbound(limit=25)

    # TWO expiry UPDATEs run inside the claim transaction, BEFORE the claim:
    # (1) age ceiling: any queued/processing row older than the 60-minute ceiling (by created_at)
    #     is flipped to 'failed'/'never_sent_expired' WITHOUT sending;
    # (2) stale-processing: a row stuck 'processing' past the 10-minute threshold (by updated_at)
    #     is flipped TERMINAL 'failed'/'stale_processing' (owner decision 2026-12-11) -- never
    #     reclaimed/resent, since its outcome is unknown.
    assert len(conn.execute_calls) == 2
    expiry_sql, expiry_args, expiry_in_txn = conn.execute_calls[0]
    assert expiry_in_txn is True
    assert "SET state = 'failed'" in expiry_sql
    assert (
        "WHERE state IN ('queued', 'processing')"
        "   AND created_at < now() - interval '60 minutes'"
    ) in expiry_sql
    assert expiry_args == (NEVER_SENT_EXPIRED_CODE,)

    stale_sql, stale_args, stale_in_txn = conn.execute_calls[1]
    assert stale_in_txn is True
    assert "SET state = 'failed'" in stale_sql
    assert "WHERE state = 'processing' AND updated_at < now() - interval '10 minutes'" in stale_sql
    assert stale_args == (STALE_PROCESSING_CODE,)

    assert len(conn.fetch_calls) == 1
    sql, args, ran_in_txn = conn.fetch_calls[0]
    assert ran_in_txn is True  # the CTE + row lock must run inside an explicit transaction
    assert "FOR UPDATE SKIP LOCKED" in sql  # concurrent claims skip already-locked rows
    assert "state = 'processing'" in sql  # atomically flips claimed rows out of 'queued'
    # Claims ONLY genuinely 'queued' rows now (no stale-'processing' reclaim arm -- those are made
    # terminal 'failed'/'stale_processing' by expiry (2) above, never re-sent). The created_at >=
    # 60-minute guard rides on the same predicate (defence-in-depth alongside expiry (1)).
    assert (
        "WHERE state = 'queued'"
        "   AND created_at >= now() - interval '60 minutes'"
    ) in sql
    assert "RETURNING id, dedupe_key, phone_e164, payload_json, attempts, retry_count" in sql
    assert args == (25,)
    assert claims == [
        OutboundClaim(
            id=7,
            dedupe_key="order_created:gid://shopify/Order/1",
            phone_e164="+911111111111",
            payload_json="{}",
            attempts=0,
        )
    ]


async def test_reconcile_claim_sql_is_atomic_transactional_and_skip_locked() -> None:
    # orders_awaiting_cancel_reconcile must, like claim_queued_outbound, atomically SELECT the
    # rows still 'cancel_requested' AND flip them to a transient 'cancel_reconciling' state in ONE
    # round trip inside a transaction, with FOR UPDATE SKIP LOCKED so two overlapping reconcile
    # runs can never both claim the same order and thus double-send cod_cancel. It also reclaims a
    # 'cancel_reconciling' row abandoned by a killed invocation once it is older than 10 minutes.
    conn = _FakeConn([{"order_gid": "gid://shopify/Order/1"}])
    store = PostgresIngestStore(_FakePool(conn))  # type: ignore[arg-type]

    gids = await store.orders_awaiting_cancel_reconcile(limit=25)

    assert len(conn.fetch_calls) == 1
    sql, args, ran_in_txn = conn.fetch_calls[0]
    assert ran_in_txn is True  # the CTE + row lock must run inside an explicit transaction
    assert "FOR UPDATE SKIP LOCKED" in sql  # concurrent claims skip already-locked rows
    assert "SET status = 'cancel_reconciling'" in sql  # atomic flip out of cancel_requested
    assert (
        "WHERE status = 'cancel_requested'"
        " OR (status = 'cancel_reconciling'"
        " AND updated_at < now() - interval '10 minutes')"
    ) in sql
    assert "RETURNING order_gid" in sql
    assert args == (25,)
    assert gids == ["gid://shopify/Order/1"]
