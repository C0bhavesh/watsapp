"""Decide how the bot responds to a complaint message, then record it on the case.

``decide_complaint`` is pure (no I/O) so the ack rule is unit-testable: one full ack when a case
opens, silence for the rest of a burst, one short re-ack when the customer writes again 6+ hours
after the last ack.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal, Protocol

from app.channels.copy import copy_for
from app.core.case_models import CaseCategory, CaseUrgency, SupportCase
from app.core.case_triage import categorize_case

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
        urgency: CaseUrgency = "urgent" if category == "angry" else "normal"
        return ComplaintDecision("open", copy_for("case_opened", language), category, urgency)
    if existing.last_ack_at is None or now - existing.last_ack_at >= REACK_AFTER:
        return ComplaintDecision(
            "reack", copy_for("case_still_open", language), existing.category, existing.urgency
        )
    return ComplaintDecision("quiet", None, existing.category, existing.urgency)


class _ComplaintStore(Protocol):
    async def open_case(
        self,
        conversation_id: int,
        phone_e164: str,
        category: CaseCategory,
        urgency: CaseUrgency,
        now: datetime,
    ) -> tuple[SupportCase, bool]: ...
    async def touch_customer(self, case_id: int, now: datetime, *, complaint: bool) -> None: ...
    async def mark_acked(self, case_id: int, now: datetime) -> None: ...


async def apply_complaint(
    cases: _ComplaintStore,
    decision: ComplaintDecision,
    existing: SupportCase | None,
    conversation_id: int,
    phone_e164: str,
    now: datetime,
) -> tuple[SupportCase, bool]:
    """Record the complaint on the case. Returns ``(case, newly_opened)``.

    Called only AFTER the reply was persisted and the batch marked answered, so a failed persist
    never leaves a case open for a conversation the customer never got a reply on.
    """
    if decision.kind == "open":
        case, created = await cases.open_case(
            conversation_id, phone_e164, decision.category, decision.urgency, now
        )
        if not created:
            # The case was already open (a stale or failed lookup): this is still a complaint, so
            # re-arm awaiting_human_since and the reminders exactly as a follow-up would.
            await cases.touch_customer(case.id, now, complaint=True)
        await cases.mark_acked(case.id, now)
        return case, created
    if existing is None:
        raise ValueError(f"a '{decision.kind}' decision requires an existing open case")
    await cases.touch_customer(existing.id, now, complaint=True)
    if decision.kind == "reack":
        await cases.mark_acked(existing.id, now)
    return existing, False
