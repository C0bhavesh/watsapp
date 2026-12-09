from dataclasses import dataclass
from datetime import datetime
from typing import Literal

CaseCategory = Literal[
    "damaged", "wrong_item", "refund", "angry", "courier", "person_requested", "other", "manual"
]
CaseUrgency = Literal["normal", "urgent"]
CaseStatus = Literal["open", "resolved"]
NotifyKind = Literal["alert", "1h", "4h", "36h"]


@dataclass(frozen=True)
class SupportCase:
    id: int
    conversation_id: int
    phone_e164: str
    category: CaseCategory
    urgency: CaseUrgency
    status: CaseStatus
    opened_at: datetime
    awaiting_human_since: datetime | None
    last_customer_msg_at: datetime
    last_human_reply_at: datetime | None
    last_ack_at: datetime | None
    alert_sent_at: datetime | None
    reminder_1h_at: datetime | None
    reminder_4h_at: datetime | None
    reminder_36h_at: datetime | None
    resolved_at: datetime | None
    resolved_by: str | None
