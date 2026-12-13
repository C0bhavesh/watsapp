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
from app.core.health_rules import (
    RULE_OUTBOUND,
    RULE_OUTBOUND_BURST,
    RULE_OUTBOUND_REJECTED,
    RuleResult,
    alert_text,
    clear_text,
    evaluate_rules,
    rejected_result,
)
from app.deps import Container
from app.jobs.outbox_drain import UNDELIVERABLE_META_CODES

logger = logging.getLogger("app.jobs.health_check")

ALERT_COOLDOWN = timedelta(hours=1)
# The digest and the burst are throttled to at most one alert per 24h (the noise fix); the other
# rules keep the original 1h cooldown.
DIGEST_COOLDOWN = timedelta(hours=24)
_RULE_COOLDOWN = {RULE_OUTBOUND: DIGEST_COOLDOWN, RULE_OUTBOUND_BURST: DIGEST_COOLDOWN}
# The non-retryable Meta reject codes, reused verbatim from outbox_drain's classification (rendered
# to the str form stored in outbound_messages.last_error_code). never_sent_expired is not among
# them, so it is excluded by construction.
_REJECTED_CODES = tuple(str(code) for code in sorted(UNDELIVERABLE_META_CODES))
EVENT_RETENTION = timedelta(days=14)


def _cooldown_for(rule_key: str) -> timedelta:
    return _RULE_COOLDOWN.get(rule_key, ALERT_COOLDOWN)


async def _deliver(http: httpx.AsyncClient, cfg: WhatsAppConfig, owner: str, text: str) -> bool:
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
    cooldown = _cooldown_for(result.key)
    state = await store.get_alert_state(result.key)
    if result.firing:
        if state.state == "ok":
            await store.set_state(result.key, "ok", "firing", now)
        if not await store.claim_alert(result.key, now, cooldown):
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
    if now - state.last_alerted_at < cooldown:
        # Flap damping: hold 'firing' so a re-fire inside the cooldown stays suppressed and a
        # later tick sends the all-clear.
        return 0
    if await store.set_state(result.key, "firing", "ok", now):
        return 1 if await _deliver(c.http, cfg, owner, clear_text(result.key)) else 0
    return 0


async def _process_rejected(c: Container, cfg: WhatsAppConfig, owner: str, now: datetime) -> int:
    """Immediate alert for Meta-rejected (non-retryable) messages, including async rejections that
    the delivery-status webhook stamps (delivery_status='failed' with the send row's state
    unchanged).

    Uses a monotonic WATERMARK (the rejected rule's last_alerted_at), always a real DB updated_at,
    never the app clock. ensure_rejected_cursor seeds it past everything existing on the first tick
    (no stale alert for historical rejections). peek_rejected counts rejections strictly newer than
    the watermark WITHOUT moving it; the cursor is advanced (commit_rejected_cursor) only AFTER a
    successful send. This makes the rule AT-LEAST-ONCE: a crash/failure between peek and send leaves
    the cursor untouched, so the next tick re-alerts rather than losing the alert. The commit is a
    compare-and-swap on the old watermark, so two overlapping ticks can never both advance the same
    batch — the trade-off is that two overlapping ticks may, rarely, both send the SAME alert (a
    duplicate is acceptable; a dropped alert is not). There is no all-clear — a rejection is
    terminal."""
    store = c.health
    cursor = await store.ensure_rejected_cursor(RULE_OUTBOUND_REJECTED, now)
    count, new_cursor = await store.peek_rejected(cursor, _REJECTED_CODES)
    if count == 0 or new_cursor is None:
        return 0
    if not await _deliver(c.http, cfg, owner, alert_text(rejected_result(count))):
        return 0  # not advanced -> the next tick re-alerts (at-least-once)
    await store.commit_rejected_cursor(RULE_OUTBOUND_REJECTED, cursor, new_cursor)
    return 1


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
    owner = controls.owner_alert_number
    sent = 0
    for result in results:
        if result.unknown:
            continue
        try:
            sent += await _process_rule(c, cfg, owner, result, now)
        except Exception as exc:  # noqa: BLE001 - one rule's failure must not block the others
            logger.warning(
                "health rule processing failed: rule=%s type=%s", result.key, type(exc).__name__
            )
    try:
        sent += await _process_rejected(c, cfg, owner, now)
    except Exception as exc:  # noqa: BLE001 - the rejected rule must not block the others either
        logger.warning(
            "health rule processing failed: rule=%s type=%s",
            RULE_OUTBOUND_REJECTED,
            type(exc).__name__,
        )
    return {**summary, "alerting": "enabled", "messages_sent": sent}
