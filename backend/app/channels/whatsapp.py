import hmac
import json
import logging
import time
from collections.abc import Sequence
from typing import Any

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse, PlainTextResponse

from app.channels.whatsapp_config import load_whatsapp_config
from app.channels.whatsapp_image_intake import handle_inbound_image
from app.channels.whatsapp_inbound import (
    InboundButton,
    InboundImage,
    InboundInteractive,
    InboundText,
    InboundVideo,
    extract_events,
    extract_statuses,
)
from app.channels.whatsapp_signature import verify_meta_hmac
from app.channels.whatsapp_video_intake import video_receipt_event
from app.config.crypto import VaultError
from app.core.apply_status import apply_delivery_status
from app.core.conversation import MAX_SIBLINGS, TURN_TIMEOUT_SECONDS, run_turn
from app.core.greeting_menu import parse_menu_row_id
from app.core.health import classify_failure, record_event
from app.core.order_actions import dispatch_button
from app.core.timing import timed
from app.deps import get_container

logger = logging.getLogger("app.channels.whatsapp")

router = APIRouter()

MAX_WEBHOOK_BODY_BYTES = 1_048_576

# Send modes in which a confirm/cancel button tap is dispatched. off/unset/corrupt = the bot is
# disabled and a tap does nothing (matches run_turn's own off-gate). The value is read raw here so
# channels/ stays admin-free (fastapi-layering); an unset or unrecognized value fails safe to
# disabled because it is simply not in this whitelist.
_ACTIVE_SEND_MODES: tuple[str, ...] = ("shadow", "allowlist", "live")


def _ascii_compare(expected: str, provided: str) -> bool:
    try:
        provided_bytes = provided.encode("ascii")
    except UnicodeEncodeError:
        return False
    return hmac.compare_digest(expected.encode("ascii"), provided_bytes)


@router.get("/webhook/whatsapp")
async def verify_webhook(request: Request) -> Response:
    # Fail closed if a stored secret can't be decrypted (rotated/corrupt master key).
    try:
        cfg = await load_whatsapp_config(get_container().config)
    except VaultError:
        return PlainTextResponse("forbidden", status_code=403)
    if cfg is None:
        return PlainTextResponse("forbidden", status_code=403)
    mode = request.query_params.get("hub.mode")
    token = request.query_params.get("hub.verify_token", "")
    challenge = request.query_params.get("hub.challenge")
    if mode == "subscribe" and challenge is not None and _ascii_compare(cfg.verify_token, token):
        return PlainTextResponse(challenge, status_code=200)
    return PlainTextResponse("forbidden", status_code=403)


def _group_new_texts(
    events: Sequence[Any], new_flags: Sequence[bool]
) -> tuple[dict[int, list[InboundText]], set[int]]:
    """Group the NEW text events of each sender (by wa_id, arrival order) into chunks of at most
    1 + MAX_SIBLINGS. Returns ({index of a chunk's first text: its sibling events}, {indexes of
    the siblings, which are handled by the first text's turn instead of their own})."""
    by_sender: dict[str, list[int]] = {}
    for index, event in enumerate(events):
        if new_flags[index] and isinstance(event, InboundText):
            by_sender.setdefault(event.wa_id, []).append(index)
    group_siblings: dict[int, list[InboundText]] = {}
    grouped_away: set[int] = set()
    size = 1 + MAX_SIBLINGS
    for indexes in by_sender.values():
        for start in range(0, len(indexes), size):
            chunk = indexes[start : start + size]
            if len(chunk) > 1:
                group_siblings[chunk[0]] = [events[i] for i in chunk[1:]]
                grouped_away.update(chunk[1:])
    return group_siblings, grouped_away


@router.post("/webhook/whatsapp")
async def receive_webhook(request: Request) -> Response:
    async with timed("webhook_total"):
        return await _handle_webhook(request)


