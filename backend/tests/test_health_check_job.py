from datetime import UTC, datetime, timedelta

import pytest

from app.admin.controls import AdminControls, save_controls
from app.channels.whatsapp_sender import SendResult, WhatsAppSendError
from app.config.crypto import VaultError
from app.core.health_rules import RULE_JOB, RULE_OUTBOUND, alert_text, evaluate_rules
from app.deps import get_container, reset_container
from app.jobs import health_check
from app.jobs.health_check import run_health_check

OWNER = "+919925491610"


class FakeOps:
    def __init__(self, ok: bool = True, raises: bool = False) -> None:
        self.calls: list[tuple[str, str]] = []
        self.ok = ok
        self.raises = raises

    async def __call__(self, http, cfg, to, text, timeout=10.0) -> SendResult:
        self.calls.append((to, text))
        if self.raises:
            raise WhatsAppSendError("down")
        return SendResult(ok=self.ok, status_code=200 if self.ok else 400, wamid="w", error=None)


@pytest.fixture(autouse=True)
async def _fresh(master_key: str, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("APP_MASTER_KEY", master_key)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    reset_container()
    c = get_container()
    await c.config.set_secret("whatsapp:access_token", "tok")
    await c.config.set_secret("whatsapp:app_secret", "sec")
    await c.config.set_secret("whatsapp:verify_token", "ver")
    await c.config.set_plain("whatsapp:phone_number_id", "1")
    await c.config.set_plain("whatsapp:waba_id", "2")
    await c.config.set_plain("whatsapp:api_version", "v23.0")
    await save_controls(c.config, AdminControls(send_mode="off", owner_alert_number=OWNER))
    c.health.job_last_success = datetime.now(UTC)  # type: ignore[attr-defined]
    yield
    reset_container()


def _install(monkeypatch: pytest.MonkeyPatch, ops: FakeOps) -> None:
    monkeypatch.setattr(health_check, "send_ops_alert", ops)


async def test_healthy_system_sends_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    ops = FakeOps()
    _install(monkeypatch, ops)
    out = await run_health_check(get_container())
    assert out["firing"] == [] and out["messages_sent"] == 0 and ops.calls == []


async def test_firing_rule_alerts_once_and_is_sent_even_when_send_mode_off(monkeypatch) -> None:
    ops = FakeOps()
    _install(monkeypatch, ops)
    c = get_container()
    c.health.stuck_outbound = 2  # type: ignore[attr-defined]
    c.health.job_last_success = datetime.now(UTC)  # type: ignore[attr-defined]
    first = await run_health_check(c)
    second = await run_health_check(c)
    assert RULE_OUTBOUND in first["firing"] and first["messages_sent"] == 1
    assert second["messages_sent"] == 0  # cooldown
    assert ops.calls[0][0] == OWNER


async def test_failed_send_is_retried_next_run(monkeypatch) -> None:
    c = get_container()
    c.health.stuck_outbound = 1  # type: ignore[attr-defined]
    bad = FakeOps(raises=True)
    _install(monkeypatch, bad)
    r1 = await run_health_check(c)
    assert r1["messages_sent"] == 0
    good = FakeOps()
    _install(monkeypatch, good)
    r2 = await run_health_check(c)
    assert r2["messages_sent"] == 1


async def test_all_clear_sent_once_when_rule_resolves(monkeypatch, clock) -> None:
    # A resolve inside the alert cooldown is HELD, so the all-clear is sent on the first resolved
    # tick at/after the cooldown. The digest cooldown is now 24h (noise fix 2026-12-10).
    ops = FakeOps()
    _install(monkeypatch, ops)
    c = get_container()
    await _tick(c, clock, firing=True)
    sent = await _tick(c, clock, firing=False, minutes=24 * 60 + 1)
    again = await _tick(c, clock, firing=False)
    assert sent == 1 and "All clear" in ops.calls[-1][1]
    assert again == 0


async def test_alerting_disabled_without_owner_number(monkeypatch) -> None:
    ops = FakeOps()
    _install(monkeypatch, ops)
    c = get_container()
    await save_controls(c.config, AdminControls(send_mode="live", owner_alert_number=""))
    c.health.stuck_outbound = 3  # type: ignore[attr-defined]
    out = await run_health_check(c)
    assert out["alerting"] == "disabled" and ops.calls == []


async def test_old_events_are_purged(monkeypatch) -> None:
    _install(monkeypatch, FakeOps())
    c = get_container()
    old = datetime.now(UTC) - timedelta(days=20)
    await c.health.add_event("db_error", "error", "old", created_at=old)
    out = await run_health_check(c)
    assert out["purged"] == 1


async def test_registered_in_jobs_router() -> None:
    from app.jobs.router import JOBS

    assert JOBS["health_check"] is run_health_check


async def test_not_ok_send_result_releases_claim_so_next_run_retries(monkeypatch) -> None:
    c = get_container()
    c.health.stuck_outbound = 1  # type: ignore[attr-defined]
    rejected = FakeOps(ok=False)
    _install(monkeypatch, rejected)
    r1 = await run_health_check(c)
    assert r1["messages_sent"] == 0 and len(rejected.calls) == 1
    good = FakeOps()
    _install(monkeypatch, good)
    r2 = await run_health_check(c)
    assert r2["messages_sent"] == 1 and len(good.calls) == 1


async def test_unknown_rule_causes_no_state_change_and_no_send(monkeypatch) -> None:
    ops = FakeOps()
    _install(monkeypatch, ops)
    c = get_container()
    await c.health.get_alert_state(RULE_JOB)
    await c.health.set_state(RULE_JOB, "ok", "firing", datetime.now(UTC))
    c.health.job_unavailable = True  # type: ignore[attr-defined]
    out = await run_health_check(c)
    assert RULE_JOB in out["unknown"]
    assert (await c.health.get_alert_state(RULE_JOB)).state == "firing"
    assert ops.calls == [] and out["messages_sent"] == 0


async def test_alerting_disabled_when_whatsapp_config_missing(monkeypatch) -> None:
    ops = FakeOps()
    _install(monkeypatch, ops)
    c = get_container()
    await c.config.set_plain("whatsapp:phone_number_id", "")
    c.health.stuck_outbound = 3  # type: ignore[attr-defined]
    out = await run_health_check(c)
    assert out["alerting"] == "disabled" and ops.calls == []


async def test_alerting_disabled_when_vault_error_loading_config(monkeypatch) -> None:
    ops = FakeOps()
    _install(monkeypatch, ops)

    async def corrupt(config):
        raise VaultError("corrupt")

    monkeypatch.setattr(health_check, "load_whatsapp_config", corrupt)
    c = get_container()
    c.health.stuck_outbound = 3  # type: ignore[attr-defined]
    out = await run_health_check(c)
    assert out["alerting"] == "disabled" and ops.calls == []


async def test_purge_keeps_recent_event_and_removes_old_one(monkeypatch) -> None:
    _install(monkeypatch, FakeOps())
    c = get_container()
    now = datetime.now(UTC)
    await c.health.add_event("db_error", "error", "recent", created_at=now - timedelta(days=1))
    await c.health.add_event("db_error", "error", "old", created_at=now - timedelta(days=20))
    out = await run_health_check(c)
    assert out["purged"] == 1
    assert [e[2] for e in c.health._events] == ["recent"]  # type: ignore[attr-defined]


async def test_first_alert_goes_to_owner_with_the_firing_result_text(monkeypatch) -> None:
    ops = FakeOps()
    _install(monkeypatch, ops)
    c = get_container()
    c.health.stuck_outbound = 2  # type: ignore[attr-defined]
    now = datetime.now(UTC)
    golive = await c.health.ensure_golive(now)
    firing = {r.key: r for r in await evaluate_rules(c.health, now, golive)}[RULE_OUTBOUND]
    await run_health_check(c)
    assert ops.calls == [(OWNER, alert_text(firing))]


class _Clock:
    """Controllable replacement for the `datetime` name inside app.jobs.health_check."""

    def __init__(self, start: datetime) -> None:
        self.t = start

    def now(self, tz: object = None) -> datetime:
        return self.t


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    clk = _Clock(datetime(2026, 12, 1, 12, 0, tzinfo=UTC))

    class _DT:
        @staticmethod
        def now(tz: object = None) -> datetime:
            return clk.now(tz)

    monkeypatch.setattr(health_check, "datetime", _DT)
    return clk


async def _tick(c, clk: _Clock, *, firing: bool, minutes: int = 5) -> int:
    clk.t += timedelta(minutes=minutes)
    c.health.stuck_outbound = 1 if firing else 0
    c.health.job_last_success = clk.t
    out = await run_health_check(c)
    return int(out["messages_sent"])


async def test_flap_within_cooldown_sends_one_alert_and_no_all_clear(monkeypatch, clock) -> None:
    ops = FakeOps()
    _install(monkeypatch, ops)
    c = get_container()
    sent = [
        await _tick(c, clock, firing=True),
        await _tick(c, clock, firing=False),
        await _tick(c, clock, firing=True),
    ]
    assert sent == [1, 0, 0]
    assert len(ops.calls) == 1 and "All clear" not in ops.calls[0][1]
    assert (await c.health.get_alert_state(RULE_OUTBOUND)).state == "firing"


async def test_resolve_within_cooldown_is_held_then_all_clear_after_cooldown(
    monkeypatch, clock
) -> None:
    ops = FakeOps()
    _install(monkeypatch, ops)
    c = get_container()
    assert await _tick(c, clock, firing=True) == 1
    assert await _tick(c, clock, firing=False, minutes=60) == 0  # held (well inside 24h)
    assert (await c.health.get_alert_state(RULE_OUTBOUND)).state == "firing"
    assert await _tick(c, clock, firing=False, minutes=24 * 60) == 1  # >= 24h since the alert
    assert "All clear" in ops.calls[-1][1]
    assert (await c.health.get_alert_state(RULE_OUTBOUND)).state == "ok"
    assert await _tick(c, clock, firing=False) == 0


async def test_resolve_when_owner_was_never_alerted_is_silent(monkeypatch, clock) -> None:
    ops = FakeOps()
    _install(monkeypatch, ops)
    c = get_container()
    await c.health.get_alert_state(RULE_OUTBOUND)
    await c.health.set_state(RULE_OUTBOUND, "ok", "firing", clock.t)  # firing, never alerted
    assert await _tick(c, clock, firing=False) == 0
    assert ops.calls == []
    assert (await c.health.get_alert_state(RULE_OUTBOUND)).state == "ok"


async def test_failed_alert_then_resolve_sends_nothing(monkeypatch, clock) -> None:
    c = get_container()
    _install(monkeypatch, FakeOps(raises=True))
    assert await _tick(c, clock, firing=True) == 0  # send failed -> claim released
    ops = FakeOps()
    _install(monkeypatch, ops)
    assert await _tick(c, clock, firing=False) == 0
    assert ops.calls == []


async def test_flap_storm_over_twelve_ticks_sends_at_most_two(monkeypatch, clock) -> None:
    ops = FakeOps()
    _install(monkeypatch, ops)
    c = get_container()
    total = 0
    for i in range(12):
        total += await _tick(c, clock, firing=(i % 2 == 0))
    assert total <= 2


async def test_one_rule_raising_does_not_block_the_others(monkeypatch) -> None:
    ops = FakeOps()
    _install(monkeypatch, ops)
    c = get_container()
    c.health.stuck_outbound = 1  # type: ignore[attr-defined]
    c.health.job_last_success = datetime.now(UTC) - timedelta(hours=2)  # type: ignore[attr-defined]
    await c.health.ensure_golive(datetime.now(UTC) - timedelta(hours=3))
    real_claim = c.health.claim_alert

    async def flaky_claim(rule_key, now, cooldown):
        if rule_key == RULE_OUTBOUND:
            raise RuntimeError("secret-detail-do-not-log")
        return await real_claim(rule_key, now, cooldown)

    monkeypatch.setattr(c.health, "claim_alert", flaky_claim)
    out = await run_health_check(c)
    assert RULE_OUTBOUND in out["firing"] and RULE_JOB in out["firing"]
    assert out["messages_sent"] == 1 and len(ops.calls) == 1
    assert "Scheduled delivery job" in ops.calls[0][1]


async def test_rule_failure_logs_type_name_only(monkeypatch, caplog) -> None:
    _install(monkeypatch, FakeOps())
    c = get_container()
    c.health.stuck_outbound = 1  # type: ignore[attr-defined]

    async def boom(rule_key, now, cooldown):
        raise RuntimeError("secret-detail-do-not-log")

    monkeypatch.setattr(c.health, "claim_alert", boom)
    with caplog.at_level("WARNING", logger="app.jobs.health_check"):
        await run_health_check(c)
    text = " ".join(r.getMessage() + str(r.exc_info) for r in caplog.records)
    assert "RuntimeError" in text and "secret-detail-do-not-log" not in text


# --- Outbound alert-noise fix (owner decision 2026-12-10) ----------------------------------------


async def test_slow_row_under_24h_gives_no_alert(monkeypatch, clock) -> None:
    ops = FakeOps()
    _install(monkeypatch, ops)
    c = get_container()
    await c.health.ensure_golive(clock.t - timedelta(days=30))
    c.health.add_outbound("queued", created_at=clock.t - timedelta(hours=10))  # type: ignore[attr-defined]
    out = await run_health_check(c)
    assert out["messages_sent"] == 0 and ops.calls == []


async def test_stuck_over_24h_digests_once_and_not_again_within_24h(monkeypatch, clock) -> None:
    ops = FakeOps()
    _install(monkeypatch, ops)
    c = get_container()
    await c.health.ensure_golive(clock.t - timedelta(days=30))
    c.health.add_outbound("processing", created_at=clock.t - timedelta(hours=25))  # type: ignore[attr-defined]
    assert (await run_health_check(c))["messages_sent"] == 1
    assert "stuck over 24 hours" in ops.calls[-1][1]
    clock.t += timedelta(hours=23)
    assert (await run_health_check(c))["messages_sent"] == 0  # inside the 24h digest cooldown
    clock.t += timedelta(hours=2)  # now > 24h since the digest alert
    assert (await run_health_check(c))["messages_sent"] == 1


def _rejected_calls(ops: FakeOps) -> list[str]:
    """The rejected-rule alerts only (ignoring any digest/burst text in the same run)."""
    return [text for _to, text in ops.calls if "rejected by Meta" in text]


async def test_first_tick_seeds_silently_then_new_rejection_alerts_once(monkeypatch, clock) -> None:
    # Finding 6: on the very first tick the rejected cursor is SEEDED past any historical
    # rejections, so a pre-existing reject never pages the owner; only a rejection that appears
    # afterwards alerts, and exactly once.
    ops = FakeOps()
    _install(monkeypatch, ops)
    c = get_container()
    await c.health.ensure_golive(clock.t - timedelta(days=30))
    c.health.add_outbound(  # type: ignore[attr-defined]  historical rejection, predates monitoring
        "undeliverable",
        created_at=clock.t - timedelta(hours=2),
        updated_at=clock.t - timedelta(hours=1),
        last_error_code="131026",
    )
    await run_health_check(c)
    assert _rejected_calls(ops) == []  # seeded, not alerted
    # a NEW rejection after the cursor was initialised
    c.health.add_outbound(  # type: ignore[attr-defined]
        "undeliverable",
        created_at=clock.t,
        updated_at=clock.t + timedelta(minutes=1),
        last_error_code="131047",
    )
    clock.t += timedelta(minutes=5)
    await run_health_check(c)
    assert len(_rejected_calls(ops)) == 1
    clock.t += timedelta(minutes=5)
    await run_health_check(c)
    assert len(_rejected_calls(ops)) == 1  # not re-alerted


async def test_rejection_newer_than_app_clock_is_not_double_alerted(monkeypatch, clock) -> None:
    # Finding 2: the watermark must advance to the max updated_at actually counted, not to the
    # app's tick-start clock. A rejection whose DB updated_at is AHEAD of the app clock (skew /
    # written mid-tick) must still alert exactly once.
    ops = FakeOps()
    _install(monkeypatch, ops)
    c = get_container()
    await c.health.ensure_golive(clock.t - timedelta(days=30))
    await run_health_check(c)  # seed with no rows
    c.health.add_outbound(  # type: ignore[attr-defined]  updated_at 10 min AHEAD of the app clock
        "undeliverable",
        created_at=clock.t,
        updated_at=clock.t + timedelta(minutes=10),
        last_error_code="131026",
    )
    clock.t += timedelta(minutes=5)
    await run_health_check(c)
    clock.t += timedelta(minutes=5)
    await run_health_check(c)
    assert len(_rejected_calls(ops)) == 1


async def test_new_retryable_failure_does_not_alert_immediately(monkeypatch, clock) -> None:
    ops = FakeOps()
    _install(monkeypatch, ops)
    c = get_container()
    await c.health.ensure_golive(clock.t - timedelta(days=30))
    await run_health_check(c)  # seed with no rows
    # a transport error that exhausted retries: terminal 'failed' but NOT a Meta rejection
    c.health.add_outbound(  # type: ignore[attr-defined]
        "failed",
        created_at=clock.t,
        updated_at=clock.t + timedelta(minutes=1),
        last_error_code="transport_error",
    )
    clock.t += timedelta(minutes=5)
    await run_health_check(c)
    assert _rejected_calls(ops) == []


async def test_message_that_completes_before_24h_never_alerts(monkeypatch, clock) -> None:
    ops = FakeOps()
    _install(monkeypatch, ops)
    c = get_container()
    await c.health.ensure_golive(clock.t - timedelta(days=30))
    c.health.add_outbound(  # type: ignore[attr-defined]  queued at 10h, delivered within 24h
        "sent",
        created_at=clock.t - timedelta(hours=10),
        updated_at=clock.t - timedelta(hours=9),
    )
    out = await run_health_check(c)
    assert out["messages_sent"] == 0 and ops.calls == []


async def test_failed_rejected_send_retries_only_the_failed_message(monkeypatch, clock) -> None:
    # Findings 1 + C (at-least-once): the cursor advances only AFTER a successful send, so a send
    # that fails/crashes re-alerts on the next tick - and re-alerts ONLY the message that failed,
    # never the already-committed ones.
    c = get_container()
    await c.health.ensure_golive(clock.t - timedelta(days=30))
    good = FakeOps()
    _install(monkeypatch, good)
    await run_health_check(c)  # seed with no rows
    # M1 rejected and alerted successfully -> cursor committed past M1
    c.health.add_outbound(  # type: ignore[attr-defined]
        "undeliverable",
        created_at=clock.t,
        updated_at=clock.t + timedelta(minutes=1),
        last_error_code="131026",
    )
    clock.t += timedelta(minutes=5)
    await run_health_check(c)
    assert len(_rejected_calls(good)) == 1 and "1 message(s)" in _rejected_calls(good)[-1]
    # M2 rejected, but this tick's send fails -> cursor NOT advanced
    c.health.add_outbound(  # type: ignore[attr-defined]
        "undeliverable",
        created_at=clock.t,
        updated_at=clock.t + timedelta(minutes=1),
        last_error_code="131047",
    )
    clock.t += timedelta(minutes=5)
    bad = FakeOps(raises=True)
    _install(monkeypatch, bad)
    await run_health_check(c)
    # next tick with a working sender: only M2 re-alerts (count 1), M1 is NOT re-included
    clock.t += timedelta(minutes=5)
    retry = FakeOps()
    _install(monkeypatch, retry)
    await run_health_check(c)
    calls = _rejected_calls(retry)
    assert len(calls) == 1 and "1 message(s)" in calls[0]


async def test_async_delivery_failed_rejection_alerts_immediately_and_once(monkeypatch, clock):
    # Finding 4: Meta accepted the message, then the delivery-status webhook stamped it
    # delivery_status='failed' with a non-retryable code while state stays 'template_sent'. It must
    # still alert immediately, once per message, via the same cursor.
    ops = FakeOps()
    _install(monkeypatch, ops)
    c = get_container()
    await c.health.ensure_golive(clock.t - timedelta(days=30))
    await run_health_check(c)  # seed with no rows
    c.health.add_outbound(  # type: ignore[attr-defined]
        "template_sent",
        created_at=clock.t,
        updated_at=clock.t + timedelta(minutes=1),
        delivery_status="failed",
        last_error_code="131026",
    )
    clock.t += timedelta(minutes=5)
    await run_health_check(c)
    assert len(_rejected_calls(ops)) == 1
    clock.t += timedelta(minutes=5)
    await run_health_check(c)
    assert len(_rejected_calls(ops)) == 1  # once per message


async def test_digest_reports_never_sent_expired_count(monkeypatch, clock) -> None:
    # Finding 5: never_sent_expired messages are summarised in the DAILY digest (not an immediate
    # alert) and the digest fires when that count alone is > 0.
    ops = FakeOps()
    _install(monkeypatch, ops)
    c = get_container()
    await c.health.ensure_golive(clock.t - timedelta(days=30))
    c.health.add_outbound(  # type: ignore[attr-defined]
        "failed",
        created_at=clock.t - timedelta(hours=2),
        updated_at=clock.t - timedelta(hours=1),
        last_error_code="never_sent_expired",
    )
    assert (await run_health_check(c))["messages_sent"] == 1
    assert "never sent in the last 24 hours" in ops.calls[-1][1]
