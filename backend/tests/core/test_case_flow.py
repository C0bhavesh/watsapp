from datetime import UTC, datetime, timedelta

from app.core.case_flow import REACK_AFTER, decide_complaint
from app.core.case_models import SupportCase

NOW = datetime(2026, 12, 8, 10, 0, tzinfo=UTC)


def _case(last_ack_at: datetime | None) -> SupportCase:
    return SupportCase(
        id=1, conversation_id=7, phone_e164="+919821078882", category="courier",
        urgency="normal", status="open", opened_at=NOW - timedelta(days=1),
        awaiting_human_since=NOW - timedelta(hours=2), last_customer_msg_at=NOW,
        last_human_reply_at=None, last_ack_at=last_ack_at, alert_sent_at=NOW,
        reminder_1h_at=None, reminder_4h_at=None, reminder_36h_at=None, resolved_at=None,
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
