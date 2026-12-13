import asyncio
from datetime import UTC, datetime, timedelta

from app.store.health import InMemoryHealthStore

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
REJECTED_KEY = "outbound_rejected"


async def test_count_events_filters_kind_and_window() -> None:
    s = InMemoryHealthStore()
    await s.add_event("webhook_5xx", "error", "a", created_at=NOW - timedelta(minutes=5))
    await s.add_event("db_error", "error", "b", created_at=NOW - timedelta(minutes=20))
    await s.add_event("slow_turn", "warning", "c", created_at=NOW - timedelta(minutes=1))
    since = NOW - timedelta(minutes=10)
    assert await s.count_events(["webhook_5xx", "db_error"], since) == 1


async def test_purge_events_before_returns_deleted_count() -> None:
    s = InMemoryHealthStore()
    await s.add_event("db_error", "error", "old", created_at=NOW - timedelta(days=20))
    await s.add_event("db_error", "error", "new", created_at=NOW)
    assert await s.purge_events_before(NOW - timedelta(days=14)) == 1
    assert await s.count_events(["db_error"], NOW - timedelta(days=30)) == 1


async def test_ensure_golive_is_idempotent() -> None:
    s = InMemoryHealthStore()
    first = await s.ensure_golive(NOW)
    second = await s.ensure_golive(NOW + timedelta(hours=1))
    assert first == second == NOW


async def test_get_alert_state_defaults_to_ok() -> None:
    s = InMemoryHealthStore()
    st = await s.get_alert_state("r")
    assert st.state == "ok" and st.last_alerted_at is None


async def test_set_state_is_conditional_and_never_clears_last_alert() -> None:
    s = InMemoryHealthStore()
    await s.get_alert_state("r")
    assert await s.set_state("r", "ok", "firing", NOW) is True
    assert await s.set_state("r", "ok", "firing", NOW) is False  # already firing
    assert await s.claim_alert("r", NOW, timedelta(hours=1)) is True
    assert (await s.get_alert_state("r")).last_alerted_at == NOW
    assert await s.set_state("r", "firing", "ok", NOW) is True
    assert await s.set_state("r", "ok", "firing", NOW) is True
    # set_state never clears the alert timestamp (flap damping); only release_alert does.
    assert (await s.get_alert_state("r")).last_alerted_at == NOW
    await s.release_alert("r")
    assert (await s.get_alert_state("r")).last_alerted_at is None


async def test_claim_alert_respects_cooldown_and_release() -> None:
    s = InMemoryHealthStore()
    cooldown = timedelta(hours=1)
    await s.get_alert_state("r")
    assert await s.claim_alert("r", NOW, cooldown) is False  # state ok, not firing
    await s.set_state("r", "ok", "firing", NOW)
    assert await s.claim_alert("r", NOW, cooldown) is True
    assert await s.claim_alert("r", NOW + timedelta(minutes=30), cooldown) is False
    assert await s.claim_alert("r", NOW + timedelta(minutes=61), cooldown) is True
    await s.release_alert("r")
    assert await s.claim_alert("r", NOW + timedelta(minutes=62), cooldown) is True


REJECTED_CODES = ("131026", "131047", "131049")


async def test_count_stuck_outbound_respects_age_and_golive_window() -> None:
    s = InMemoryHealthStore()
    s.add_outbound("queued", created_at=NOW - timedelta(hours=10))  # too young to be stuck
    s.add_outbound("processing", created_at=NOW - timedelta(hours=25))  # stuck > 24h
    older_than = NOW - timedelta(hours=24)
    assert await s.count_stuck_outbound(older_than, NOW - timedelta(days=30)) == 1
    # a golive floor newer than the old row excludes it (pre-golive rows never alert)
    assert await s.count_stuck_outbound(older_than, NOW - timedelta(hours=24, minutes=30)) == 0


async def test_count_stuck_outbound_ignores_terminal_rows() -> None:
    s = InMemoryHealthStore()
    s.add_outbound("sent", created_at=NOW - timedelta(hours=25))
    s.add_outbound("failed", created_at=NOW - timedelta(hours=25))
    assert await s.count_stuck_outbound(NOW - timedelta(hours=24), NOW - timedelta(days=30)) == 0


async def test_count_outbound_failures_window_and_knob() -> None:
    s = InMemoryHealthStore()
    s.outbound_failures = 2  # baseline knob still supported
    s.add_outbound(
        "failed", created_at=NOW, updated_at=NOW - timedelta(hours=1), last_error_code="500"
    )
    assert await s.count_outbound_failures(NOW - timedelta(hours=24)) == 3
    assert await s.count_outbound_failures(NOW - timedelta(minutes=30)) == 2  # row outside window


async def test_count_never_sent_expired_in_window() -> None:
    s = InMemoryHealthStore()
    s.add_outbound(
        "failed",
        created_at=NOW,
        updated_at=NOW - timedelta(hours=1),
        last_error_code="never_sent_expired",
    )
    s.add_outbound(
        "failed", created_at=NOW, updated_at=NOW - timedelta(hours=1), last_error_code="500"
    )  # an ordinary failure, not never-sent
    assert await s.count_never_sent_expired(NOW - timedelta(hours=24)) == 1
    assert await s.count_never_sent_expired(NOW - timedelta(minutes=30)) == 0  # outside the window


