"""Decide how the bot responds to a complaint message, then record it on the case.

``decide_complaint`` is pure (no I/O) so the ack rule is unit-testable: one full ack when a case
opens, silence for the rest of a burst, one short re-ack when the customer writes again 6+ hours
after the last ack.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

from app.channels.copy import copy_for
from app.core.case_models import CaseCategory, CaseUrgency, SupportCase
from app.core.case_triage import categorize_case, is_threat_language

REACK_AFTER = timedelta(hours=6)


@dataclass(frozen=True)
class ComplaintDecision:
    kind: Literal["open", "reack", "quiet"]
    reply_text: str | None
    category: CaseCategory
    urgency: CaseUrgency


def decide_complaint(
    existing: SupportCase | None, now: datetime, language: str, text: str
) -> ComplaintDecision:
    if existing is None:
        category = categorize_case(text)
        urgency: CaseUrgency = (
            "urgent" if category == "angry" or is_threat_language(text) else "normal"
        )
        return ComplaintDecision("open", copy_for("case_opened", language), category, urgency)
    if existing.last_ack_at is None or now - existing.last_ack_at >= REACK_AFTER:
        return ComplaintDecision(
            "reack", copy_for("case_still_open", language), existing.category, existing.urgency
        )
    return ComplaintDecision("quiet", None, existing.category, existing.urgency)
