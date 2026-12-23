from datetime import UTC, datetime, timedelta

from app.core.health_rules import (
    RULE_JOB,
    RULE_OUTBOUND,
    RULE_OUTBOUND_BURST,
    RULE_TURN,
    RULE_WEBHOOK_DB,
    alert_text,
    clear_text,
    evaluate_rules,
    rejected_result,
)
from app.store.health import InMemoryHealthStore

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
GOLIVE = NOW - timedelta(days=1)
LONG_GOLIVE = NOW - timedelta(days=30)


async def _events(store: InMemoryHealthStore, kind: str, n: int, minutes_ago: int) -> None:
    for _ in range(n):
        await store.add_event(kind, "error", "x", created_at=NOW - timedelta(minutes=minutes_ago))


def _by_key(results):
    return {r.key: r for r in results}


async def test_webhook_db_fires_at_three_in_ten_minutes() -> None:
    s = InMemoryHealthStore()
    s.job_last_success = NOW
    await _events(s, "webhook_5xx", 2, 5)
    assert _by_key(await evaluate_rules(s, NOW, GOLIVE))[RULE_WEBHOOK_DB].firing is False
    await _events(s, "db_error", 1, 9)
    assert _by_key(await evaluate_rules(s, NOW, GOLIVE))[RULE_WEBHOOK_DB].firing is True


async def test_webhook_db_ignores_events_outside_window() -> None:
    s = InMemoryHealthStore()
    s.job_last_success = NOW
    await _events(s, "webhook_5xx", 5, 11)
    assert _by_key(await evaluate_rules(s, NOW, GOLIVE))[RULE_WEBHOOK_DB].firing is False


async def test_webhook_db_window_edge_is_inclusive() -> None:
    s = InMemoryHealthStore()
    s.job_last_success = NOW
    for _ in range(3):
        await s.add_event("webhook_5xx", "error", "x", created_at=NOW - timedelta(minutes=10))
    assert _by_key(await evaluate_rules(s, NOW, GOLIVE))[RULE_WEBHOOK_DB].firing is True


async def test_webhook_db_event_just_outside_window_does_not_count() -> None:
    s = InMemoryHealthStore()
    s.job_last_success = NOW
    old = NOW - timedelta(minutes=10, seconds=1)
    for _ in range(3):
        await s.add_event("webhook_5xx", "error", "x", created_at=old)
    assert _by_key(await evaluate_rules(s, NOW, GOLIVE))[RULE_WEBHOOK_DB].firing is False


async def test_turn_window_edge_is_inclusive_and_just_outside_excluded() -> None:
    s = InMemoryHealthStore()
    s.job_last_success = NOW
    for _ in range(3):
        await s.add_event("turn_timeout", "error", "x", created_at=NOW - timedelta(minutes=15))
    assert _by_key(await evaluate_rules(s, NOW, GOLIVE))[RULE_TURN].firing is True
    s2 = InMemoryHealthStore()
    s2.job_last_success = NOW
    old = NOW - timedelta(minutes=15, seconds=1)
    for _ in range(3):
        await s2.add_event("turn_timeout", "error", "x", created_at=old)
    assert _by_key(await evaluate_rules(s2, NOW, GOLIVE))[RULE_TURN].firing is False


async def test_return_scope_denied_events_alone_never_trip_turn_degraded() -> None:
    # security M1/M5: a read_returns scope-denied event is recorded under KIND_RETURN_SCOPE_DENIED,
    # which is deliberately NOT in TURN_KINDS. A burst of them (even above the turn threshold) must
    # never fire the turn_degraded owner alert -- they are a traceable scope-loss signal, not a
    # turn failure.
    from app.core.health import KIND_RETURN_SCOPE_DENIED

    s = InMemoryHealthStore()
    s.job_last_success = NOW
    await _events(s, KIND_RETURN_SCOPE_DENIED, 5, 1)
    assert _by_key(await evaluate_rules(s, NOW, GOLIVE))[RULE_TURN].firing is False


async def test_job_silence_edge_exactly_thirty_minutes_does_not_fire() -> None:
    s = InMemoryHealthStore()
    s.job_last_success = NOW - timedelta(minutes=30)
    assert _by_key(await evaluate_rules(s, NOW, GOLIVE))[RULE_JOB].firing is False
    s.job_last_success = NOW - timedelta(minutes=30, seconds=1)
    assert _by_key(await evaluate_rules(s, NOW, GOLIVE))[RULE_JOB].firing is True


async def test_job_never_succeeded_golive_edge_exactly_thirty_minutes_does_not_fire() -> None:
    s = InMemoryHealthStore()
    s.job_last_success = None
    at_edge = _by_key(await evaluate_rules(s, NOW, NOW - timedelta(minutes=30)))
    assert at_edge[RULE_JOB].firing is False
    past = _by_key(await evaluate_rules(s, NOW, NOW - timedelta(minutes=30, seconds=1)))
    assert past[RULE_JOB].firing is True


