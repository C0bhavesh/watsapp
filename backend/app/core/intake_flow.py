"""Deterministic complaint-intake checklist (spec 2026-12-09, 1.1-1.4). Pure: no I/O.

The LLM never decides completeness: it only reports facts (agents/intake_facts.py), which the
conversation engine resolves (order ownership, media markers) into ``IntakeFacts``. This module
merges them into the intake and picks the next fixed question or the hand-over.

Hand-over rule: escalation (a person asked for, or threat language) wins first. Otherwise an
item the customer declines is recorded on the intake, never asked again, and collection goes on
with the rest. Each remaining item is asked at most ``MAX_ASKS`` times. Once nothing is left to
ask, the reason is ``customer_declined`` if any item was declined, else ``complete`` when
nothing is missing, else ``stalled`` (asks exhausted).
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any, Literal

from app.channels.copy import copy_for
from app.core.case_triage import asks_for_person, is_threat_language
from app.core.intake_models import (
    ComplaintIntake,
    ComplaintKind,
    HandOverReason,
    IntakeItem,
)

MAX_ASKS = 2
STALL_AFTER = timedelta(hours=6)
MAX_LISTED_ORDERS = 5

IntakeAction = Literal["ask_order", "ask_product", "ask_photo", "ask_video", "hand_over"]

_ACTION: dict[IntakeItem, IntakeAction] = {
    "order": "ask_order",
    "product": "ask_product",
    "photo": "ask_photo",
    "video": "ask_video",
}
_ASKS_FIELD: dict[IntakeItem, str] = {
    "order": "order_asks",
    "product": "product_asks",
    "photo": "photo_asks",
    "video": "video_asks",
}
_ASK_KEY: dict[str, str] = {
    "ask_order": "intake_ask_order",
    "ask_product": "intake_ask_product",
    "ask_photo": "intake_ask_photo",
    "ask_video": "intake_ask_video",
}


@dataclass(frozen=True)
class IntakeFacts:
    """What one customer batch contributed, already resolved by the caller: ``order_gid`` is
    only ever an order the sender owns, media counts come from our own markers."""

    order_gid: str | None = None
    order_name: str | None = None
    product_text: str | None = None
    photos: int = 0
    videos: int = 0
    declined: frozenset[IntakeItem] = frozenset()
    wants_person: bool = False
    threat: bool = False


@dataclass(frozen=True)
class IntakeDecision:
    action: IntakeAction
    intake: ComplaintIntake
    reason: HandOverReason | None = None
    progressed: bool = False


def _unreceived(intake: ComplaintIntake) -> list[IntakeItem]:
    """Checklist items not yet received, whether or not the customer declined them."""
    missing: list[IntakeItem] = []
    if intake.order_needed and intake.order_gid is None:
        missing.append("order")
    if intake.product_text is None:
        missing.append("product")
    if intake.photo_count == 0:
        missing.append("photo")
    if intake.video_count == 0:
        missing.append("video")
    return missing


def missing_items(intake: ComplaintIntake) -> list[IntakeItem]:
    """Items still worth asking for: not received and not declined."""
    return [item for item in _unreceived(intake) if item not in intake.declined]


def _require_aware(value: datetime) -> None:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("intake timestamps must be timezone-aware")


def _merge(intake: ComplaintIntake, facts: IntakeFacts, now: datetime) -> ComplaintIntake:
    order_gid, order_name = intake.order_gid, intake.order_name
    if order_gid is None and facts.order_gid is not None:
        order_gid, order_name = facts.order_gid, facts.order_name
    product = intake.product_text if intake.product_text is not None else facts.product_text
    newly_declined = [
        item
        for item in _unreceived(intake)
        if item in facts.declined and item not in intake.declined
    ]
    return replace(
        intake,
        order_gid=order_gid,
        order_name=order_name,
        product_text=product,
        photo_count=intake.photo_count + max(facts.photos, 0),
        video_count=intake.video_count + max(facts.videos, 0),
        declined=(*intake.declined, *newly_declined),
        last_customer_msg_at=now,
    )


def decide_intake(intake: ComplaintIntake, facts: IntakeFacts, now: datetime) -> IntakeDecision:
    if intake.status != "collecting":
        raise ValueError(f"cannot decide on an intake that is {intake.status}")
    _require_aware(now)
    _require_aware(intake.last_customer_msg_at)
    merged = _merge(intake, facts, now)
    missing = missing_items(merged)
    progressed = len(_unreceived(merged)) < len(_unreceived(intake))
    if facts.wants_person or facts.threat:
        return IntakeDecision("hand_over", merged, "escalated", progressed)
    for item in missing:
        field_name = _ASKS_FIELD[item]
        asks = int(getattr(merged, field_name))
        if asks < MAX_ASKS:
            bumped: dict[str, Any] = {field_name: asks + 1}
            return IntakeDecision(_ACTION[item], replace(merged, **bumped), None, progressed)
    reason: HandOverReason = (
        "customer_declined" if merged.declined else "stalled" if missing else "complete"
    )
    return IntakeDecision("hand_over", merged, reason, progressed)


def should_collect_first(kind: ComplaintKind | None, text: str) -> bool:
    """Collect evidence first only for a damaged/wrong-item complaint with no threat language
    and no explicit request for a person (those stay immediate handoffs)."""
    return kind is not None and not is_threat_language(text) and not asks_for_person(text)


def _digits(value: str) -> str:
    return re.sub(r"[^0-9]", "", value)


def match_owned_order(
    raw_name: str | None, owned: Sequence[tuple[str, str]]
) -> tuple[str, str] | None:
    """Match a customer-typed order reference to ONE of the sender's own (name, gid) orders.
    Never looks outside ``owned``, so an order the sender does not own is never matched."""
    if not raw_name:
        return None
    wanted = _digits(raw_name)
    if not wanted:
        return None
    hits = [pair for pair in owned if _digits(pair[0]) == wanted]
    return hits[0] if len(hits) == 1 else None


def stall_due(intake: ComplaintIntake, now: datetime) -> bool:
    _require_aware(now)
    _require_aware(intake.last_customer_msg_at)
    return intake.status == "collecting" and now - intake.last_customer_msg_at >= STALL_AFTER


def intake_reply(
    decision: IntakeDecision, language: str, order_names: Sequence[str], *, first_turn: bool
) -> str:
    """The fixed text for a decision. A hand-over gets the existing case acknowledgement."""
    if decision.action == "hand_over":
        return copy_for("case_opened", language)
    ask = copy_for(_ASK_KEY[decision.action], language)
    if decision.action == "ask_order":
        ask = ask.format(orders=", ".join(order_names[:MAX_LISTED_ORDERS]))
    if first_turn:
        return f"{copy_for('intake_sorry', language)} {ask}"
    if decision.progressed:
        return f"{copy_for('intake_thanks', language)} {ask}"
    return ask
