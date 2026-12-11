"""Stall sweep for complaint intakes (spec 2026-12-09, 1.4), run by case_reminders.

A collecting intake whose customer has been silent for STALL_AFTER (6 hours) is handed over
with what was collected: the case opens (48-hour promise starts now), the customer gets the
fixed case acknowledgement (only if replies are being sent to them), and the owner gets ONE
evidence alert listing what is missing. The hand-over is claimed atomically
(``mark_handed_over``) and released (``reopen``) if the case cannot be opened, so the next run
retries. One failing intake never blocks the others; logs carry ids and type names only.

The hand-over reason is ``customer_declined`` when the customer declined any checklist item,
else ``stalled`` (silence alone). ``mark_handed_over``'s ``WHERE status = 'collecting'`` guard is
the race arbiter against the live turn path: whichever claims the intake first wins, and the
loser opens no second case and sends no second alert. When a case is already open for the
conversation, ``apply_complaint`` returns it (not newly opened), so the intake is linked without
a duplicate case or a second owner page.
"""

import logging
from dataclasses import replace
from datetime import datetime

from app.admin.controls import AdminControls
from app.channels.copy import copy_for
from app.channels.whatsapp_config import WhatsAppConfig
from app.channels.whatsapp_sender import WhatsAppSendError, send_ops_alert, send_text
from app.core.case_alerts import intake_alert_text
from app.core.case_flow import ComplaintDecision, apply_complaint
from app.core.case_models import SupportCase
from app.core.intake_flow import STALL_AFTER
from app.core.intake_models import ComplaintIntake, HandOverReason
from app.core.memory import persist_turn
from app.core.send_policy import send_decision
from app.deps import Container

logger = logging.getLogger("app.jobs.intake_stall")


async def run_intake_stall_pass(
    c: Container, controls: AdminControls, cfg: WhatsAppConfig | None, now: datetime
) -> int:
    try:
        stalled = await c.intakes.list_stalled(now - STALL_AFTER)
    except Exception as exc:  # noqa: BLE001 - a missing table must skip the pass, not 500 the cron
        logger.warning("intake stall sweep skipped: type=%s", type(exc).__name__)
        return 0
    handed = 0
    for intake in stalled:
        try:
            if await _hand_over(c, controls, cfg, intake, now):
                handed += 1
        except Exception as exc:  # noqa: BLE001 - one intake's failure must not block the others
            logger.warning(
                "intake stall hand-over failed: intake=%s type=%s", intake.id, type(exc).__name__
            )
    return handed


async def _hand_over(
    c: Container,
    controls: AdminControls,
    cfg: WhatsAppConfig | None,
    intake: ComplaintIntake,
    now: datetime,
) -> bool:
    reason: HandOverReason = "customer_declined" if intake.declined else "stalled"
    if not await c.intakes.mark_handed_over(intake.id, reason):
        return False
    ack = copy_for("case_opened", controls.default_language)
    decision = ComplaintDecision("open", ack, intake.kind, "normal")
    try:
        case, created = await apply_complaint(
            c.cases, decision, None, intake.conversation_id, intake.phone_e164, now
        )
    except Exception:
        await c.intakes.reopen(intake.id)  # release the claim so the next run retries
        raise
    try:
        await c.intakes.link_case(intake.id, case.id)
    except Exception as exc:  # noqa: BLE001 - a link failure must not undo an opened case
        logger.warning("stalled intake not linked: intake=%s type=%s", intake.id,
                       type(exc).__name__)
    if cfg is not None and send_decision(
        controls.send_mode, controls.allowlist_phones, intake.phone_e164
    ) == "send":
        await _tell_customer(c, cfg, intake, ack)
    if created and cfg is not None and controls.owner_alert_number:
        handed = replace(intake, status="handed_over", handed_over_reason=reason)
        await _page_owner(c, cfg, controls.owner_alert_number, case, handed, now)
    return True


async def _tell_customer(
    c: Container, cfg: WhatsAppConfig, intake: ComplaintIntake, text: str
) -> None:
    try:
        message_id = await persist_turn(c.conversations, intake.conversation_id, text)
        result = await send_text(c.http, cfg, intake.phone_e164, text)
    except (WhatsAppSendError, OSError) as exc:
        logger.warning("stalled intake ack not sent: intake=%s type=%s", intake.id,
                       type(exc).__name__)
        return
    if not result.ok:
        logger.warning("stalled intake ack failed: intake=%s status=%s", intake.id,
                       result.status_code)
        return
    if result.wamid:
        try:
            await c.conversations.set_message_wamid(message_id, result.wamid)
        except Exception as exc:  # noqa: BLE001 - a wamid write miss never undoes a sent ack
            logger.warning("stalled intake wamid not stored: type=%s", type(exc).__name__)


async def _page_owner(
    c: Container, cfg: WhatsAppConfig, owner: str, case: SupportCase,
    intake: ComplaintIntake, now: datetime,
) -> None:
    if not await c.cases.claim_notification(case.id, "alert", now):
        return
    sent = False
    try:
        result = await send_ops_alert(c.http, cfg, owner, intake_alert_text(case, intake))
        sent = result.ok
    except WhatsAppSendError:
        sent = False
    finally:
        if not sent:
            logger.warning("stalled intake owner alert failed: case=%s", case.id)
            await c.cases.release_notification(case.id, "alert")
