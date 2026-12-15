from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from app.admin.controls import AdminControls, load_controls, save_controls
from app.channels.copy import copy_for
from app.channels.whatsapp_config import load_whatsapp_config
from app.channels.whatsapp_sender import SendResult
from app.core.case_alerts import _HANDOVER_LABEL
from app.core.intake_flow import STALL_AFTER
from app.deps import get_container, reset_container
from app.jobs import intake_stall
from app.jobs.case_reminders import run_case_reminders

OWNER = "+919925491610"
PHONE = "+919999900000"


async def _run_pass(c, now: datetime | None = None) -> int:
    controls = await load_controls(c.config)
    cfg = await load_whatsapp_config(c.config)
    return await intake_stall.run_intake_stall_pass(c, controls, cfg, now or datetime.now(UTC))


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
    intake, _ = await c.intakes.start(
        cid, PHONE, "damaged", False, "g1", "tavas1001", now - timedelta(hours=hours)
    )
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
    intake_id = await _stalled_intake()
    c = get_container()
    await run_case_reminders(c)
    assert sent["text"] == []
    assert len(sent["ops"]) == 1
    intake = await c.intakes.get(intake_id)
    assert intake is not None and intake.status == "handed_over"
    case = await c.cases.get_open(intake.conversation_id)
    assert case is not None and intake.case_id == case.id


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
    second, _ = await c.intakes.start(
        other_cid,
        "+919999900001",
        "wrong_item",
        False,
        None,
        None,
        datetime.now(UTC) - timedelta(hours=8),
    )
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


async def test_existing_open_case_is_only_linked_not_re_acked(sent) -> None:
    c = get_container()
    intake_id = await _stalled_intake()
    intake = await c.intakes.get(intake_id)
    assert intake is not None
    now = datetime.now(UTC)
    case, _ = await c.cases.open_case(intake.conversation_id, PHONE, "refund", "normal", now)
    armed = now - timedelta(hours=10)
    case = replace(
        case,
        awaiting_human_since=armed,
        last_customer_msg_at=armed,
        last_ack_at=armed,
        alert_sent_at=armed,
    )
    c.cases._cases[case.id] = case  # type: ignore[attr-defined]
    handed = await _run_pass(c, now)
    assert handed == 1
    linked = await c.intakes.get(intake_id)
    assert linked is not None and linked.status == "handed_over" and linked.case_id == case.id
    stored = c.cases._cases[case.id]  # type: ignore[attr-defined]
    assert stored.awaiting_human_since == armed and stored.last_customer_msg_at == armed
    assert stored.last_ack_at == armed  # not re-acked
    assert sent["text"] == [] and sent["ops"] == []


async def test_case_opened_in_the_race_is_only_linked(
    sent, monkeypatch: pytest.MonkeyPatch
) -> None:
    c = get_container()
    intake_id = await _stalled_intake()
    intake = await c.intakes.get(intake_id)
    assert intake is not None
    now = datetime.now(UTC)
    raced, _ = await c.cases.open_case(intake.conversation_id, PHONE, "damaged", "normal", now)

    async def already_open(*a: object, **k: object):
        return raced, False  # the live path opened it between our claim and this call

    monkeypatch.setattr(c.cases, "open_case", already_open)
    handed = await _run_pass(c, now)
    assert handed == 1
    linked = await c.intakes.get(intake_id)
    assert linked is not None and linked.status == "handed_over" and linked.case_id == raced.id
    assert sent["text"] == [] and sent["ops"] == []


async def test_customer_text_store_error_still_pages_owner(
    sent, monkeypatch: pytest.MonkeyPatch
) -> None:
    c = get_container()
    await _stalled_intake()

    async def boom(store, conversation_id, reply):
        raise RuntimeError("persist down")

    monkeypatch.setattr(intake_stall, "persist_turn", boom)
    handed = await _run_pass(c)
    assert handed == 1
    assert len(sent["ops"]) == 1
    assert sent["text"] == []


async def test_declined_items_give_customer_declined_reason(sent) -> None:
    c = get_container()
    cid = await c.conversations.get_or_create(PHONE)
    now = datetime.now(UTC)
    intake, _ = await c.intakes.start(
        cid, PHONE, "damaged", False, "g1", "tavas1001", now - timedelta(hours=7)
    )
    await c.intakes.save_progress(
        replace(intake, product_text="kurta", photo_count=1, declined=("video",))
    )
    out = await run_case_reminders(c)
    assert out["intakes_handed_over"] == 1
    got = await c.intakes.get(intake.id)
    assert got is not None and got.handed_over_reason == "customer_declined"
    assert _HANDOVER_LABEL["customer_declined"] in sent["ops"][0][1]


async def test_lost_claim_opens_nothing_and_sends_nothing(
    sent, monkeypatch: pytest.MonkeyPatch
) -> None:
    c = get_container()
    intake_id = await _stalled_intake()

    async def already_claimed(intake_id_arg, reason):
        return False  # the live turn path won the race

    monkeypatch.setattr(c.intakes, "mark_handed_over", already_claimed)
    out = await run_case_reminders(c)
    assert out["intakes_handed_over"] == 0
    intake = await c.intakes.get(intake_id)
    assert intake is not None and intake.case_id is None
    assert await c.cases.get_open(intake.conversation_id) is None
    assert sent["text"] == [] and sent["ops"] == []


