from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from app.admin.controls import AdminControls, save_controls
from app.channels.whatsapp_sender import SendResult, WhatsAppSendError
from app.config.crypto import VaultError
from app.core.case_models import CaseUrgency, SupportCase
from app.deps import get_container, reset_container
from app.jobs import case_reminders
from app.jobs.case_reminders import run_case_reminders

OWNER = "+919925491610"
CRON_SECRET = "topsecret-1234567"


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
    monkeypatch.setenv("CRON_SECRET", CRON_SECRET)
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
    yield
    reset_container()


def _install(monkeypatch: pytest.MonkeyPatch, ops: FakeOps) -> None:
    monkeypatch.setattr(case_reminders, "send_ops_alert", ops)


async def _case(
    conversation_id: int = 1,
    *,
    waited: timedelta | None = timedelta(hours=4, minutes=20),
    urgency: CaseUrgency = "normal",
    last_customer: timedelta = timedelta(hours=1),
) -> SupportCase:
    c = get_container()
    now = datetime.now(UTC)
    case, _ = await c.cases.open_case(conversation_id, "+919999900000", "other", urgency, now)
    case = replace(
        case,
        awaiting_human_since=None if waited is None else now - waited,
        last_customer_msg_at=now - last_customer,
        alert_sent_at=None,
    )
    c.cases._cases[case.id] = case  # type: ignore[attr-defined]
    return case


async def _get(case_id: int) -> SupportCase:
    return get_container().cases._cases[case_id]  # type: ignore[attr-defined,no-any-return]


async def test_normal_case_gets_4h_reminder_once(monkeypatch) -> None:
    ops = FakeOps()
    _install(monkeypatch, ops)
    case = await _case()
    c = get_container()
    out = await run_case_reminders(c)
    again = await run_case_reminders(c)
    assert out == {"sent": 1, "auto_closed": 0, "alerting": "enabled", "intakes_handed_over": 0}
    assert len(ops.calls) == 1 and "(4h)" in ops.calls[0][1] and ops.calls[0][0] == OWNER
    assert (await _get(case.id)).reminder_4h_at is not None
    assert again["sent"] == 0 and len(ops.calls) == 1


async def test_very_overdue_case_sends_only_most_overdue_and_claims_earlier(monkeypatch) -> None:
    ops = FakeOps()
    _install(monkeypatch, ops)
    case = await _case(waited=timedelta(hours=40), urgency="urgent")
    out = await run_case_reminders(get_container())
    stored = await _get(case.id)
    assert out["sent"] == 1 and len(ops.calls) == 1 and "(36h)" in ops.calls[0][1]
    assert stored.reminder_1h_at and stored.reminder_4h_at and stored.reminder_36h_at


async def test_urgent_case_gets_1h_reminder(monkeypatch) -> None:
    ops = FakeOps()
    _install(monkeypatch, ops)
    await _case(waited=timedelta(minutes=70), urgency="urgent")
    await run_case_reminders(get_container())
    assert len(ops.calls) == 1 and "(1h)" in ops.calls[0][1]


async def test_case_not_awaiting_human_sends_nothing(monkeypatch) -> None:
    ops = FakeOps()
    _install(monkeypatch, ops)
    await _case(waited=None)
    out = await run_case_reminders(get_container())
    assert out["sent"] == 0 and ops.calls == []


@pytest.mark.parametrize("raises", [False, True])
async def test_send_failure_releases_claims_so_next_run_retries(monkeypatch, raises) -> None:
    case = await _case(waited=timedelta(hours=40))
    _install(monkeypatch, FakeOps(ok=False, raises=raises))
    c = get_container()
    out = await run_case_reminders(c)
    stored = await _get(case.id)
    assert out["sent"] == 0
    assert stored.reminder_4h_at is None and stored.reminder_36h_at is None
    good = FakeOps()
    _install(monkeypatch, good)
    assert (await run_case_reminders(c))["sent"] == 1 and "(36h)" in good.calls[0][1]


