from datetime import UTC, datetime, timedelta

import pytest

from app.core.case_flow import REACK_AFTER, ComplaintDecision, apply_complaint, decide_complaint
from app.core.case_models import SupportCase
from app.store.memory import InMemoryCaseStore

NOW = datetime(2026, 12, 8, 10, 0, tzinfo=UTC)


def _case(last_ack_at: datetime | None) -> SupportCase:
    return SupportCase(
        id=1,
        conversation_id=7,
        phone_e164="+919821078882",
        category="courier",
        urgency="normal",
        status="open",
        opened_at=NOW - timedelta(days=1),
        awaiting_human_since=NOW - timedelta(hours=2),
        last_customer_msg_at=NOW,
        last_human_reply_at=None,
        last_ack_at=last_ack_at,
        alert_sent_at=NOW,
        reminder_1h_at=None,
        reminder_4h_at=None,
        reminder_36h_at=None,
        resolved_at=None,
        resolved_by=None,
    )


def test_first_complaint_opens_a_case_with_the_full_ack() -> None:
    d = decide_complaint(None, NOW, "en", "the courier lost my parcel")
    assert d.kind == "open"
    assert d.category == "courier"
    assert d.urgency == "normal"
    assert d.reply_text is not None and "48 hours" in d.reply_text


def test_threat_language_opens_an_urgent_case() -> None:
    d = decide_complaint(None, NOW, "en", "I will put this on social media")
    assert d.urgency == "urgent"
    assert d.category == "angry"


def test_burst_follow_up_inside_six_hours_is_quiet() -> None:
    d = decide_complaint(_case(NOW - timedelta(minutes=10)), NOW, "en", "hello??")
    assert d.kind == "quiet"
    assert d.reply_text is None


def test_follow_up_after_six_hours_gets_the_short_reack() -> None:
    d = decide_complaint(_case(NOW - REACK_AFTER), NOW, "en", "any update")
    assert d.kind == "reack"
    assert d.reply_text is not None and "still with our support team" in d.reply_text


def test_never_acked_open_case_gets_the_reack() -> None:
    d = decide_complaint(_case(None), NOW, "en", "any update")
    assert d.kind == "reack"


def test_reply_language_follows_the_configured_language() -> None:
    d = decide_complaint(None, NOW, "hinglish", "parcel lost")
    assert d.reply_text is not None and "48 ghante" in d.reply_text


async def test_apply_complaint_open_path_creates_and_acks() -> None:
    store = InMemoryCaseStore()
    d = decide_complaint(None, NOW, "en", "the courier lost my parcel")
    case, created = await apply_complaint(store, d, None, 7, "+919821078882", NOW)
    assert created is True
    got = await store.get_open(7)
    assert got is not None and got.id == case.id and got.last_ack_at == NOW


async def test_apply_complaint_open_on_an_already_open_case_rearms_awaiting() -> None:
    """An 'open' decision can land on an existing case (e.g. after a get_open blip): the
    complaint must still re-arm awaiting_human_since (and so the reminders)."""
    store = InMemoryCaseStore()
    case, _ = await store.open_case(7, "+919821078882", "courier", "normal", NOW)
    await store.record_human_reply(7, "+919821078882", NOW + timedelta(hours=1))
    later = NOW + timedelta(hours=2)
    d = decide_complaint(None, later, "en", "the parcel is still lost")
    got_case, created = await apply_complaint(store, d, None, 7, "+919821078882", later)
    assert created is False and got_case.id == case.id
    got = await store.get_open(7)
    assert got is not None
    assert got.awaiting_human_since == later
    assert got.last_customer_msg_at == later
    assert got.last_ack_at == later


async def test_apply_complaint_quiet_restarts_awaiting_without_reack() -> None:
    store = InMemoryCaseStore()
    case, _ = await store.open_case(7, "+919821078882", "courier", "normal", NOW)
    await store.mark_acked(case.id, NOW)
    await store.record_human_reply(7, "+919821078882", NOW + timedelta(hours=1))
    existing = await store.get_open(7)
    assert existing is not None
    later = NOW + timedelta(hours=2)
    d = decide_complaint(existing, later, "en", "still waiting")
    assert d.kind == "quiet"
    _, created = await apply_complaint(store, d, existing, 7, "+919821078882", later)
    got = await store.get_open(7)
    assert created is False and got is not None
    assert got.last_ack_at == NOW
    assert got.awaiting_human_since == later


async def test_apply_complaint_reack_updates_last_ack() -> None:
    store = InMemoryCaseStore()
    case, _ = await store.open_case(7, "+919821078882", "courier", "normal", NOW)
    await store.mark_acked(case.id, NOW)
    existing = await store.get_open(7)
    assert existing is not None
    later = NOW + REACK_AFTER + timedelta(minutes=1)
    d = decide_complaint(existing, later, "en", "hello?")
    assert d.kind == "reack"
    await apply_complaint(store, d, existing, 7, "+919821078882", later)
    got = await store.get_open(7)
    assert got is not None and got.last_ack_at == later


async def test_apply_complaint_requires_existing_case_for_non_open() -> None:
    store = InMemoryCaseStore()
    d = ComplaintDecision("quiet", None, "courier", "normal")
    with pytest.raises(ValueError):
        await apply_complaint(store, d, None, 7, "+919821078882", NOW)
