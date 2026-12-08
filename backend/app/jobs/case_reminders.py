"""Case reminders: nudge the owner about customers still waiting for a human, and auto-close
cases the customer abandoned.

Scheduled every 15 minutes by Supabase pg_cron (owner-created). Idempotent: each reminder is
claimed atomically (``claim_notification``) before sending and released on failure. When a job run
was missed, only the MOST overdue reminder is sent (earlier ones are claimed silently) so the owner
never gets a burst. Ops alerts are owner-only, so they are sent regardless of send_mode.
Reminders depend only on ``awaiting_human_since``, urgency and the sent-flags, never on
``alert_sent_at``.
"""

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from app.admin.controls import load_controls
from app.channels.whatsapp_config import WhatsAppConfig, load_whatsapp_config
from app.channels.whatsapp_sender import WhatsAppSendError, send_ops_alert
from app.config.crypto import VaultError
from app.core.case_alerts import due_notifications, reminder_text
from app.core.case_models import SupportCase
from app.deps import Container

logger = logging.getLogger("app.jobs.case_reminders")

AUTO_CLOSE_AFTER = timedelta(days=7)


async def _remind(
    c: Container, cfg: WhatsAppConfig, owner: str, case: SupportCase, now: datetime
) -> int:
    due = due_notifications(case, now)
    claimed = [kind for kind in due if await c.cases.claim_notification(case.id, kind, now)]
    if not claimed:
        return 0
    try:
        result = await send_ops_alert(c.http, cfg, owner, reminder_text(case, claimed[-1], now))
        ok = result.ok
    except WhatsAppSendError:
        ok = False
    if ok:
        return 1
    logger.warning("case reminder send failed: case=%s", case.id)
    for kind in claimed:
        await c.cases.release_notification(case.id, kind)
    return 0


async def run_case_reminders(c: Container) -> dict[str, Any]:
    now = datetime.now(UTC)
    controls = await load_controls(c.config)
    try:
        cfg = await load_whatsapp_config(c.config)
    except VaultError:
        cfg = None
    owner = controls.owner_alert_number
    if cfg is None or not owner:
        logger.warning("case reminders: alerting disabled (no owner number or WhatsApp config)")
        alerting = "disabled"
    else:
        alerting = "enabled"
    sent = 0
    auto_closed = 0
    for case in await c.cases.list_open():
        try:
            if now - case.last_customer_msg_at >= AUTO_CLOSE_AFTER:
                await c.cases.resolve(case.id, now, "auto")
                auto_closed += 1
            elif cfg is not None and owner:
                sent += await _remind(c, cfg, owner, case, now)
        except Exception as exc:  # noqa: BLE001 - one case's failure must not block the others
            logger.warning("case reminder failed: case=%s type=%s", case.id, type(exc).__name__)
    return {"sent": sent, "auto_closed": auto_closed, "alerting": alerting}