async def test_abandoned_case_is_auto_closed_without_message(monkeypatch) -> None:
    ops = FakeOps()
    _install(monkeypatch, ops)
    case = await _case(waited=timedelta(hours=40), last_customer=timedelta(days=8))
    out = await run_case_reminders(get_container())
    stored = await _get(case.id)
    assert out == {"sent": 0, "auto_closed": 1, "alerting": "enabled", "intakes_handed_over": 0}
    assert stored.status == "resolved" and stored.resolved_by == "auto" and ops.calls == []


async def test_no_owner_number_disables_alerting_but_still_auto_closes(monkeypatch) -> None:
    ops = FakeOps()
    _install(monkeypatch, ops)
    c = get_container()
    await save_controls(c.config, AdminControls(send_mode="live", owner_alert_number=""))
    await _case(1, waited=timedelta(hours=5))
    old = await _case(2, waited=timedelta(hours=40), last_customer=timedelta(days=9))
    out = await run_case_reminders(c)
    assert out == {"sent": 0, "auto_closed": 1, "alerting": "disabled", "intakes_handed_over": 0}
    assert ops.calls == [] and (await _get(old.id)).resolved_by == "auto"


async def test_vault_error_disables_alerting_but_still_auto_closes(monkeypatch) -> None:
    ops = FakeOps()
    _install(monkeypatch, ops)

    async def corrupt(config):
        raise VaultError("corrupt")

    monkeypatch.setattr(case_reminders, "load_whatsapp_config", corrupt)
    old = await _case(waited=timedelta(hours=5), last_customer=timedelta(days=9))
    out = await run_case_reminders(get_container())
    assert out["alerting"] == "disabled" and out["auto_closed"] == 1 and ops.calls == []
    assert (await _get(old.id)).status == "resolved"


async def test_reminder_does_not_depend_on_alert_sent_at(monkeypatch) -> None:
    ops = FakeOps()
    _install(monkeypatch, ops)
    case = await _case()
    assert (await _get(case.id)).alert_sent_at is None
    assert (await run_case_reminders(get_container()))["sent"] == 1


async def test_one_case_failure_does_not_stop_the_others(monkeypatch, caplog) -> None:
    ops = FakeOps()
    _install(monkeypatch, ops)
    first = await _case(1)
    second = await _case(2)
    c = get_container()
    real_claim = c.cases.claim_notification

    async def flaky(case_id, kind, now):
        if case_id == first.id:
            raise RuntimeError("secret-detail-do-not-log")
        return await real_claim(case_id, kind, now)

    monkeypatch.setattr(c.cases, "claim_notification", flaky)
    with caplog.at_level("WARNING", logger="app.jobs.case_reminders"):
        out = await run_case_reminders(c)
    text = " ".join(r.getMessage() + str(r.exc_info) for r in caplog.records)
    assert out["sent"] == 1 and len(ops.calls) == 1
    assert (await _get(second.id)).reminder_4h_at is not None
    assert "RuntimeError" in text and "secret-detail-do-not-log" not in text