async def test_ensure_rejected_cursor_seeds_past_existing_rows_and_is_idempotent() -> None:
    s = InMemoryHealthStore()
    s.add_outbound(
        "undeliverable",
        created_at=NOW - timedelta(hours=2),
        updated_at=NOW - timedelta(hours=1),
        last_error_code="131026",
    )
    first = await s.ensure_rejected_cursor(REJECTED_KEY, NOW - timedelta(days=1))
    assert first == NOW - timedelta(hours=1)  # seeded to the newest existing row, never alerts it
    # a later call never moves an already-initialised cursor, even as new rows arrive
    s.add_outbound("undeliverable", created_at=NOW, updated_at=NOW, last_error_code="131047")
    assert await s.ensure_rejected_cursor(REJECTED_KEY, NOW - timedelta(days=1)) == (
        NOW - timedelta(hours=1)
    )


async def test_ensure_rejected_cursor_uses_default_when_no_rows() -> None:
    s = InMemoryHealthStore()
    assert await s.ensure_rejected_cursor(REJECTED_KEY, NOW) == NOW


async def test_peek_rejected_counts_only_rejected_codes_and_reports_max() -> None:
    s = InMemoryHealthStore()
    cursor = await s.ensure_rejected_cursor(REJECTED_KEY, NOW - timedelta(hours=1))
    s.add_outbound(
        "undeliverable",
        created_at=NOW,
        updated_at=NOW - timedelta(minutes=30),
        last_error_code="131026",
    )
    s.add_outbound(
        "failed",
        created_at=NOW,
        updated_at=NOW - timedelta(minutes=10),
        last_error_code="transport_error",
    )  # retryable -> excluded
    s.add_outbound(
        "failed", created_at=NOW, updated_at=NOW, last_error_code="never_sent_expired"
    )  # excluded (not a rejected code)
    assert await s.peek_rejected(cursor, REJECTED_CODES) == (1, NOW - timedelta(minutes=30))


async def test_peek_rejected_includes_async_delivery_failed_rows() -> None:
    # Finding 4: Meta accepted then asynchronously rejected via the delivery-status webhook -
    # state stays e.g. 'template_sent' but delivery_status='failed' with a non-retryable code.
    s = InMemoryHealthStore()
    cursor = await s.ensure_rejected_cursor(REJECTED_KEY, NOW - timedelta(hours=1))
    s.add_outbound(
        "template_sent",
        created_at=NOW - timedelta(hours=2),
        updated_at=NOW - timedelta(minutes=20),
        delivery_status="failed",
        last_error_code="131026",
    )
    # a delivery_status='failed' with a RETRYABLE code is not an immediate rejection
    s.add_outbound(
        "template_sent",
        created_at=NOW - timedelta(hours=2),
        updated_at=NOW - timedelta(minutes=5),
        delivery_status="failed",
        last_error_code="transport_error",
    )
    assert await s.peek_rejected(cursor, REJECTED_CODES) == (1, NOW - timedelta(minutes=20))


async def test_peek_rejected_does_not_advance_the_cursor() -> None:
    s = InMemoryHealthStore()
    cursor = await s.ensure_rejected_cursor(REJECTED_KEY, NOW - timedelta(hours=1))
    s.add_outbound(
        "undeliverable",
        created_at=NOW,
        updated_at=NOW - timedelta(minutes=5),
        last_error_code="131026",
    )
    first = await s.peek_rejected(cursor, REJECTED_CODES)
    second = await s.peek_rejected(cursor, REJECTED_CODES)  # cursor unmoved -> same answer
    assert first == second == (1, NOW - timedelta(minutes=5))


async def test_peek_rejected_watermark_is_strict() -> None:
    s = InMemoryHealthStore()
    cursor = NOW - timedelta(hours=1)
    # a row whose updated_at EQUALS the cursor is not counted (not duplicated)
    s.add_outbound("undeliverable", created_at=cursor, updated_at=cursor, last_error_code="131026")
    assert await s.peek_rejected(cursor, REJECTED_CODES) == (0, None)
    # a row strictly after the cursor is counted (not missed)
    nxt = cursor + timedelta(microseconds=1)
    s.add_outbound("undeliverable", created_at=cursor, updated_at=nxt, last_error_code="131047")
    assert await s.peek_rejected(cursor, REJECTED_CODES) == (1, nxt)


async def test_commit_rejected_cursor_is_cas_on_old_watermark() -> None:
    s = InMemoryHealthStore()
    old = await s.ensure_rejected_cursor(REJECTED_KEY, NOW - timedelta(hours=1))
    new = NOW
    assert await s.commit_rejected_cursor(REJECTED_KEY, old, new) is True
    # a second commit from the same OLD loses: the watermark already moved to `new`
    assert await s.commit_rejected_cursor(REJECTED_KEY, old, new) is False
    assert await s.ensure_rejected_cursor(REJECTED_KEY, NOW - timedelta(hours=1)) == new


async def test_commit_rejected_cursor_concurrent_exactly_one_wins() -> None:
    s = InMemoryHealthStore()
    old = await s.ensure_rejected_cursor(REJECTED_KEY, NOW - timedelta(hours=1))
    new = NOW
    r1, r2 = await asyncio.gather(
        s.commit_rejected_cursor(REJECTED_KEY, old, new),
        s.commit_rejected_cursor(REJECTED_KEY, old, new),
    )
    assert sorted([r1, r2]) == [False, True]
