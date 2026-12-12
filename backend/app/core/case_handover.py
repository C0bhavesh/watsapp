"""Hand a customer to the team from outside a conversation turn (a failed button-tap action).

Reuses the case machinery of the conversation engine (open_conversation, apply_complaint,
owner alert) but sends nothing to the customer: the caller sends its own fixed copy. Never
raises; a case-store failure degrades to the legacy 24 h pause plus a fallback owner text,
exactly as core/conversation.py does, so a failed automated action can never silently drop a
customer.
"""

import logging
from datetime import UTC, datetime

from app.admin.controls import AdminControls
from app.channels.copy import copy_for
from app.channels.whatsapp_config import WhatsAppConfig
from app.core.case_alerts import fallback_alert_text
from app.core.case_flow import ComplaintDecision, apply_complaint, decide_complaint
from app.core.conversation import HANDOFF_PAUSE_WINDOW, alert_owner, send_owner_text
from app.core.memory import open_conversation
from app.core.phone import normalize_phone
from app.deps import Container

logger = logging.getLogger("app.core.case_handover")


async def hand_over_to_team(
    c: Container, wa_cfg: WhatsAppConfig, controls: AdminControls, wa_id: str, language: str,
    *, owner_alert_text: str | None = None,
) -> bool:
    """Open (or re-use) a support case for the sender and page the owner for a NEW one.

    Returns True when a case was opened or already open; False when the case store failed and the
    legacy 24 h pause fallback was used. Sends NOTHING to the customer (the caller sends its own
    fixed copy) and never raises. A new case uses category ``other`` / urgency ``normal``.
    ``owner_alert_text`` overrides the standard new-case owner page (e.g. the size-change
    unknown-outcome alert); it applies only to the normal path, not the case-store-down fallback.
    """
    phone = normalize_phone(wa_id) or wa_id
    now = datetime.now(UTC)
    try:
        conversation_id = await open_conversation(c.conversations, phone)
        existing = await c.cases.get_open(conversation_id)
        decision = (
            ComplaintDecision("open", copy_for("case_opened", language), "other", "normal")
            if existing is None
            else decide_complaint(existing, now, language, "")
        )
        recorded = await apply_complaint(c.cases, decision, existing, conversation_id, phone, now)
    except Exception as exc:
        logger.warning("size-change hand-over: case store failed type=%s", type(exc).__name__)
        await _fallback(c, wa_cfg, controls, phone)
        return False
    case, newly_opened = recorded
    if newly_opened:
        await alert_owner(c, wa_cfg, controls.owner_alert_number, case, owner_alert_text)
    return True


async def _fallback(
    c: Container, wa_cfg: WhatsAppConfig, controls: AdminControls, phone: str
) -> None:
    try:
        conversation_id = await open_conversation(c.conversations, phone)
        await c.conversations.pause_until(
            conversation_id, datetime.now(UTC) + HANDOFF_PAUSE_WINDOW
        )
    except Exception as exc:
        logger.warning("size-change hand-over: fallback pause failed type=%s", type(exc).__name__)
    await send_owner_text(c, wa_cfg, controls.owner_alert_number, fallback_alert_text(phone))