async def test_cron_endpoint_round_trip(monkeypatch) -> None:
    import httpx

    from app.main import app as fastapi_app

    ops = FakeOps()
    _install(monkeypatch, ops)
    await _case()
    transport = httpx.ASGITransport(app=fastapi_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post(
            "/internal/jobs/case_reminders", headers={"X-Cron-Secret": CRON_SECRET}
        )
    assert resp.status_code == 200
    assert resp.json() == {
        "job": "case_reminders",
        "result": {"sent": 1, "auto_closed": 0, "alerting": "enabled", "intakes_handed_over": 0},
    }


async def test_claim_failure_on_later_kind_releases_earlier_claims(monkeypatch) -> None:
    _install(monkeypatch, FakeOps())
    case = await _case(waited=timedelta(hours=40), urgency="urgent")
    c = get_container()
    real_claim = c.cases.claim_notification

    async def flaky(case_id, kind, now):
        if kind == "4h":
            raise RuntimeError("boom")
        return await real_claim(case_id, kind, now)

    monkeypatch.setattr(c.cases, "claim_notification", flaky)
    out = await run_case_reminders(c)
    stored = await _get(case.id)
    assert out["sent"] == 0
    assert stored.reminder_1h_at is None and stored.reminder_4h_at is None


async def test_unexpected_send_exception_releases_all_claims(monkeypatch) -> None:
    case = await _case(waited=timedelta(hours=40), urgency="urgent")

    async def bad_send(http, cfg, to, text, timeout=10.0):
        raise ValueError("unexpected")

    monkeypatch.setattr(case_reminders, "send_ops_alert", bad_send)
    out = await run_case_reminders(get_container())
    stored = await _get(case.id)
    assert out["sent"] == 0
    assert stored.reminder_1h_at is None
    assert stored.reminder_4h_at is None
    assert stored.reminder_36h_at is None


async def test_release_failure_does_not_strand_other_kinds(monkeypatch) -> None:
    _install(monkeypatch, FakeOps(ok=False))
    case = await _case(waited=timedelta(hours=40), urgency="urgent")
    c = get_container()
    real_release = c.cases.release_notification

    async def flaky_release(case_id, kind):
        if kind == "1h":
            raise RuntimeError("boom")
        await real_release(case_id, kind)

    monkeypatch.setattr(c.cases, "release_notification", flaky_release)
    await run_case_reminders(c)
    stored = await _get(case.id)
    assert stored.reminder_4h_at is None and stored.reminder_36h_at is None


async def test_urgent_send_failure_releases_every_kind(monkeypatch) -> None:
    _install(monkeypatch, FakeOps(ok=False))
    case = await _case(waited=timedelta(hours=40), urgency="urgent")
    await run_case_reminders(get_container())
    stored = await _get(case.id)
    assert stored.reminder_1h_at is None
    assert stored.reminder_4h_at is None
    assert stored.reminder_36h_at is None


async def test_auto_close_wins_over_not_awaiting(monkeypatch) -> None:
    ops = FakeOps()
    _install(monkeypatch, ops)
    case = await _case(waited=None, last_customer=timedelta(days=8))
    out = await run_case_reminders(get_container())
    assert out["auto_closed"] == 1 and (await _get(case.id)).resolved_by == "auto"


async def test_auto_close_boundary(monkeypatch) -> None:
    _install(monkeypatch, FakeOps())
    exact = await _case(1, waited=None, last_customer=timedelta(days=7, seconds=5))
    under = await _case(2, waited=None, last_customer=timedelta(days=6, hours=23))
    out = await run_case_reminders(get_container())
    assert out["auto_closed"] == 1
    assert (await _get(exact.id)).status == "resolved"
    assert (await _get(under.id)).status == "open"


@pytest.mark.parametrize(
    ("waited", "urgency", "expected"),
    [
        (timedelta(hours=4, minutes=5), "urgent", "(4h)"),
        (timedelta(hours=37), "urgent", "(36h)"),
        (timedelta(hours=1, minutes=20), "normal", None),
    ],
)
async def test_tiers(monkeypatch, waited, urgency, expected) -> None:
    ops = FakeOps()
    _install(monkeypatch, ops)
    await _case(waited=waited, urgency=urgency)
    await run_case_reminders(get_container())
    if expected is None:
        assert ops.calls == []
    else:
        assert len(ops.calls) == 1 and expected in ops.calls[0][1]


async def test_disabled_alerting_leaves_reminder_flags_untouched(monkeypatch) -> None:
    _install(monkeypatch, FakeOps())
    c = get_container()
    await save_controls(c.config, AdminControls(send_mode="live", owner_alert_number=""))
    case = await _case(waited=timedelta(hours=40), urgency="urgent")
    await run_case_reminders(c)
    stored = await _get(case.id)
    assert stored.reminder_1h_at is None
    assert stored.reminder_4h_at is None
    assert stored.reminder_36h_at is None
