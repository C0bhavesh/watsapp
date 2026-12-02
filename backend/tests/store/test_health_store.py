from datetime import UTC, datetime, timedelta

from app.store.health import InMemoryHealthStore

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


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
