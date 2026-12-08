from datetime import UTC, datetime, timedelta

from app.core.case_alerts import (
    due_notifications,
    fallback_alert_text,
    open_alert_text,
    reminder_text,
)
from app.core.case_models import SupportCase

T0 = datetime(2026, 12, 8, 10, 0, tzinfo=UTC)


def _case(**overrides: object) -> SupportCase:
    base: dict[str, object] = dict(
        id=1, conversation_id=7, phone_e164="+919821078882", category="courier",
        urgency="normal", status="open", opened_at=T0, awaiting_human_since=T0,
        last_customer_msg_at=T0, last_human_reply_at=None, last_ack_at=T0, alert_sent_at=T0,
        reminder_1h_at=None, reminder_4h_at=None, reminder_36h_at=None, resolved_at=None,
        resolved_by=None,
    )
    base.update(overrides)
    return SupportCase(**base)  # type: ignore[arg-type]


def test_nothing_due_before_four_hours_for_a_normal_case() -> None:
    assert due_notifications(_case(), T0 + timedelta(hours=3, minutes=59)) == []


def test_four_hour_reminder_due_for_a_normal_case() -> None:
    assert due_notifications(_case(), T0 + timedelta(hours=4)) == ["4h"]


def test_urgent_case_gets_a_one_hour_reminder() -> None:
    assert due_notifications(_case(urgency="urgent"), T0 + timedelta(hours=1)) == ["1h"]


def test_overdue_job_returns_every_missed_kind_in_order() -> None:
    assert due_notifications(_case(urgency="urgent"), T0 + timedelta(hours=40)) == [
        "1h", "4h", "36h",
    ]


def test_already_sent_reminders_are_not_due_again() -> None:
    sent = _case(reminder_4h_at=T0 + timedelta(hours=4))
    assert due_notifications(sent, T0 + timedelta(hours=5)) == []
    assert due_notifications(sent, T0 + timedelta(hours=36)) == ["36h"]


def test_no_reminders_once_a_human_replied() -> None:
    answered = _case(awaiting_human_since=None, last_human_reply_at=T0 + timedelta(hours=1))
    assert due_notifications(answered, T0 + timedelta(hours=50)) == []


def test_no_reminders_for_a_resolved_case() -> None:
    assert due_notifications(_case(status="resolved"), T0 + timedelta(hours=50)) == []


def test_open_alert_text_flags_urgent_and_has_no_newlines() -> None:
    text = open_alert_text(_case(urgency="urgent", category="angry"))
    assert text.startswith("URGENT")
    assert "+919821078882" in text
    assert "\n" not in text


def test_reminder_text_states_the_wait() -> None:
    text = reminder_text(_case(), "4h", T0 + timedelta(hours=4, minutes=5))
    assert "4h" in text
    assert "+919821078882" in text
    assert "48" in text


def test_fallback_alert_text_names_the_phone() -> None:
    assert "+919821078882" in fallback_alert_text("+919821078882")
