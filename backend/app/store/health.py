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
    async def count_rejected_outbound(self, since: datetime, codes: Sequence[str]) -> int: ...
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
            _OutboundRow(state, created_at, updated_at or created_at, last_error_code,
                         delivery_status)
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
            1 for r in self._outbound
            if r.state in _STUCK_STATES and created_after <= r.created_at < older_than
        )
        return self.stuck_outbound + rows

    async def count_outbound_failures(self, since: datetime) -> int:
        rows = sum(
            1 for r in self._outbound
            if r.updated_at >= since
            and (r.state in _FAILURE_STATES or r.delivery_status == "failed")
            and (r.last_error_code or "") != "never_sent_expired"
        )
        return self.outbound_failures + rows

    async def count_rejected_outbound(self, since: datetime, codes: Sequence[str]) -> int:
        # Strict `>`: once an alert claims the watermark (last_alerted_at), rows at/below it are
        # never re-counted, so each Meta-rejected message alerts exactly once.
        return sum(
            1 for r in self._outbound
            if r.updated_at > since
            and r.state in _FAILURE_STATES
            and (r.last_error_code or "") in codes
        )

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
                kind, severity, detail, created_at,
            )

    async def count_events(self, kinds: Sequence[str], since: datetime) -> int:
        async with self._pool.acquire() as conn:
            value = await conn.fetchval(
                "SELECT count(*) FROM health_events WHERE kind = ANY($1::text[]) "
                "AND created_at >= $2",
                list(kinds), since,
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
                older_than, created_after,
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

    async def count_rejected_outbound(self, since: datetime, codes: Sequence[str]) -> int:
        # Messages Meta terminally rejected (non-retryable 4xx codes, see outbox_drain's
        # classification). Strict `updated_at > $1`: $1 is the alert watermark (last_alerted_at),
        # so a message already alerted on an earlier tick is never re-counted. never_sent_expired
        # is excluded by construction (it is not one of the rejected `codes`).
        async with self._pool.acquire() as conn:
            value = await conn.fetchval(
                "SELECT count(*) FROM outbound_messages WHERE updated_at > $1 "
                "AND state IN ('failed', 'undeliverable') AND last_error_code = ANY($2::text[])",
                since, list(codes),
            )
        return int(value or 0)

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
                rule_key, expected, new, now,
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
                rule_key, now, cutoff,
            )
        return row is not None

    async def release_alert(self, rule_key: str) -> None:
        async with self._pool.acquire() as conn:
            await conn.execute(
                "UPDATE alert_state SET last_alerted_at = NULL WHERE rule_key = $1", rule_key
            )