async def _handle_webhook(request: Request) -> Response:
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            too_big = int(declared) > MAX_WEBHOOK_BODY_BYTES
        except ValueError:
            too_big = False
        if too_big:
            return PlainTextResponse("payload too large", status_code=413)
    raw = await request.body()
    if len(raw) > MAX_WEBHOOK_BODY_BYTES:
        return PlainTextResponse("payload too large", status_code=413)

    c = get_container()
    # Fail closed if a stored secret can't be decrypted (rotated/corrupt master key).
    try:
        cfg = await load_whatsapp_config(c.config)
    except VaultError:
        return PlainTextResponse("forbidden", status_code=403)
    if cfg is None or not verify_meta_hmac(
        raw, request.headers.get("X-Hub-Signature-256"), cfg.app_secret
    ):
        return PlainTextResponse("forbidden", status_code=403)

    try:
        payload = json.loads(raw)
    except (ValueError, RecursionError):
        return JSONResponse({"ok": True, "ignored": True})
    if not isinstance(payload, dict):
        return JSONResponse({"ok": True, "ignored": True})

    # Tenant guard fails CLOSED: only messages from a change whose metadata
    # phone_number_id is present, a str, and equal to ours are extracted. Meta may
    # batch several messages into one delivery, so every message is processed and
    # deduped independently -- dropping any (and still 200-acking) is permanent
    # data loss, since Meta will not retry an acked delivery.
    events = extract_events(payload, expected_phone_number_id=cfg.phone_number_id)

    # ONE budget for the whole delivery, computed BEFORE the status loop below so that loop is
    # bounded too: extract_statuses can return an unbounded list from a large delivery, and the
    # status loop runs before the no-events early return, so without a ceiling here it could run
    # unbounded ahead of (and outside) the events loop's own budget check.
    deadline = time.monotonic() + TURN_TIMEOUT_SECONDS

    # Delivery/read status callbacks arrive in their OWN deliveries (no messages), so this must
    # run BEFORE the no-events early return below, or a status-only webhook would never be
    # processed. Same tenant guard as extract_events; each apply is wrapped so a status-
    # processing failure never fails the signed webhook's 200 ack (same discipline applied to
    # dispatch_button below). Budget-checked per iteration (matching the events loop) so an
    # oversized delivery logs+stops rather than running unbounded.
    statuses = extract_statuses(payload, expected_phone_number_id=cfg.phone_number_id)
    status_failure_recorded = False  # one health event per request, however many statuses fail
    for index, status in enumerate(statuses):
        if deadline - time.monotonic() <= 0:
            logger.warning(
                "request budget spent; skipping %s remaining delivery status(es)",
                len(statuses) - index,
            )
            break
        try:
            await apply_delivery_status(c, cfg, status)
        except Exception as exc:
            logger.exception("delivery-status processing failed; webhook still acks 200")
            if not status_failure_recorded:
                status_failure_recorded = True
                await record_event(c, classify_failure(exc), "whatsapp_status_apply")

    if not events:
        return JSONResponse({"ok": True, "ignored": True})

    # Resolve the button kill-switch once per delivery, and only when a tap is actually present,
    # so a text-only delivery never pays for the extra config read.
    has_button = any(isinstance(e, (InboundButton, InboundInteractive)) for e in events)
    button_send_mode = await c.config.get_plain("send_mode") if has_button else None

    results: list[dict[str, Any]] = []
    image_failure_recorded = False
    button_failure_recorded = False
    processed = 0
    duplicate = 0
    # The shared per-delivery budget (`deadline`) is computed above, before the status loop, and
    # is not one per turn: Meta batches several messages into a single webhook, so a per-turn
    # ceiling let an N-message batch run for N x the ceiling with nothing capping the request
    # itself. Every event is still recorded and acked below, so a loop that stops early leaves
    # nothing unacknowledged to Meta.
    # Dedupe every event first (is_new False events are never processed), then group the NEW texts
    # of each sender: a customer's burst is often delivered in ONE webhook, and it must be
    # answered with one reply, not one debounce + reply per message. The group's first text runs
    # ONE turn carrying the rest as siblings; the siblings are not run separately. A group is at
    # most 1 + MAX_SIBLINGS texts -- overflow forms further groups, so no message is dropped.
    # If a dedupe call raises for event k, events 0..k-1 are already recorded as seen, so they are
    # still processed below and only THEN is the original error re-raised (the webhook fails for
    # this delivery as before; Meta's retry reaches event k onwards, never silently losing 0..k-1).
    new_flags: list[bool] = []
    dedupe_error: Exception | None = None
    for e in events:
        try:
            new_flags.append(await c.messages.record_if_new(e.message_id))
        except Exception as exc:
            dedupe_error = exc
            break
    group_siblings, grouped_away = _group_new_texts(events[: len(new_flags)], new_flags)
    for index, event in enumerate(events[: len(new_flags)]):
        is_new = new_flags[index]
        if is_new:
            processed += 1
            if index in grouped_away:
                pass
            elif isinstance(event, InboundText):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    logger.warning(
                        "request budget spent; skipping conversation turn for %s remaining "
                        "message(s) in this delivery",
                        len(events) - processed + 1,
                    )
                else:
                    siblings = group_siblings.get(index)
                    if siblings:
                        await run_turn(c, event, budget_seconds=remaining, siblings=siblings)
                    else:
                        await run_turn(c, event, budget_seconds=remaining)
            elif isinstance(event, InboundImage):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    logger.warning(
                        "request budget spent; skipping image turn for %s remaining "
                        "message(s) in this delivery",
                        len(events) - processed + 1,
                    )
                else:
                    try:
                        synthesized = await handle_inbound_image(c, cfg, event, remaining)
                    except Exception as exc:
                        # handle_inbound_image is documented as never-raising, but an
                        # infrastructure failure (a DB pool error inside active_llm, a
                        # urlsplit ValueError on a malformed Meta URL) is not one of the
                        # cases it explicitly guards -- a tap/turn must never 500 the signed
                        # webhook (matches dispatch_button's own posture below).
                        logger.exception(
                            "image intake failed unexpectedly; webhook still acks 200 for %s",
                            event.message_id,
                        )
                        if not image_failure_recorded:
                            image_failure_recorded = True
                            await record_event(c, classify_failure(exc), "whatsapp_image_intake")
                    else:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            logger.warning(
                                "request budget spent after image intake; skipping "
                                "conversation turn for %s",
                                event.message_id,
                            )
                        else:
                            await run_turn(c, synthesized, budget_seconds=remaining)
            elif isinstance(event, InboundVideo):
                # No download here (up to 16 MB): the turn gets a receipt marker and the
                # conversation engine records a pending media row for the media_fetch job.
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    logger.warning(
                        "request budget spent; skipping video turn for %s", event.message_id
                    )
                else:
                    await run_turn(c, video_receipt_event(event), budget_seconds=remaining)
            elif isinstance(event, InboundInteractive) and (
                menu_choice := parse_menu_row_id(event.button_id)
            ) is not None:
                # A greeting-menu row tap (spec 2026-12-09): a normal conversation turn whose
                # topic the customer chose, so it is routed deterministically, never via the LLM
                # router. run_turn applies the send_mode kill switch itself.
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    logger.warning(
                        "request budget spent; skipping menu tap %s", event.message_id
                    )
                else:
                    tapped = InboundText(
                        message_id=event.message_id,
                        wa_id=event.wa_id,
                        text=event.button_title or menu_choice,
                        timestamp=event.timestamp,
                    )
                    await run_turn(c, tapped, budget_seconds=remaining, menu_choice=menu_choice)
            elif isinstance(event, (InboundButton, InboundInteractive)):
                # Deterministic confirm/cancel dispatch (order:confirm/cancel -> tagsAdd/
                # orderCancel). NO LLM. A tap is processed even for a paused/handed-off
                # conversation. Gated on the kill switch: only shadow/allowlist/live dispatch.
                if button_send_mode in _ACTIVE_SEND_MODES:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        logger.warning(
                            "request budget spent; skipping button dispatch for %s",
                            event.message_id,
                        )
                    else:
                        try:
                            await dispatch_button(c, event)
                        except Exception as exc:
                            # dispatch_button self-guards, but a tap must never 500 the signed
                            # webhook (Rule 5.5) -- swallow and still ack 200.
                            logger.exception("button dispatch failed; webhook still acks 200")
                            if not button_failure_recorded:
                                button_failure_recorded = True
                                await record_event(
                                    c, classify_failure(exc), "whatsapp_button_dispatch"
                                )
        else:
            duplicate += 1
        results.append(
            {
                "message_id": event.message_id,
                "duplicate": not is_new,
                "event_type": type(event).__name__,
            }
        )

    if dedupe_error is not None:
        raise dedupe_error

    return JSONResponse(
        {"ok": True, "processed": processed, "duplicate": duplicate, "results": results}
    )
