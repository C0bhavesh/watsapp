"""Health events + per-rule alert state (monitoring). Own file: postgres.py is already huge."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Protocol

import asyncpg

from app.store.pg_factory import LazyPool


class HealthSourceUnavailable(Exception):
    """A health data source (e.g. cron.job_run_details) cannot be read right now."""


@dataclass(frozen=True)
class AlertState:
    rule_key: str
    state: str
    last_alerted_at: datetime | None
    last_changed_at: datetime


_STUCK_STATES = ("queued", "processing")
_FAILURE_STATES = ("failed", "undeliverable")


@dataclass(frozen=True)
class _OutboundRow:
    state: str
    created_at: datetime
    updated_at: datetime
    last_error_code: str | None
    delivery_status: str | None


class HealthStore(Protocol):
    async def add_event(
        self, kind: str, severity: str, detail: str, created_at: datetime | None = None
    ) -> None: ...
    async def count_events(self, kinds: Sequence[str], since: datetime) -> int: ...
    async def purge_events_before(self, cutoff: datetime) -> int: ...
    async def count_stuck_outbound(self, older_than: datetime, created_after: datetime) -> int: ...
    async def count_outbound_failures(self, since: datetime) -> int: ...
    async def count_never_sent_expired(self, since: datetime) -> int: ...
    async def ensure_rejected_cursor(self, rule_key: str, default_ts: datetime) -> datetime: ...
    async def peek_rejected(
        self, cursor: datetime, codes: Sequence[str]
    ) -> tuple[int, datetime | None]: ...
    async def commit_rejected_cursor(self, rule_key: str, old: datetime, new: datetime) -> bool: ...
    async def last_job_success(self, jobname: str) -> datetime | None: ...
    async def ensure_golive(self, now: datetime) -> datetime: ...
    async def get_alert_state(self, rule_key: str) -> AlertState: ...
    async def set_state(self, rule_key: str, expected: str, new: str, now: datetime) -> bool: ...
    async def claim_alert(self, rule_key: str, now: datetime, cooldown: timedelta) -> bool: ...
    async def release_alert(self, rule_key: str) -> None: ...


class InMemoryHealthStore:
    def __init__(self) -> None:
        self._events: list[tuple[str, str, str, datetime]] = []
        self._alerts: dict[str, AlertState] = {}
        self._golive: datetime | None = None
        self._outbound: list[_OutboundRow] = []
        # Test knobs: the Postgres impl reads these from other tables / the cron schema. They are
        # age-agnostic baselines ADDED to any age-aware rows registered via add_outbound.
        self.stuck_outbound = 0
        self.outbound_failures = 0
        self.job_last_success: datetime | None = None
        self.job_unavailable = False

    def add_outbound(
        self,
        state: str,
        *,
        created_at: datetime,
        updated_at: datetime | None = None,
        last_error_code: str | None = None,
        delivery_status: str | None = None,
    ) -> None:
        """Register an age-aware outbound row so the count_* helpers model the real SQL windows."""
        self._outbound.append(
            _OutboundRow(
                state, created_at, updated_at or created_at, last_error_code, delivery_status
            )
        )

    async def add_event(
        self, kind: str, severity: str, detail: str, created_at: datetime | None = None
    ) -> None:
        self._events.append((kind, severity, detail, created_at or datetime.now(UTC)))

    async def count_events(self, kinds: Sequence[str], since: datetime) -> int:
        return sum(1 for k, _s, _d, at in self._events if k in kinds and at >= since)

    async def purge_events_before(self, cutoff: datetime) -> int:
        before = len(self._events)
        self._events = [e for e in self._events if e[3] >= cutoff]
        return before - len(self._events)

    async def count_stuck_outbound(self, older_than: datetime, created_after: datetime) -> int:
        rows = sum(
            1
            for r in self._outbound
            if r.state in _STUCK_STATES and created_after <= r.created_at < older_than
        )
        return self.stuck_outbound + rows

    async def count_outbound_failures(self, since: datetime) -> int:
        rows = sum(
            1
            for r in self._outbound
            if r.updated_at >= since
            and (r.state in _FAILURE_STATES or r.delivery_status == "failed")
            and (r.last_error_code or "") != "never_sent_expired"
        )
        return self.outbound_failures + rows

    async def count_never_sent_expired(self, since: datetime) -> int:
        return sum(
            1
            for r in self._outbound
            if r.updated_at >= since and (r.last_error_code or "") == "never_sent_expired"
        )

    async def ensure_rejected_cursor(self, rule_key: str, default_ts: datetime) -> datetime:
        st = await self.get_alert_state(rule_key)
        if st.last_alerted_at is not None:
            return st.last_alerted_at
        # Seed past everything that already exists so historical rejections never alert; a genuine
        # new rejection (updated_at strictly greater) will be the first thing the owner hears about.
        seed = max((r.updated_at for r in self._outbound), default=default_ts)
        self._alerts[rule_key] = AlertState(rule_key, st.state, seed, st.last_changed_at)
        return seed

    async def peek_rejected(
        self, cursor: datetime, codes: Sequence[str]
    ) -> tuple[int, datetime | None]:
        # Read-only: count rejections strictly newer than the cursor, including async Meta
        # rejections (delivery_status='failed' with state unchanged). The cursor is NOT advanced
        # here -- the caller commits it only after a successful send (at-least-once).
        matched = [
            r.updated_at
            for r in self._outbound
            if r.updated_at > cursor
            and (r.state in _FAILURE_STATES or r.delivery_status == "failed")
            and (r.last_error_code or "") in codes
        ]
        if not matched:
            return (0, None)
        return (len(matched), max(matched))

    async def commit_rejected_cursor(self, rule_key: str, old: datetime, new: datetime) -> bool:
        st = await self.get_alert_state(rule_key)
        if st.last_alerted_at != old:  # compare-and-swap: a concurrent tick already advanced it
            return False
        self._alerts[rule_key] = AlertState(rule_key, st.state, new, st.last_changed_at)
        return True

    async def last_job_success(self, jobname: str) -> datetime | None:
        if self.job_unavailable:
            raise HealthSourceUnavailable(jobname)
        return self.job_last_success

    async def ensure_golive(self, now: datetime) -> datetime:
        if self._golive is None:
            self._golive = now
        return self._golive

    async def get_alert_state(self, rule_key: str) -> AlertState:
        if rule_key not in self._alerts:
            now = datetime.now(UTC)
            self._alerts[rule_key] = AlertState(rule_key, "ok", None, now)
        return self._alerts[rule_key]

    async def set_state(self, rule_key: str, expected: str, new: str, now: datetime) -> bool:
        cur = await self.get_alert_state(rule_key)
        if cur.state != expected:
            return False
        self._alerts[rule_key] = AlertState(rule_key, new, cur.last_alerted_at, now)
        return True

    async def claim_alert(self, rule_key: str, now: datetime, cooldown: timedelta) -> bool:
        cur = await self.get_alert_state(rule_key)
        if cur.state != "firing":
            return False
        if cur.last_alerted_at is not None and cur.last_alerted_at > now - cooldown:
            return False
        self._alerts[rule_key] = AlertState(rule_key, cur.state, now, cur.last_changed_at)
        return True

    async def release_alert(self, rule_key: str) -> None:
        cur = await self.get_alert_state(rule_key)
        self._alerts[rule_key] = AlertState(rule_key, cur.state, None, cur.last_changed_at)


class PostgresHealthStore:
    def __init__(self, pool: LazyPool) -> None:
        self._pool = pool

    async def add_event(
        self, kind: str, severity: str, detail: str, created_at: datetime | None = None
    ) -> None:
        async with self._pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO health_events (kind, severity, detail, created_at) "
                "VALUES ($1, $2, $3, COALESCE($4, now()))",
                kind,
                severity,
                detail,
                created_at,
            )

    async def count_events(self, kinds: Sequence[str], since: datetime) -> int:
        async with self._pool.acquire() as conn:
            value = await conn.fetchval(
                "SELECT count(*) FROM health_events WHERE kind = ANY($1::text[]) "
                "AND created_at >= $2",
                list(kinds),
                since,
            )
        return int(value or 0)

    async def purge_events_before(self, cutoff: datetime) -> int:
        async with self._pool.acquire() as conn:
            status = await conn.execute("DELETE FROM health_events WHERE created_at < $1", cutoff)
        return int(status.split()[-1])

    async def count_stuck_outbound(self, older_than: datetime, created_after: datetime) -> int:
        async with self._pool.acquire() as conn:
            value = await conn.fetchval(
                "SELECT count(*) FROM outbound_messages "
                "WHERE state IN ('queued', 'processing') AND created_at < $1 AND created_at >= $2",
                older_than,
                created_after,
            )
        return int(value or 0)

    async def count_outbound_failures(self, since: datetime) -> int:
        async with self._pool.acquire() as conn:
            value = await conn.fetchval(
                "SELECT count(*) FROM outbound_messages WHERE updated_at >= $1 "
                "AND (state IN ('failed', 'undeliverable') OR delivery_status = 'failed') "
                "AND COALESCE(last_error_code, '') <> 'never_sent_expired'",
                since,
            )
        return int(value or 0)

    async def count_never_sent_expired(self, since: datetime) -> int:
        # Digest-only (Finding 5): messages dropped unsent because their window expired. Excluded
        # from count_outbound_failures above, so the digest reports them as a distinct third count.
        async with self._pool.acquire() as conn:
            value = await conn.fetchval(
                "SELECT count(*) FROM outbound_messages WHERE updated_at >= $1 "
                "AND last_error_code = 'never_sent_expired'",
                since,
            )
        return int(value or 0)

    async def ensure_rejected_cursor(self, rule_key: str, default_ts: datetime) -> datetime:
        # One-time seed of the rejection watermark (last_alerted_at of this rule_key). Seeding to
        # the newest existing outbound row means no historical rejection ever pages the owner on the
        # first tick after deploy; thereafter last_alerted_at is a real DB timestamp, never NULL (a
        # failed send simply does not advance it -- it is never cleared), so NULL unambiguously
        # means "not yet initialised". When no row exists yet the fallback is the DB clock (now()),
        # NOT default_ts, so the seed can never be skewed by the app clock; default_ts is the
        # in-memory store's fallback only.
        async with self._pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO alert_state (rule_key) VALUES ($1) ON CONFLICT (rule_key) DO NOTHING",
                rule_key,
            )
            await conn.execute(
                "UPDATE alert_state SET last_alerted_at = "
                "COALESCE((SELECT max(updated_at) FROM outbound_messages), now()) "
                "WHERE rule_key = $1 AND last_alerted_at IS NULL",
                rule_key,
            )
            value = await conn.fetchval(
                "SELECT last_alerted_at FROM alert_state WHERE rule_key = $1", rule_key
            )
        _ = default_ts  # Postgres seeds from the DB clock; the param satisfies the shared Protocol.
        return value  # type: ignore[no-any-return]

    async def peek_rejected(
        self, cursor: datetime, codes: Sequence[str]
    ) -> tuple[int, datetime | None]:
        # Read-only count of Meta-rejected messages (non-retryable codes, reused from outbox_drain's
        # classification) strictly newer than the cursor. Includes async rejections surfaced by the
        # delivery-status webhook (delivery_status='failed' with the send row's state unchanged,
        # e.g. 'template_sent'); that webhook bumps updated_at, so the cursor advances for them too.
        # never_sent_expired is excluded by construction (not in `codes`). The MAX updated_at is a
        # real DB timestamp; the cursor is NOT advanced here (the caller commits after a good send).
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT count(*) AS n, max(updated_at) AS mx FROM outbound_messages "
                "WHERE updated_at > $1 "
                "AND (state IN ('failed', 'undeliverable') OR delivery_status = 'failed') "
                "AND last_error_code = ANY($2::text[])",
                cursor,
                list(codes),
            )
        count = int(row["n"] or 0)
        return (count, row["mx"]) if count else (0, None)

    async def commit_rejected_cursor(self, rule_key: str, old: datetime, new: datetime) -> bool:
        # Advance the watermark old -> new, but only as a compare-and-swap on the OLD value, so two
        # overlapping ticks can never both advance the same batch. Called ONLY after a successful
        # send, so a crash/failure between peek and send simply leaves the cursor and re-alerts next
        # tick (at-least-once).
        async with self._pool.acquire() as conn:
            won = await conn.fetchrow(
                "UPDATE alert_state SET last_alerted_at = $2 "
                "WHERE rule_key = $1 AND last_alerted_at IS NOT DISTINCT FROM $3 "
                "RETURNING rule_key",
                rule_key,
                new,
                old,
            )
        return won is not None

    async def last_job_success(self, jobname: str) -> datetime | None:
        try:
            async with self._pool.acquire() as conn:
                value = await conn.fetchval(
                    "SELECT max(d.end_time) FROM cron.job_run_details d "
                    "JOIN cron.job j ON j.jobid = d.jobid "
                    "WHERE j.jobname = $1 AND d.status = 'succeeded'",
                    jobname,
                )
        except asyncpg.PostgresError as exc:
            raise HealthSourceUnavailable(jobname) from exc
        return value  # type: ignore[no-any-return]

    async def ensure_golive(self, now: datetime) -> datetime:
        async with self._pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO alert_state (rule_key, created_at, last_changed_at) "
                "VALUES ('_golive', $1, $1) ON CONFLICT (rule_key) DO NOTHING",
                now,
            )
            value = await conn.fetchval(
                "SELECT created_at FROM alert_state WHERE rule_key = '_golive'"
            )
        return value  # type: ignore[no-any-return]

    async def get_alert_state(self, rule_key: str) -> AlertState:
        async with self._pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO alert_state (rule_key) VALUES ($1) ON CONFLICT (rule_key) DO NOTHING",
                rule_key,
            )
            row = await conn.fetchrow(
                "SELECT rule_key, state, last_alerted_at, last_changed_at "
                "FROM alert_state WHERE rule_key = $1",
                rule_key,
            )
        return AlertState(
            row["rule_key"], row["state"], row["last_alerted_at"], row["last_changed_at"]
        )

    async def set_state(self, rule_key: str, expected: str, new: str, now: datetime) -> bool:
        async with self._pool.acquire() as conn:
            status = await conn.execute(
                "UPDATE alert_state SET state = $3::text, last_changed_at = $4 "
                "WHERE rule_key = $1 AND state = $2",
                rule_key,
                expected,
                new,
                now,
            )
        return bool(status == "UPDATE 1")

    async def claim_alert(self, rule_key: str, now: datetime, cooldown: timedelta) -> bool:
        cutoff = now - cooldown  # computed here: timestamptz <= interval does not prepare
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "UPDATE alert_state SET last_alerted_at = $2 "
                "WHERE rule_key = $1 AND state = 'firing' "
                "AND (last_alerted_at IS NULL OR last_alerted_at <= $3) "
                "RETURNING rule_key",
                rule_key,
                now,
                cutoff,
            )
        return row is not None

    async def release_alert(self, rule_key: str) -> None:
        async with self._pool.acquire() as conn:
            await conn.execute(
                "UPDATE alert_state SET last_alerted_at = NULL WHERE rule_key = $1", rule_key
            )