async def test_kill_switch_off_suppresses_customer_but_still_opens_and_pages(sent) -> None:
    c = get_container()
    await save_controls(c.config, AdminControls(send_mode="off", owner_alert_number=OWNER))
    intake_id = await _stalled_intake()
    out = await run_case_reminders(c)
    assert out["intakes_handed_over"] == 1
    assert sent["text"] == [] and len(sent["ops"]) == 1
    intake = await c.intakes.get(intake_id)
    assert intake is not None
    case = await c.cases.get_open(intake.conversation_id)
    assert case is not None and intake.case_id == case.id


async def test_allowlist_non_member_customer_is_suppressed(sent) -> None:
    c = get_container()
    await save_controls(
        c.config,
        AdminControls(
            send_mode="allowlist", allowlist_phones=["+910000000000"], owner_alert_number=OWNER
        ),
    )
    await _stalled_intake()
    out = await run_case_reminders(c)
    assert out["intakes_handed_over"] == 1
    assert sent["text"] == [] and len(sent["ops"]) == 1


async def test_in_memory_list_stalled_caps_at_fifty_like_postgres(sent) -> None:
    c = get_container()
    now = datetime.now(UTC)
    for i in range(60):
        phone = f"+9199999{i:05d}"
        cid = await c.conversations.get_or_create(phone)
        await c.intakes.start(cid, phone, "damaged", False, None, None, now - timedelta(hours=7))
    rows = await c.intakes.list_stalled(now - STALL_AFTER)
    assert len(rows) == 50


async def test_link_failure_does_not_abort_hand_over(sent, monkeypatch: pytest.MonkeyPatch) -> None:
    c = get_container()
    intake_id = await _stalled_intake()

    async def boom(intake_id_arg, case_id):
        raise RuntimeError("link down")

    monkeypatch.setattr(c.intakes, "link_case", boom)
    out = await run_case_reminders(c)
    assert out["intakes_handed_over"] == 1
    intake = await c.intakes.get(intake_id)
    assert intake is not None and intake.status == "handed_over"
    assert await c.cases.get_open(intake.conversation_id) is not None
    assert len(sent["ops"]) == 1


async def test_owner_claim_error_still_texts_the_customer(
    sent, monkeypatch: pytest.MonkeyPatch
) -> None:
    c = get_container()
    intake_id = await _stalled_intake()

    async def boom(case_id, kind, now):
        raise OSError("claim store down")

    monkeypatch.setattr(c.cases, "claim_notification", boom)
    handed = await _run_pass(c)
    assert handed == 1
    assert sent["text"] == [(PHONE, copy_for("case_opened", "en"))]
    intake = await c.intakes.get(intake_id)
    assert intake is not None and intake.status == "handed_over"
    case = await c.cases.get_open(intake.conversation_id)
    assert case is not None and intake.case_id == case.id


async def test_owner_alert_transport_error_still_texts_the_customer(
    sent, monkeypatch: pytest.MonkeyPatch
) -> None:
    c = get_container()
    intake_id = await _stalled_intake()

    async def boom(http, cfg, to, text, timeout=10.0):
        raise OSError("transport down")

    monkeypatch.setattr(intake_stall, "send_ops_alert", boom)
    handed = await _run_pass(c)
    assert handed == 1
    assert sent["text"] == [(PHONE, copy_for("case_opened", "en"))]
    intake = await c.intakes.get(intake_id)
    assert intake is not None and intake.case_id is not None


async def test_successful_send_sets_last_ack_at(sent) -> None:
    c = get_container()
    intake_id = await _stalled_intake()
    out = await run_case_reminders(c)
    assert out["intakes_handed_over"] == 1
    intake = await c.intakes.get(intake_id)
    assert intake is not None
    case = await c.cases.get_open(intake.conversation_id)
    assert case is not None and case.last_ack_at is not None


@pytest.mark.parametrize(
    "controls_kw",
    [
        {"send_mode": "shadow", "owner_alert_number": OWNER},
        {"send_mode": "off", "owner_alert_number": OWNER},
        {
            "send_mode": "allowlist",
            "allowlist_phones": ["+910000000000"],
            "owner_alert_number": OWNER,
        },
    ],
)
async def test_suppressed_send_leaves_last_ack_unset(sent, controls_kw) -> None:
    c = get_container()
    await save_controls(c.config, AdminControls(**controls_kw))
    intake_id = await _stalled_intake()
    out = await run_case_reminders(c)
    assert out["intakes_handed_over"] == 1
    intake = await c.intakes.get(intake_id)
    assert intake is not None
    case = await c.cases.get_open(intake.conversation_id)
    assert case is not None and case.last_ack_at is None
    assert sent["text"] == []


async def test_send_failure_leaves_last_ack_unset(sent, monkeypatch: pytest.MonkeyPatch) -> None:
    c = get_container()

    async def failing_text(http, cfg, to, body, timeout=20.0) -> SendResult:
        return SendResult(ok=False, status_code=500, wamid=None, error="boom")

    monkeypatch.setattr(intake_stall, "send_text", failing_text)
    intake_id = await _stalled_intake()
    out = await run_case_reminders(c)
    assert out["intakes_handed_over"] == 1
    intake = await c.intakes.get(intake_id)
    assert intake is not None
    case = await c.cases.get_open(intake.conversation_id)
    assert case is not None and case.last_ack_at is None


async def test_stall_ack_uses_the_customer_preference(sent) -> None:
    # Task 10: the customer's stored Hindi choice wins over default_language ("en" here).
    await get_container().ingest.set_customer_language(PHONE, "hi")
    await _stalled_intake()
    await run_case_reminders(get_container())
    assert sent["text"] == [(PHONE, copy_for("case_opened", "hi"))]
