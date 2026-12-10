"""Complaint intake state (spec 2026-12-09): evidence collected before a damaged or wrong-item
complaint is handed to a human, and the media rows recorded for it. Plain dataclasses: the
store Protocols live in app/store/base.py, the decision logic in core/intake_flow.py."""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal

ComplaintKind = Literal["damaged", "wrong_item"]
COMPLAINT_KINDS: tuple[ComplaintKind, ...] = ("damaged", "wrong_item")
IntakeItem = Literal["order", "product", "photo", "video"]
# Checklist order: the first missing item is asked first.
INTAKE_ITEMS: tuple[IntakeItem, ...] = ("order", "product", "photo", "video")
IntakeStatus = Literal["collecting", "handed_over", "abandoned"]
HandOverReason = Literal["complete", "customer_declined", "stalled", "escalated"]
MediaKind = Literal["photo", "video"]
MediaStatus = Literal["pending", "stored", "failed", "deleted"]


@dataclass(frozen=True)
class ComplaintIntake:
    id: int
    conversation_id: int
    phone_e164: str
    kind: ComplaintKind
    # True only when the sender owns several orders; one order is auto-selected, none means
    # there is nothing to choose from (the alert says so).
    order_needed: bool
    order_gid: str | None
    order_name: str | None
    product_text: str | None
    photo_count: int
    video_count: int
    order_asks: int
    product_asks: int
    photo_asks: int
    video_asks: int
    started_at: datetime
    last_customer_msg_at: datetime
    status: IntakeStatus
    handed_over_reason: HandOverReason | None
    case_id: int | None
    # Items the customer said they cannot provide: never asked again, shown as declined.
    declined: tuple[IntakeItem, ...] = ()


@dataclass(frozen=True)
class ComplaintMedia:
    id: int
    conversation_id: int
    phone_e164: str
    intake_id: int | None
    kind: MediaKind
    wa_media_id: str
    mime: str
    size_bytes: int | None
    storage_path: str | None
    status: MediaStatus
    attempts: int
    claimed_until: datetime | None
    created_at: datetime
