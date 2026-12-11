from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from app.admin.controls import AdminControls, save_controls
from app.channels.copy import copy_for
from app.channels.whatsapp_sender import SendResult
from app.deps import get_container, reset_container
from app.jobs import intake_stall
from app.jobs.case_reminders import run_case_reminders

OWNER = "+919925491610"
PHONE = "+919999900000"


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
    await save_controls(c.config, AdminControls(send_mode="live", owner_alert_number=OWNER))
    yield
    reset_container()


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[tuple[str, str]]]:
    out: dict[str, list[tuple[str, str]]] = {"text": [], "ops": []}

    async def fake_text(http, cfg, to, body, timeout=20.0) -> SendResult:
        out["text"].append((to, body))
        return SendResult(ok=True, status_code=200, wamid="w.t", error=None)

    async def fake_ops(http, cfg, to, text, timeout=10.0) -> SendResult:
        out["ops"].append((to, text))
        return SendResult(ok=True, status_code=200, wamid="w.o", error=None)

    monkeypatch.setattr(intake_stall, "send_text", fake_text)
    monkeypatch.setattr(intake_stall, "send_ops_alert", fake_ops)
    return out


async def _stalled_intake(hours: float = 7, product: str | None = "kurta") -> int:
    c = get_container()
    cid = await c.conversations.get_or_create(PHONE)
    now = datetime.now(UTC)
    intake, _ = await c.intakes.start(cid, PHONE, "damaged", False, "g1", "tavas1001",
                                      now - timedelta(hours=hours))
    await c.intakes.save_progress(replace(intake, product_text=product, photo_count=1))
    return intake.id


async def test_stalled_intake_is_handed_over_with_ack_and_evidence_alert(sent) -> None:
    intake_id = await _stalled_intake()
    c = get_container()
    out = await run_case_reminders(c)
    assert out["intakes_handed_over"] == 1
    intake = await c.intakes.get(intake_id)
    assert intake is not None
    assert (intake.status, intake.handed_over_reason) == ("handed_over", "stalled")
    case = await c.cases.get_open(intake.conversation_id)
    assert case is not None and case.category == "damaged" and intake.case_id == case.id
    assert sent["text"] == [(PHONE, copy_for("case_opened", "en"))]
    assert len(sent["ops"]) == 1
    assert "Photo: received (1). Video: missing." in sent["ops"][0][1]
    assert "customer stopped replying" in sent["ops"][0][1]
    again = await run_case_reminders(c)
    assert again["intakes_handed_over"] == 0 and len(sent["ops"]) == 1


async def test_recent_intake_is_left_collecting(sent) -> None:
    intake_id = await _stalled_intake(hours=5)
    out = await run_case_reminders(get_container())
    assert out["intakes_handed_over"] == 0
    intake = await get_container().intakes.get(intake_id)
    assert intake is not None and intake.status == "collecting"


async def test_shadow_mode_opens_the_case_and_alerts_but_does_not_text_the_customer(
    sent,
) -> None:
    await save_controls(
        get_container().config, AdminControls(send_mode="shadow", owner_alert_number=OWNER)
    )
    await _stalled_intake()
    await run_case_reminders(get_container())
    assert sent["text"] == []
    assert len(sent["ops"]) == 1


async def test_case_store_failure_releases_the_claim_for_the_next_run(
    sent, monkeypatch: pytest.MonkeyPatch
) -> None:
    intake_id = await _stalled_intake()
    c = get_container()

    async def failing_open(*a: object, **k: object):
        raise RuntimeError("db down")

    monkeypatch.setattr(c.cases, "open_case", failing_open)
    out = await run_case_reminders(c)
    assert out["intakes_handed_over"] == 0
    intake = await c.intakes.get(intake_id)
    assert intake is not None and intake.status == "collecting"
    assert sent["text"] == [] and sent["ops"] == []


async def test_one_failing_intake_does_not_block_the_others(
    sent, monkeypatch: pytest.MonkeyPatch, caplog
) -> None:
    c = get_container()
    first = await _stalled_intake()
    other_cid = await c.conversations.get_or_create("+919999900001")
    second, _ = await c.intakes.start(other_cid, "+919999900001", "wrong_item", False, None,
                                      None, datetime.now(UTC) - timedelta(hours=8))
    real = c.intakes.mark_handed_over

    async def flaky(intake_id, reason):
        if intake_id == first:
            raise RuntimeError("secret-detail-do-not-log")
        return await real(intake_id, reason)

    monkeypatch.setattr(c.intakes, "mark_handed_over", flaky)
    with caplog.at_level("WARNING", logger="app.jobs.intake_stall"):
        out = await run_case_reminders(c)
    assert out["intakes_handed_over"] == 1
    assert (await c.intakes.get(second.id)).status == "handed_over"  # type: ignore[union-attr]
    text = " ".join(r.getMessage() for r in caplog.records)
    assert "RuntimeError" in text and "secret-detail-do-not-log" not in text


async def test_missing_table_skips_the_pass(sent, monkeypatch: pytest.MonkeyPatch) -> None:
    async def boom(cutoff):
        raise RuntimeError("relation complaint_intakes does not exist")

    monkeypatch.setattr(get_container().intakes, "list_stalled", boom)
    out = await run_case_reminders(get_container())
    assert out["intakes_handed_over"] == 0
