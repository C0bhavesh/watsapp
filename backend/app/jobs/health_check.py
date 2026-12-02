"""Health-check job: evaluate rules, update alert state, WhatsApp the owner.

Scheduled every 5 minutes by Supabase pg_cron (see plan Task 7). Ops alerts are owner-only, so they
are sent regardless of send_mode. A failed send releases the claim so the next run retries.
"""

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from app.admin.controls import load_controls
from app.channels.whatsapp_config import WhatsAppConfig, load_whatsapp_config
from app.channels.whatsapp_sender import WhatsAppSendError, send_ops_alert
from app.config.crypto import VaultError
from app.core.health_rules import RuleResult, alert_text, clear_text, evaluate_rules
from app.deps import Container

logger = logging.getLogger("app.jobs.health_check")

ALERT_COOLDOWN = timedelta(hours=1)
EVENT_RETENTION = timedelta(days=14)


async def _deliver(
    http: httpx.AsyncClient, cfg: WhatsAppConfig, owner: str, text: str
) -> bool:
    try:
        result = await send_ops_alert(http, cfg, owner, text)
    except WhatsAppSendError:
        logger.warning("ops alert send failed (transport error)")
        return False
    if not result.ok:
        logger.warning("ops alert send failed: status=%s", result.status_code)
    return result.ok


async def _process_rule(
    c: Container, cfg: WhatsAppConfig, owner: str, result: RuleResult, now: datetime
) -> int:
    store = c.health
    state = await store.get_alert_state(result.key)
    if result.firing:
        if state.state == "ok":
            await store.set_state(result.key, "ok", "firing", now)
        if not await store.claim_alert(result.key, now, ALERT_COOLDOWN):
            return 0
        if await _deliver(c.http, cfg, owner, alert_text(result)):
            return 1
        await store.release_alert(result.key)
        return 0
    if state.state != "firing":
        return 0
    if state.last_alerted_at is None:
        # The owner was never told (or the send failed and was released): recover silently.
        await store.set_state(result.key, "firing", "ok", now)
        return 0
    if now - state.last_alerted_at < ALERT_COOLDOWN:
        # Flap damping: hold 'firing' so a re-fire inside the cooldown stays suppressed and a
        # later tick sends the all-clear.
        return 0
    if await store.set_state(result.key, "firing", "ok", now):
        return 1 if await _deliver(c.http, cfg, owner, clear_text(result.key)) else 0
    return 0


async def run_health_check(c: Container) -> dict[str, Any]:
    now = datetime.now(UTC)
    golive = await c.health.ensure_golive(now)
    results = await evaluate_rules(c.health, now, golive)
    purged = await c.health.purge_events_before(now - EVENT_RETENTION)
    summary: dict[str, Any] = {
        "firing": [r.key for r in results if r.firing],
        "unknown": [r.key for r in results if r.unknown],
        "purged": purged,
    }
    controls = await load_controls(c.config)
    try:
        cfg = await load_whatsapp_config(c.config)
    except VaultError:
        cfg = None
    if not controls.owner_alert_number or cfg is None:
        logger.warning("health check: alerting disabled (no owner number or WhatsApp config)")
        return {**summary, "alerting": "disabled"}
    sent = 0
    for result in results:
        if result.unknown:
            continue
        try:
            sent += await _process_rule(c, cfg, controls.owner_alert_number, result, now)
        except Exception as exc:  # noqa: BLE001 - one rule's failure must not block the others
            logger.warning("health rule processing failed: rule=%s type=%s",
                           result.key, type(exc).__name__)
    return {**summary, "alerting": "enabled", "messages_sent": sent}