async def test_outbound_digest_fires_only_when_stuck_over_24h() -> None:
    s = InMemoryHealthStore()
    s.job_last_success = NOW
    s.add_outbound("queued", created_at=NOW - timedelta(hours=10))  # slow, not yet 24h -> no alert
    assert _by_key(await evaluate_rules(s, NOW, LONG_GOLIVE))[RULE_OUTBOUND].firing is False
    s.add_outbound("processing", created_at=NOW - timedelta(hours=25))  # stuck > 24h
    r = _by_key(await evaluate_rules(s, NOW, LONG_GOLIVE))[RULE_OUTBOUND]
    assert r.firing is True
    assert "1 message(s) stuck over 24 hours" in r.summary


async def test_outbound_digest_fires_on_any_failure_in_24h_and_reports_three_counts() -> None:
    s = InMemoryHealthStore()
    s.job_last_success = NOW
    s.outbound_failures = 1  # a single ordinary failure, nowhere near the burst threshold
    r = _by_key(await evaluate_rules(s, NOW, LONG_GOLIVE))[RULE_OUTBOUND]
    assert r.firing is True
    assert "0 message(s) stuck over 24 hours" in r.summary
    assert "1 failed" in r.summary
    assert "0 never sent in the last 24 hours" in r.summary


async def test_outbound_digest_fires_on_never_sent_expired_alone() -> None:
    s = InMemoryHealthStore()
    s.job_last_success = NOW
    s.add_outbound(
        "failed",
        created_at=NOW,
        updated_at=NOW - timedelta(hours=1),
        last_error_code="never_sent_expired",
    )
    r = _by_key(await evaluate_rules(s, NOW, LONG_GOLIVE))[RULE_OUTBOUND]
    assert r.firing is True  # never-sent counts even though it is excluded from the failure count
    assert "0 message(s) stuck over 24 hours" in r.summary
    assert "0 failed" in r.summary
    assert "1 never sent in the last 24 hours" in r.summary


async def test_burst_rule_fires_at_five_failures_in_30_minutes() -> None:
    s = InMemoryHealthStore()
    s.job_last_success = NOW
    s.outbound_failures = 4
    assert _by_key(await evaluate_rules(s, NOW, GOLIVE))[RULE_OUTBOUND_BURST].firing is False
    s.outbound_failures = 5
    r = _by_key(await evaluate_rules(s, NOW, GOLIVE))[RULE_OUTBOUND_BURST]
    assert r.firing is True
    assert "5 failed in the last 30 minutes" in r.summary


def test_rejected_result_fires_only_when_count_positive() -> None:
    assert rejected_result(0).firing is False
    fired = rejected_result(2)
    assert fired.firing is True
    assert "2 message(s) rejected by Meta" in fired.summary


async def test_turn_degraded_counts_three_kinds_in_fifteen_minutes() -> None:
    s = InMemoryHealthStore()
    s.job_last_success = NOW
    await _events(s, "turn_timeout", 1, 3)
    await _events(s, "turn_fallback", 1, 3)
    assert _by_key(await evaluate_rules(s, NOW, GOLIVE))[RULE_TURN].firing is False
    await _events(s, "slow_turn", 1, 14)
    assert _by_key(await evaluate_rules(s, NOW, GOLIVE))[RULE_TURN].firing is True


async def test_job_rule_fires_after_thirty_minutes_silence() -> None:
    s = InMemoryHealthStore()
    s.job_last_success = NOW - timedelta(minutes=29)
    assert _by_key(await evaluate_rules(s, NOW, GOLIVE))[RULE_JOB].firing is False
    s.job_last_success = NOW - timedelta(minutes=31)
    assert _by_key(await evaluate_rules(s, NOW, GOLIVE))[RULE_JOB].firing is True


async def test_job_rule_never_succeeded_only_fires_after_golive_grace() -> None:
    s = InMemoryHealthStore()
    s.job_last_success = None
    fresh = _by_key(await evaluate_rules(s, NOW, NOW - timedelta(minutes=10)))
    assert fresh[RULE_JOB].firing is False
    stale = _by_key(await evaluate_rules(s, NOW, NOW - timedelta(minutes=40)))
    assert stale[RULE_JOB].firing is True


async def test_job_rule_unknown_when_source_unavailable_and_does_not_fire() -> None:
    s = InMemoryHealthStore()
    s.job_unavailable = True
    r = _by_key(await evaluate_rules(s, NOW, GOLIVE))[RULE_JOB]
    assert r.unknown is True and r.firing is False


async def test_one_failing_rule_does_not_block_others(monkeypatch) -> None:
    s = InMemoryHealthStore()
    s.job_last_success = NOW

    async def boom(*a, **k):
        raise RuntimeError("x")

    monkeypatch.setattr(s, "count_outbound_failures", boom)
    results = _by_key(await evaluate_rules(s, NOW, GOLIVE))
    assert results[RULE_OUTBOUND].unknown is True
    assert results[RULE_WEBHOOK_DB].unknown is False


def test_alert_text_is_single_line_and_bounded() -> None:
    from app.core.health_rules import RuleResult

    summary = "Webhook or database errors: 5 in the last 10 minutes"
    text = alert_text(RuleResult(RULE_WEBHOOK_DB, True, summary))
    assert "\n" not in text and "\t" not in text and len(text) <= 300
    assert "5 in the last 10 minutes" in text


def test_clear_text_names_the_problem() -> None:
    assert clear_text(RULE_JOB) == "All clear: Scheduled delivery job not running resolved"
