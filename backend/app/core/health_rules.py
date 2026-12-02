"""Pure health-rule evaluation. Reads counts from a HealthStore; decides firing/not."""

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

from app.core.health import (
    KIND_DB_ERROR,
    KIND_SLOW_TURN,
    KIND_TURN_FALLBACK,
    KIND_TURN_TIMEOUT,
    KIND_WEBHOOK_5XX,
)
from app.store.health import HealthSourceUnavailable, HealthStore

logger = logging.getLogger("app.core.health_rules")

RULE_WEBHOOK_DB = "webhook_db_errors"
RULE_OUTBOUND = "outbound_stuck"
RULE_TURN = "turn_degraded"
RULE_JOB = "job_not_running"

WEBHOOK_DB_KINDS = (KIND_WEBHOOK_5XX, KIND_DB_ERROR)
TURN_KINDS = (KIND_TURN_TIMEOUT, KIND_TURN_FALLBACK, KIND_SLOW_TURN)

WEBHOOK_DB_THRESHOLD = 3
WEBHOOK_DB_WINDOW = timedelta(minutes=10)
STUCK_AFTER = timedelta(minutes=15)
DELIVERY_FAIL_THRESHOLD = 5
DELIVERY_FAIL_WINDOW = timedelta(minutes=30)
TURN_THRESHOLD = 3
TURN_WINDOW = timedelta(minutes=15)
JOB_NAME = "delivery-confirm-sweep"
JOB_MAX_SILENCE = timedelta(minutes=30)

_LABELS = {
    RULE_WEBHOOK_DB: "Webhook or database errors",
    RULE_OUTBOUND: "Outbound messages stuck or failing",
    RULE_TURN: "Customer replies slow or failing",
    RULE_JOB: "Scheduled delivery job not running",
}


@dataclass(frozen=True)
class RuleResult:
    key: str
    firing: bool
    summary: str
    unknown: bool = False


async def _webhook_db(store: HealthStore, now: datetime, golive: datetime) -> RuleResult:
    n = await store.count_events(WEBHOOK_DB_KINDS, now - WEBHOOK_DB_WINDOW)
    return RuleResult(
        RULE_WEBHOOK_DB,
        n >= WEBHOOK_DB_THRESHOLD,
        f"{_LABELS[RULE_WEBHOOK_DB]}: {n} in the last 10 minutes",
    )


async def _outbound(store: HealthStore, now: datetime, golive: datetime) -> RuleResult:
    stuck = await store.count_stuck_outbound(now - STUCK_AFTER, golive)
    failures = await store.count_outbound_failures(now - DELIVERY_FAIL_WINDOW)
    firing = stuck > 0 or failures >= DELIVERY_FAIL_THRESHOLD
    return RuleResult(
        RULE_OUTBOUND,
        firing,
        f"{_LABELS[RULE_OUTBOUND]}: {stuck} stuck over 15 minutes, {failures} failed in 30 minutes",
    )


async def _turn(store: HealthStore, now: datetime, golive: datetime) -> RuleResult:
    n = await store.count_events(TURN_KINDS, now - TURN_WINDOW)
    return RuleResult(
        RULE_TURN,
        n >= TURN_THRESHOLD,
        f"{_LABELS[RULE_TURN]}: {n} in the last 15 minutes",
    )


async def _job(store: HealthStore, now: datetime, golive: datetime) -> RuleResult:
    try:
        last = await store.last_job_success(JOB_NAME)
    except HealthSourceUnavailable:
        logger.warning("health rule %s: cron history unavailable", RULE_JOB)
        return RuleResult(RULE_JOB, False, "", unknown=True)
    if last is None:
        firing = now - golive > JOB_MAX_SILENCE
    else:
        firing = now - last > JOB_MAX_SILENCE
    return RuleResult(RULE_JOB, firing, f"{_LABELS[RULE_JOB]}: no success in 30 minutes")


_RuleFn = Callable[[HealthStore, datetime, datetime], Awaitable[RuleResult]]
_RULES: tuple[tuple[str, _RuleFn], ...] = (
    (RULE_WEBHOOK_DB, _webhook_db),
    (RULE_OUTBOUND, _outbound),
    (RULE_TURN, _turn),
    (RULE_JOB, _job),
)


async def evaluate_rules(store: HealthStore, now: datetime, golive: datetime) -> list[RuleResult]:
    """Evaluate every rule independently: one failing rule never blocks the others."""
    results: list[RuleResult] = []
    for key, fn in _RULES:
        try:
            results.append(await fn(store, now, golive))
        except Exception:  # noqa: BLE001 - isolate rule failures
            logger.exception("health rule %s failed", key)
            results.append(RuleResult(key, False, "", unknown=True))
    return results


def _one_line(text: str) -> str:
    return " ".join(text.split())[:300]


def alert_text(result: RuleResult) -> str:
    return _one_line(result.summary)


def clear_text(key: str) -> str:
    return _one_line(f"All clear: {_LABELS.get(key, key)} resolved")
