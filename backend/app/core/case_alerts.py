"""Pure owner-alert text and reminder schedule for support cases.

Texts go through ``send_ops_alert`` (approved ``ops_alert_v2`` UTILITY template, one body variable):
single line, plain text, no emojis, no customer message content, only category + phone + wait.
"""

from datetime import datetime, timedelta

from app.core.case_models import NotifyKind, SupportCase
from app.core.intake_models import ComplaintIntake

PROMISE_HOURS = 48

_CATEGORY_LABEL = {
    "damaged": "damaged or defective item",
    "wrong_item": "wrong item received",
    "refund": "refund or payment issue",
    "angry": "angry or threat language",
    "courier": "courier failure",
    "person_requested": "customer asked for a person",
    "other": "needs a human",
    "manual": "manual follow-up",
}
_NORMAL_SCHEDULE: tuple[tuple[NotifyKind, timedelta], ...] = (
    ("4h", timedelta(hours=4)),
    ("36h", timedelta(hours=36)),
)
_URGENT_SCHEDULE: tuple[tuple[NotifyKind, timedelta], ...] = (
    ("1h", timedelta(hours=1)),
    ("4h", timedelta(hours=4)),
    ("36h", timedelta(hours=36)),
)


def _prefix(case: SupportCase) -> str:
    return "URGENT: " if case.urgency == "urgent" else ""


def open_alert_text(case: SupportCase) -> str:
    return (
        f"{_prefix(case)}New customer case ({_CATEGORY_LABEL[case.category]}) from "
        f"{case.phone_e164}. Please answer them in the admin chat panel; the customer was "
        f"promised a reply within {PROMISE_HOURS} hours."
    )


def reminder_text(case: SupportCase, kind: NotifyKind) -> str:
    return (
        f"{_prefix(case)}Reminder ({kind}): the case from {case.phone_e164} "
        f"({_CATEGORY_LABEL[case.category]}) is still waiting for a human reply. "
        f"The customer was promised a reply within {PROMISE_HOURS} hours."
    )


def fallback_alert_text(phone: str) -> str:
    return (
        f"A customer ({phone}) needs a human reply. Case tracking is unavailable, so the AI "
        f"is paused for this chat for 24 hours. Please answer them in the admin chat panel."
    )


def size_change_unknown_outcome_alert_text(order_name: str) -> str:
    """Owner alert when a size edit on ``order_name`` hit a TRANSPORT error (timeout etc.): the
    edit may or may not have committed, so the outcome is UNKNOWN. The owner must verify in Shopify
    admin rather than assume it did or did not apply; the bot never re-fetches or retries."""
    return (
        f"A size change on order {order_name} lost its connection mid-edit, so the outcome is "
        f"UNKNOWN - it may or may not have applied. Please check this order in Shopify admin "
        f"before replying to the customer, who was told the team will reply within "
        f"{PROMISE_HOURS} hours."
    )


def due_notifications(case: SupportCase, now: datetime) -> list[NotifyKind]:
    """Reminder kinds that are due and not yet sent, in order. Empty once a human replied."""
    if case.status != "open" or case.awaiting_human_since is None:
        return []
    waited = now - case.awaiting_human_since
    schedule = _URGENT_SCHEDULE if case.urgency == "urgent" else _NORMAL_SCHEDULE
    sent = {"1h": case.reminder_1h_at, "4h": case.reminder_4h_at, "36h": case.reminder_36h_at}
    return [kind for kind, after in schedule if waited >= after and sent[kind] is None]


_HANDOVER_LABEL = {
    "complete": "all evidence collected",
    "customer_declined": "customer could not send everything",
    "stalled": "customer stopped replying",
    "escalated": "customer asked for a person",
}
# Owner-only template body variable: one line, no runs of spaces (Meta rejects newlines, tabs
# and more than four consecutive spaces in a parameter), short.
_MAX_ALERT_PRODUCT_CHARS = 60


def _one_line(text: str | None) -> str | None:
    if text is None:
        return None
    squashed = " ".join(text.split())[:_MAX_ALERT_PRODUCT_CHARS]
    return squashed or None


def _received(count: int, declined: bool) -> str:
    if count > 0:
        return f"received ({count})"
    return "customer has none" if declined else "missing"


def intake_alert_text(case: SupportCase, intake: ComplaintIntake) -> str:
    """The ONE owner alert for a handed-over intake: what was collected and what is missing."""
    if intake.order_name:
        order = intake.order_name
    elif intake.order_needed:
        order = "customer did not provide" if "order" in intake.declined else "missing"
    else:
        order = "no order linked to this number"
    product = _one_line(intake.product_text) or (
        "customer did not provide" if "product" in intake.declined else "missing"
    )
    reason = _HANDOVER_LABEL.get(intake.handed_over_reason or "complete", "all evidence collected")
    return (
        f"{_prefix(case)}New customer case ({_CATEGORY_LABEL[case.category]}) from "
        f"{case.phone_e164}. Order: {order}. Product: {product}. "
        f"Photo: {_received(intake.photo_count, 'photo' in intake.declined)}. "
        f"Video: {_received(intake.video_count, 'video' in intake.declined)}. "
        f"Intake: {reason}. Please answer them in the admin chat panel; the customer was "
        f"promised a reply within {PROMISE_HOURS} hours."
    )
