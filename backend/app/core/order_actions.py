"""Deterministic confirm/cancel/size-change button-tap dispatch — the mutation-safety core (Flow B).

The LLM is NEVER in this path. A button tap is handled deterministically: every branch re-fetches
the order live and ownership-checks via ``resolve_by_gid`` (the only constructor of the
``AuthorizedOrder`` mutation gate, ADR-004) BEFORE any ``tagsAdd``/``orderCancel``/order edit. A
non-owner or unknown gid gets the same non-enumerable refusal with no order detail. Cancel is
two-phase: the first tap only asks "are you sure?", only the confirm tap calls ``orderCancel``, and
a fulfilled/dispatched order refuses. The pre-dispatch size-change Confirm tap re-fetches, re-checks
eligibility (and the owner ``size_change`` switch), and only then runs the order edit; any failure
opens a case and says it could not be done automatically, never claiming the edit happened. Nothing
here ever raises — the signed webhook must still ack 200 (Rule 5.5); mutation/transport errors
degrade to a safe reply.

The address taps follow the same rules: the 'Address is Correct' tap re-fetches, ownership-checks,
checks the live shipping address against the pincode directory and only then adds the
``address-confirmed`` tag (idempotent on a re-tap); a HARD pincode flag sends a prompt with a
review button instead, and the review tap adds ``pincode-review``. A COD Confirm tap also pulls the
address prompt forward (best effort, never breaking the confirm). For a COD order, a Confirm
Address tap that lands before the Confirm Order tap ALSO implicitly confirms the order (C1): it
runs the same confirmed-tag mutation + status transition as the Confirm Order tap (best effort),
so the order leaves ``template_sent`` and its 1-hour reminder is never sent.
"""

import json
import logging
from datetime import UTC, datetime

from app.admin.controls import AdminControls, load_controls
from app.channels.copy import copy_for
from app.channels.shopify_orders import choose_language
from app.channels.whatsapp_config import WhatsAppConfig, load_whatsapp_config
from app.channels.whatsapp_inbound import InboundButton, InboundInteractive
from app.channels.whatsapp_sender import WhatsAppSendError, send_buttons, send_text
from app.core.address_flow import commit_pending_address
from app.core.address_payloads import decode_correct_payload, decode_update_payload
from app.core.address_rules import (
    ADDRESS_CONFIRM_ACTION,
    ADDRESS_CONFIRMED_TAG,
    ADDRESS_UPDATE_ACTION,
)
from app.core.case_alerts import size_change_unknown_outcome_alert_text
from app.core.case_handover import hand_over_to_team
from app.core.health import KIND_RETURN_SCOPE_DENIED, record_event
from app.core.language_switch import stored_language
from app.core.memory import open_conversation
from app.core.order_resolver import resolve_by_gid
from app.core.phone import normalize_phone
from app.core.pincode_check import (
    PINCODE_HARD_TAGS,
    PINCODE_REVIEW_ACTION,
    PINCODE_REVIEW_TAG,
    PincodeResult,
    is_hard,
)
from app.core.pincode_payloads import decode_review_payload, encode_review_payload
from app.core.pincode_sync import check_address
from app.core.return_guard import classify_open_return
from app.core.send_policy import send_decision
from app.core.size_change import (
    SIZE_CHANGE_ACTION,
    SIZE_CHANGED_TAG,
    SizeChangeDecision,
    decide_size_change,
    decode_keep_payload,
    decode_size_payload,
    disposition_for,
    live_lines,
    size_of_variant,
)
from app.core.size_change_flow import prior_size_edit
from app.deps import Container
from app.shopify.errors import ShopifyError, ShopifyGraphQLError, SizeEditError
from app.shopify.models import AuthorizedOrder, Order, ShippingAddress

logger = logging.getLogger("app.core.order_actions")

Event = InboundButton | InboundInteractive

# Parsed payload action -> the order_actions `action` label recorded when its mutation FAILS in the
# outer handler. Only the two actions that actually ATTEMPT a Shopify mutation are audited here; the
# first cancel tap (asks only) and the abort never mutate, so a failure there records nothing.
_MUTATION_AUDIT_ACTION: dict[str, str] = {
    "confirm": "confirm",
    "cancel_confirm": "cancel_requested",
    "size_confirm": SIZE_CHANGE_ACTION,
    "address_ok": ADDRESS_CONFIRM_ACTION,
    "address_update": ADDRESS_UPDATE_ACTION,
    "pincode_review": PINCODE_REVIEW_ACTION,
}


def _shopify_error_detail(exc: ShopifyError) -> str | None:
    """A secret-free audit detail: a GraphQL error's structured messages/codes, else None.

    A transport ShopifyError's raw text is never persisted (it can carry network/URL noise); only
    a ``ShopifyGraphQLError``'s already-structured, secret-free messages/codes become the detail.
    """
    if isinstance(exc, ShopifyGraphQLError):
        return json.dumps({"messages": exc.messages, "codes": list(exc.codes)})
    return None


def _is_dispatched(order: Order) -> bool:
    return order.is_dispatched()


def _has_any_tag(order_tags: tuple[str, ...], wanted: list[str]) -> bool:
    present = {t.strip().lower() for t in order_tags}
    return any(w.strip().lower() in present for w in wanted)


def _parse_payload(payload: str) -> tuple[str, str] | None:
    """(action, gid) or None; action is one of confirm, cancel, cancel_confirm, cancel_abort,
    size_confirm, size_keep, pincode_review, address_ok, address_update.

    The two size prefixes are matched FIRST (the returned gid is the ORDER gid) so a shorter
    cancel/confirm prefix can never shadow them. Two-token cancel prefixes are matched before the
    bare cancel prefix. The gid itself contains ':' so the prefix is stripped whole; the remainder
    must be a real 'gid://...' or the parse fails (a malformed/foreign payload -> generic safe
    reply, never a mutation).
    """
    size_payload = decode_size_payload(payload)
    if size_payload is not None:
        return ("size_confirm", size_payload.order_gid)
    keep_gid = decode_keep_payload(payload)
    if keep_gid is not None:
        return ("size_keep", keep_gid)
    review_gid = decode_review_payload(payload)
    if review_gid is not None:
        return ("pincode_review", review_gid)
    correct_gid = decode_correct_payload(payload)
    if correct_gid is not None:
        return ("address_ok", correct_gid)
    update = decode_update_payload(payload)
    if update is not None:
        return ("address_update", update[1])
    for prefix, action in (
        ("order:cancel:confirm:", "cancel_confirm"),
        ("order:cancel:abort:", "cancel_abort"),
        ("order:confirm:", "confirm"),
        ("order:cancel:", "cancel"),
    ):
        if payload.startswith(prefix):
            gid = payload[len(prefix) :]
            return (action, gid) if gid.startswith("gid://") else None
    return None


def _payload_of(event: Event) -> str:
    return event.payload if isinstance(event, InboundButton) else event.button_id


def _tap_title(event: Event) -> str:
    """The human-readable label the customer tapped -- what shows as their chat bubble. Falls back
    to a neutral fixed label when Meta sent no title (real taps always carry one): NEVER the raw
    payload, which embeds the order gid and would leak it into the chat as a 'customer message'."""
    if isinstance(event, InboundButton):
        return event.button_text or "[button tap]"
    return event.button_title or "[button tap]"


async def _persist_chat_message(c: Container, to: str, role: str, content: str) -> None:
    """Persist one button-tap turn to the ``messages`` table so it shows in the admin chat view.

    ``role`` is ``"user"`` for the customer's tap and ``"assistant"`` for our deterministic reply.
    Keyed on the normalized phone, exactly like ``run_turn`` opens its conversation, so a tap lands
    in the same thread as the customer's typed messages. ``append_message`` stores the row already
    ``answered``, so it is shown (and replayed as history context) but never pulled into a new turn.
    Best-effort: a persistence failure must never break dispatch or the signed webhook's 200 ack.
    """
    phone = normalize_phone(to)
    if phone is None:
        # DPDP right-to-erasure matches the NORMALIZED E.164 phone only; persisting under the raw
        # wa_id would leave an orphan row the erasure endpoint can never delete, so skip instead of
        # falling back to the raw key. An unparseable number is rare and loses only chat visibility.
        logger.warning(
            "button dispatch: chat-view persist skipped (unparseable phone) for a %s message", role
        )
        return
    try:
        conversation_id = await open_conversation(c.conversations, phone)
        await c.conversations.append_message(conversation_id, role, content)
    except Exception as exc:
        # Never log the phone or message content (PII); the exception TYPE alone is enough signal.
        logger.warning(
            "button dispatch: chat-view persist failed for a %s message: type=%s",
            role,
            type(exc).__name__,
        )


async def safe_send_text(c: Container, cfg: WhatsAppConfig, to: str, body: str) -> None:
    """Send a reply, swallowing a transport failure so dispatch never raises.

    The reply is persisted to the chat thread (role='assistant') ONLY AFTER a successful Meta send,
    so a failed send leaves NO orphan panel row. This covers every button-tap reply branch --
    including the no-mutation ones that write no order_actions audit row -- in the admin
    conversation view (Option A, full conversation visibility)."""
    try:
        result = await send_text(c.http, cfg, to, body)
    except WhatsAppSendError:
        logger.warning("button dispatch: reply send failed (transport)")
        return
    if result.ok:
        await _persist_chat_message(c, to, "assistant", body)


async def safe_send_buttons(
    c: Container, cfg: WhatsAppConfig, to: str, body_text: str, buttons: list[tuple[str, str]]
) -> None:
    # Same rationale as safe_send_text -- persist the prompt body (role='assistant') ONLY after a
    # successful send, so the two-phase cancel "are you sure?" prompt is visible but a failed send
    # leaves no orphan row.
    try:
        result = await send_buttons(c.http, cfg, to, body_text, buttons)
    except WhatsAppSendError:
        logger.warning("button dispatch: buttons send failed (transport)")
        return
    if result.ok:
        await _persist_chat_message(c, to, "assistant", body_text)


async def dispatch_button(c: Container, event: Event) -> None:
    """Deterministically handle a confirm/cancel button tap. Never raises."""
    controls = await load_controls(c.config)
    # Kill switch (ADR-002) — the SINGLE source of truth for button taps, mirroring the outbox
    # drain and the inbound conversation path. shadow, an allowlist miss, off, or any unknown mode
    # all suppress: the tap has NO live effect (no resolve, no tagsAdd/orderCancel) AND NO outbound
    # reply — consistent with the drain suppressing those same numbers' templates. Only a "send"
    # decision (live, or an allowlist hit) proceeds to resolve + mutate + reply. Compute it before
    # resolving so a suppressed tap never even re-fetches the order. (The webhook keeps its own
    # off-gate too, defense in depth.)
    if send_decision(controls.send_mode, controls.allowlist_phones, event.wa_id) == "suppress":
        logger.info("button dispatch: suppressed by send policy; no live effect, no reply")
        return
    cfg = await load_whatsapp_config(c.config)
    if cfg is None:
        logger.warning("button dispatch: whatsapp not configured; tap ignored")
        return
    # Record the tap itself as the customer's chat message (role='user') BEFORE parsing/handling,
    # so EVERY tap -- including an unparseable/foreign payload or a no-mutation branch -- is visible
    # in the admin chat view (Option A). The matching reply is persisted centrally by
    # safe_send_text / safe_send_buttons.
    await _persist_chat_message(c, event.wa_id, "user", _tap_title(event))
    # The customer's stored Hindi/English choice wins; else the order's locale, else the default.
    preferred = await stored_language(c.ingest, normalize_phone(event.wa_id))
    default_lang = preferred or controls.default_language

    parsed = _parse_payload(_payload_of(event))
    if parsed is None:
        await safe_send_text(c, cfg, event.wa_id, copy_for("error_fallback", default_lang))
        return
    action, gid = parsed

    lang: str = default_lang  # replaced with the order's language once resolved
    try:
        auth = await resolve_by_gid(c.shopify, event.wa_id, gid)
        if auth is None:
            # Unknown or foreign gid -> the same non-enumerable refusal; NO order detail leaked.
            # Abort is a harmless no-op ack even when unresolved.
            key = "cancel_kept" if action == "cancel_abort" else "not_found"
            await safe_send_text(c, cfg, event.wa_id, copy_for(key, default_lang))
            return
        lang = preferred or choose_language(auth.order.customer_locale, default_lang)

        if action == "confirm":
            await _handle_confirm(c, cfg, event, auth, controls, lang, gid)
        elif action == "cancel":
            await _handle_cancel_request(c, cfg, event, auth, lang, gid)
        elif action == "cancel_confirm":
            await _handle_cancel_confirm(c, cfg, event, auth, controls, lang, gid)
        elif action == "size_confirm":
            await _handle_size_confirm(c, cfg, event, auth, controls, lang, gid)
        elif action == "size_keep":
            await _handle_size_keep(c, cfg, event, auth, lang)
        elif action == "pincode_review":
            await _handle_pincode_review(c, cfg, event, auth, lang, gid)
        elif action == "address_ok":
            await _handle_address_ok(c, cfg, event, auth, controls, lang, gid)
        elif action == "address_update":
            await _handle_address_update(c, cfg, event, auth, controls, lang)
        else:  # cancel_abort
            await safe_send_text(c, cfg, event.wa_id, copy_for("cancel_kept", lang))
    except ShopifyError as exc:
        # A mutation/transport error mid-flow. Audit the ATTEMPTED mutation symmetrically — a
        # FAILED confirm/cancel must leave an order_actions row too, not only successes — covering
        # every ShopifyError subtype (GraphQL + transport), then tell the customer to retry. The
        # cancel handler's own GraphQL branch records-and-returns, so a GraphQL cancel never reaches
        # here (no double-write). Never raise (the webhook must still ack 200).
        logger.warning("button dispatch: shopify error for action=%s", action)
        audit_action = _MUTATION_AUDIT_ACTION.get(action)
        if audit_action is not None:
            await c.ingest.record_order_action(
                gid,
                audit_action,
                event.wa_id,
                event.message_id,
                "error",
                _shopify_error_detail(exc),
            )
        # The address pending row is already spent, so a generic "try again" would mislead.
        if action == "address_update":
            # address_failed promises "our team will help": keep it by opening the case.
            await hand_over_to_team(c, cfg, controls, event.wa_id, lang)
            await safe_send_text(c, cfg, event.wa_id, copy_for("address_failed", lang))
        else:
            await safe_send_text(c, cfg, event.wa_id, copy_for("error_fallback", lang))
    except Exception:
        logger.exception("button dispatch: unexpected error for action=%s", action)
        await safe_send_text(c, cfg, event.wa_id, copy_for("error_fallback", lang))


# The statuses that still "await an answer": a confirm may advance ONLY from these to 'confirmed',
# so it never clobbers an already-answered status (cancel_requested / cancel_reconciling / cancelled
# / already confirmed). Mirrors outbox_drain._AWAITING_ANSWER_STATUSES.
_AWAITING_STATUSES: tuple[str, ...] = ("pending", "template_sent")


async def _confirm_order(
    c: Container,
    auth: AuthorizedOrder,
    controls: AdminControls,
    event: Event,
    gid: str,
) -> bool:
    """Mark the order confirmed: add the confirmed tag, record the ``confirm`` action, and advance
    the mapping status to ``confirmed`` (only from an awaiting status). Returns True when it newly
    added the tag (so the caller pulls the address prompt forward), False otherwise.

    Safety rules:
    - If the live order carries the ``cancel_requested`` tag, do NOTHING (no tag, no status write):
      never confirm an order the customer has asked to cancel.
    - If the confirmed tag is already present, self-heal the mapping status -- advance it to
      'confirmed' ONLY while still awaiting an answer (a prior attempt may have added the tag but
      failed the status write), then return False. advance_mapping_status_from never clobbers a
      later cancel/cancelled status.
    - The status write is always the conditional advance, so a confirm can never overwrite an
      already-answered status.

    The ONLY Shopify mutation here is the ``tagsAdd`` of the confirmed tag -- always driven by a
    deterministic button tap, never the LLM (Critical Rule 2). Shared by the Confirm Order tap
    (``_handle_confirm``) and the implicit confirm on a Confirm Address tap (``_handle_address_ok``,
    C1)."""
    if _has_any_tag(auth.order.tags, controls.tags.cancel_requested):
        return False
    if _has_any_tag(auth.order.tags, controls.tags.confirmed):
        await c.ingest.advance_mapping_status_from(gid, "confirmed", _AWAITING_STATUSES)
        return False
    await c.shopify.add_tags(auth, controls.tags.confirmed)
    await c.ingest.record_order_action(gid, "confirm", event.wa_id, event.message_id, "ok", None)
    await c.ingest.advance_mapping_status_from(gid, "confirmed", _AWAITING_STATUSES)
    return True


async def _implicit_confirm(
    c: Container,
    auth: AuthorizedOrder,
    controls: AdminControls,
    event: Event,
    gid: str,
) -> None:
    """C1 best-effort implicit order confirm on a COD Address-OK tap. A ShopifyError is AUDITED as a
    failed ``confirm`` (symmetry with the dispatcher's _MUTATION_AUDIT_ACTION) but the address
    confirmation still stands -- it must never surface as an Address-OK failure. Any other error is
    logged by type only. Never raises."""
    try:
        await _confirm_order(c, auth, controls, event, gid)
    except ShopifyError as exc:
        logger.warning("implicit order confirm on address-ok failed (shopify error)")
        await c.ingest.record_order_action(
            gid, "confirm", event.wa_id, event.message_id, "error", _shopify_error_detail(exc)
        )
    except Exception as exc:
        logger.warning("implicit order confirm on address-ok failed type=%s", type(exc).__name__)


async def _handle_confirm(
    c: Container,
    cfg: WhatsAppConfig,
    event: Event,
    auth: AuthorizedOrder,
    controls: AdminControls,
    lang: str,
    gid: str,
) -> None:
    order = auth.order
    if order.is_cancelled():
        await safe_send_text(c, cfg, event.wa_id, copy_for("already_cancelled", lang))
        return
    if _has_any_tag(order.tags, controls.tags.cancel_requested):
        # A cancel was already requested on this order: never confirm it. Reply with the accurate
        # cancel-requested message (mirrors the cancel-confirm idempotency reply), not "confirmed".
        await safe_send_text(
            c, cfg, event.wa_id, copy_for("cancel_requested", lang).format(order_name=order.name)
        )
        return
    confirmed_text = copy_for("order_confirmed", lang).format(order_name=order.name)
    # Idempotent re-tap (confirmed tag already present) adds no tag and pulls nothing forward (it
    # may still self-heal the mapping status inside _confirm_order); "your order has been
    # confirmed" is still accurate, so both branches converge on the reply.
    if await _confirm_order(c, auth, controls, event, gid):
        try:
            await c.ingest.set_address_due(gid, datetime.now(UTC))
        except Exception as exc:  # the confirmation already succeeded; scheduling is best effort
            logger.warning("address prompt pull-forward failed type=%s", type(exc).__name__)
    await safe_send_text(c, cfg, event.wa_id, confirmed_text)


async def _handle_address_ok(
    c: Container,
    cfg: WhatsAppConfig,
    event: Event,
    auth: AuthorizedOrder,
    controls: AdminControls,
    lang: str,
    gid: str,
) -> None:
    order = auth.order
    if order.is_cancelled():
        await safe_send_text(c, cfg, event.wa_id, copy_for("already_cancelled", lang))
        return
    address = order.shipping_address
    result = await _pincode_check_fail_open(c, address) if address is not None else None
    if address is not None and result is not None and is_hard(result.status):
        # A hard flag is never confirmed by this tap: offer the review button instead.
        await safe_send_buttons(
            c,
            cfg,
            event.wa_id,
            _pincode_prompt(result, address, lang),
            [(encode_review_payload(gid), copy_for("pincode_review_title", lang))],
        )
        return
    confirmed_text = copy_for("address_confirmed", lang).format(order_name=order.name)
    if _has_any_tag(order.tags, [ADDRESS_CONFIRMED_TAG]):
        # Idempotent re-tap: the address tag is already on the live order, so no second ADDRESS
        # mutation. Still attempt the COD-only implicit order confirm (C1) FIRST: a prior Address-OK
        # tap may have added the address tag but failed the order confirm, so this re-tap is the
        # retry/self-heal path. _confirm_order is idempotent (self-heals the status when the
        # confirmed tag is already present; adds it when a prior attempt did not).
        if order.is_cod_by_gateway():
            await _implicit_confirm(c, auth, controls, event, gid)
        await safe_send_text(c, cfg, event.wa_id, confirmed_text)
        return
    await c.shopify.add_tags(auth, [ADDRESS_CONFIRMED_TAG])
    await c.ingest.record_order_action(
        gid, ADDRESS_CONFIRM_ACTION, event.wa_id, event.message_id, "ok", None
    )
    if order.is_cod_by_gateway():
        # C1: a Confirm Address tap that lands BEFORE the Confirm Order tap implicitly confirms the
        # order too (COD only). This moves the mapping off 'template_sent' exactly as a Confirm
        # Order tap does, so the 1-hour reminder is never queued/sent for it. The confirmed tag is
        # the same deterministic button-tap tagsAdd the Confirm Order tap uses -- never the LLM.
        await _implicit_confirm(c, auth, controls, event, gid)
    await safe_send_text(c, cfg, event.wa_id, confirmed_text)


async def _pincode_check_fail_open(c: Container, address: ShippingAddress) -> PincodeResult | None:
    """The directory check for the "Address is Correct" tap, or None on a store error (for example
    the migration not applied): fail OPEN, logged by exception type only; the sweep flags later."""
    try:
        return await check_address(c.ingest, address)
    except Exception as exc:
        logger.warning("address-ok pincode check failed type=%s", type(exc).__name__)
        return None


def _pincode_prompt(result: PincodeResult, address: ShippingAddress, lang: str) -> str:
    """The hard-flag prompt. Any missing part (zip, city, expected place/state) falls back to the
    generic wording, so the customer never reads "None" or a sentence with a hole in it."""
    pincode = (address.zip or "").strip()
    city = (address.city or "").strip()
    if not pincode:
        return copy_for("pincode_tap_prompt_generic", lang)
    if result.status == "invalid":
        return copy_for("pincode_tap_prompt_invalid", lang).format(pincode=pincode)
    if result.expected_place and result.expected_state and city:
        return copy_for("pincode_tap_prompt", lang).format(
            pincode=pincode, place=result.expected_place, state=result.expected_state, city=city
        )
    return copy_for("pincode_tap_prompt_generic", lang)


async def _handle_pincode_review(
    c: Container,
    cfg: WhatsAppConfig,
    event: Event,
    auth: AuthorizedOrder,
    lang: str,
    gid: str,
) -> None:
    """The "Address is correct" review tap: tag the order for the team. ``gid`` is only trusted
    because resolve_by_gid already ownership-checked it. A ShopifyError propagates to the
    dispatcher.

    Mutates only while the live order still carries a pincode flag tag and is not dispatched;
    otherwise the same "noted" reply goes out with no tag and no stamp (harmless and
    non-enumerating). A re-tap on an already reviewed order re-stamps the review (idempotent) so
    an earlier failed stamp cannot leave the order in the warning flow."""
    order = auth.order
    if order.is_cancelled():
        await safe_send_text(c, cfg, event.wa_id, copy_for("already_cancelled", lang))
        return
    done_text = copy_for("pincode_review_done", lang).format(order_name=order.name)
    if _is_dispatched(order) or not _has_any_tag(order.tags, list(PINCODE_HARD_TAGS)):
        await safe_send_text(c, cfg, event.wa_id, done_text)
        return
    if _has_any_tag(order.tags, [PINCODE_REVIEW_TAG]):
        await c.ingest.mark_pincode_review(gid, datetime.now(UTC))
        await safe_send_text(c, cfg, event.wa_id, done_text)
        return
    await c.shopify.add_tags(auth, [PINCODE_REVIEW_TAG])
    await c.ingest.mark_pincode_review(gid, datetime.now(UTC))
    await c.ingest.record_order_action(
        gid, PINCODE_REVIEW_ACTION, event.wa_id, event.message_id, "ok", None
    )
    await safe_send_text(c, cfg, event.wa_id, done_text)


async def _handle_address_update(
    c: Container,
    cfg: WhatsAppConfig,
    event: Event,
    auth: AuthorizedOrder,
    controls: AdminControls,
    lang: str,
) -> None:
    """The deterministic "Yes, update address" tap. A ShopifyError propagates to the dispatcher."""
    decoded = decode_update_payload(_payload_of(event))
    if decoded is None:
        # Defensive type-narrowing only: we reach here because _parse_payload already decoded it.
        await safe_send_text(c, cfg, event.wa_id, copy_for("error_fallback", lang))
        return
    outcome = await commit_pending_address(
        c.shopify, c.ingest, auth, decoded[0], event.wa_id, event.message_id, lang
    )
    if outcome.handoff:
        await hand_over_to_team(c, cfg, controls, event.wa_id, lang)
    await safe_send_text(c, cfg, event.wa_id, outcome.text)


async def _handle_cancel_request(
    c: Container,
    cfg: WhatsAppConfig,
    event: Event,
    auth: AuthorizedOrder,
    lang: str,
    gid: str,
) -> None:
    await ask_cancel_confirmation(c, cfg, event.wa_id, auth, lang, gid)


def is_cancel_eligible(order: Order) -> bool:
    """Not cancelled, Cash on Delivery by Shopify's own gateway, and not yet dispatched."""
    return not order.is_cancelled() and order.is_cod_by_gateway() and not _is_dispatched(order)


async def ask_cancel_confirmation(
    c: Container,
    cfg: WhatsAppConfig,
    wa_id: str,
    auth: AuthorizedOrder,
    lang: str,
    gid: str,
    *,
    named: bool = False,
) -> None:
    """Re-check cancel eligibility on the live ``auth.order`` and, if eligible, send the two-phase
    "are you sure?" buttons; otherwise send the matching refusal. NEVER mutates -- the only cancel
    mutation is the later ``order:cancel:confirm:{gid}`` tap. Shared by the Cancel-button tap and
    a typed "cancel" (core.cancel_offer). ``named`` (typed cancel only) uses the ``*_named`` copy
    that states the order name, since no button message identifies the order there."""
    order = auth.order

    def text(key: str) -> str:
        if named:
            return copy_for(f"{key}_named", lang).format(order_name=order.name)
        return copy_for(key, lang)

    if order.is_cancelled():
        await safe_send_text(c, cfg, wa_id, text("already_cancelled"))
        return
    if not order.is_cod_by_gateway():
        # Only Cash on Delivery orders are cancellable at all -- a prepaid order refuses here
        # regardless of dispatch status (owner decision, 2026-08-21). Trust ONLY Shopify's payment
        # gateway, never the app-writable "cod" tag (is_cod_by_gateway; security review 2026-08-22).
        await safe_send_text(c, cfg, wa_id, text("cancel_not_available_prepaid"))
        return
    if _is_dispatched(order):
        # Cancel-before-dispatch only: a shipped order cannot be cancelled here (handoff).
        await safe_send_text(c, cfg, wa_id, text("cancel_too_late"))
        return
    # Two-phase: the first tap ONLY asks. No mutation until the confirm tap.
    await safe_send_buttons(
        c,
        cfg,
        wa_id,
        text("cancel_are_you_sure"),
        [
            (f"order:cancel:confirm:{gid}", copy_for("cancel_yes_title", lang)),
            (f"order:cancel:abort:{gid}", copy_for("cancel_no_title", lang)),
        ],
    )


async def _handle_cancel_confirm(
    c: Container,
    cfg: WhatsAppConfig,
    event: Event,
    auth: AuthorizedOrder,
    controls: AdminControls,
    lang: str,
    gid: str,
) -> None:
    order = auth.order
    if order.is_cancelled():
        await safe_send_text(c, cfg, event.wa_id, copy_for("already_cancelled", lang))
        return
    if not order.is_cod_by_gateway():
        # Independent re-check, same as _handle_cancel_request: a prepaid order must never be
        # cancelled even if a confirm-tap payload somehow reached this handler directly (owner
        # decision, 2026-08-21). This is the actual mutation gate -- the check here is the one
        # that matters most, so it too trusts ONLY Shopify's payment gateway, never the
        # app-writable "cod" tag (is_cod_by_gateway; security review 2026-08-22).
        await safe_send_text(c, cfg, event.wa_id, copy_for("cancel_not_available_prepaid", lang))
        return
    if _is_dispatched(order):
        await safe_send_text(c, cfg, event.wa_id, copy_for("cancel_too_late", lang))
        return
    if _has_any_tag(order.tags, controls.tags.cancel_requested):
        # The provisional tag is already on the order: a prior tap requested the (async)
        # orderCancel which has not yet reflected as cancelledAt. Do NOT fire a second
        # orderCancel — confirm the pending state instead (idempotency).
        await safe_send_text(
            c, cfg, event.wa_id, copy_for("cancel_requested", lang).format(order_name=order.name)
        )
        return
    # Advance state BEFORE the (async) orderCancel: write the provisional tag + mapping status
    # FIRST, so a racing second tap's live re-fetch sees the marker (above) and refuses a duplicate
    # orderCancel. If cancel_order then fails, the order stays cancel_requested (the customer is
    # told cancel_failed / retry); the reconcile job leaves it alone until Shopify confirms
    # cancelledAt, and only then applies the final `cancelled` tag.
    await _add_tags_best_effort(c, auth, controls.tags.cancel_requested)
    await c.ingest.set_mapping_status(gid, "cancel_requested")
    try:
        await c.shopify.cancel_order(auth)
    except ShopifyGraphQLError as exc:
        errors_json = json.dumps({"messages": exc.messages, "codes": list(exc.codes)})
        await c.ingest.record_order_action(
            gid, "cancel_requested", event.wa_id, event.message_id, "error", errors_json
        )
        await safe_send_text(c, cfg, event.wa_id, copy_for("cancel_failed", lang))
        return
    await c.ingest.record_order_action(
        gid, "cancel_requested", event.wa_id, event.message_id, "ok", None
    )
    await safe_send_text(
        c, cfg, event.wa_id, copy_for("cancel_requested", lang).format(order_name=order.name)
    )


async def _handle_size_confirm(
    c: Container,
    cfg: WhatsAppConfig,
    event: Event,
    auth: AuthorizedOrder,
    controls: AdminControls,
    lang: str,
    gid: str,
) -> None:
    """Apply a confirmed pre-dispatch size change, re-checking everything against the fresh live
    order. The only mutation point. Any failed re-check opens a case and says it could not be done
    automatically -- it never claims the edit happened. ``auth.order`` is the live re-fetch."""
    order = auth.order
    payload = decode_size_payload(_payload_of(event))
    if payload is None:
        # Defensive type-narrowing only: we reach size_confirm precisely because _parse_payload
        # already decoded this same payload, so a re-decode cannot return None here. (The removed
        # `payload.order_gid != gid` check was dead -- `gid` is parsed FROM this payload's order
        # gid, so they are always equal; a foreign order is caught by resolve_by_gid, not here.)
        await safe_send_text(c, cfg, event.wa_id, copy_for("error_fallback", lang))
        return
    if controls.size_change != "on":
        # The owner turned the feature off between the offer and this tap (re-checked here, like
        # the drain re-checks the size_change switch): refuse to mutate, hand to the team, say it
        # could not be done automatically.
        await _size_change_case(c, cfg, event, controls, gid, lang, "disabled", None)
        return
    if order.is_cancelled():
        await safe_send_text(c, cfg, event.wa_id, copy_for("already_cancelled", lang))
        return
    if _has_any_tag(order.tags, [SIZE_CHANGED_TAG]):
        # Idempotent re-tap: the live order already carries the tag -> no second edit.
        await safe_send_text(c, cfg, event.wa_id, copy_for("size_change_already", lang))
        return
    line = next((ln for ln in live_lines(order) if ln.gid == payload.line_gid), None)
    if line is None or line.variant_gid != payload.old_variant_gid:
        # The line was swapped out already, or no longer holds the old variant -> nothing to do.
        await safe_send_text(c, cfg, event.wa_id, copy_for("size_change_already", lang))
        return
    if line.product_gid is None:
        await _size_change_case(c, cfg, event, controls, gid, lang, "no_size_option", None)
        return
    try:
        variants = await c.shopify.get_product_variants(line.product_gid)
    except ShopifyError as exc:
        logger.warning("size-change tap: variants read failed type=%s", type(exc).__name__)
        await _size_change_case(
            c,
            cfg,
            event,
            controls,
            gid,
            lang,
            "read_failed",
            None,
            detail=_shopify_error_detail(exc),
        )
        return
    target = next((v for v in variants if v.gid == payload.new_variant_gid), None)
    requested_size = size_of_variant(target) if target is not None else None
    prior = await prior_size_edit(c.ingest, gid)
    decision = (
        decide_size_change(order, line, requested_size, variants, prior)
        if requested_size is not None
        else SizeChangeDecision("size_unavailable")
    )
    disposition = disposition_for(decision.reason)
    if disposition == "too_late":
        await safe_send_text(c, cfg, event.wa_id, copy_for("size_change_too_late", lang))
        return
    if disposition == "cancelled":
        await safe_send_text(c, cfg, event.wa_id, copy_for("already_cancelled", lang))
        return
    if disposition == "same_size":
        await safe_send_text(c, cfg, event.wa_id, copy_for("size_change_already", lang))
        return
    if decision.reason == "already_changed":
        # The cheap early check (prior_size_edit) found a started/ok row for this order whose tag
        # is not yet on the live order -- a prior/concurrent edit already owns the one allowed
        # attempt. Say it is already changed; do NOT open a new case, claim, or edit again (the
        # first attempt's own failure path, if any, already handed over). Mirrors a losing claim.
        await safe_send_text(c, cfg, event.wa_id, copy_for("size_change_already", lang))
        return
    if (
        decision.reason != "ok"
        or decision.target is None
        or line.variant_gid is None
        or decision.target.gid != payload.new_variant_gid
        or order.total is None
    ):
        # Any failed re-check: stock gone, price changed, a prior edit, the target variant vanished
        # or the total can no longer be guarded. Open a case; never claim the edit happened.
        reason = decision.reason if decision.reason != "ok" else "price_differs"
        await _size_change_case(c, cfg, event, controls, gid, lang, reason, requested_size)
        return

    # Reverse rule (sub-project C): a Shopify return opened between the offer and this tap makes a
    # size change mutually exclusive with it -- refuse BEFORE the mutation (the deterministic
    # button-only mutation rule is preserved; this only adds a block). Same shared classifier +
    # fail-closed policy as the exchange surfaces: an OPEN return, an UNAVAILABLE read (throttle /
    # transport / unreadable-null order), OR a read_returns SCOPE DENIAL all refuse and NO mutation
    # happens. A scope denial additionally records an owner-visible scope-loss event.
    return_status = await classify_open_return(c.shopify, gid)
    if return_status in ("open", "unavailable", "scope_denied"):
        if return_status == "scope_denied":
            # Fail closed on a missing read_returns scope AND record a durable, owner-visible event
            # ONCE per tap under the non-turn KIND_RETURN_SCOPE_DENIED so the scope loss is
            # traceable without polluting the turn_degraded alert (security M5).
            logger.warning("size-change tap: read_returns scope denied -- failing closed")
            await record_event(
                c,
                KIND_RETURN_SCOPE_DENIED,
                "size_change_return_scope_denied",
                severity="warning",
            )
        # On refusal, OPEN A CASE / hand off (mirrors address_failed / _size_change_case): the
        # customer is told we cannot change the size and the team will help, so the promise is kept.
        # The message differs by classification -- the OPEN variant may say a return is open; the
        # UNAVAILABLE / SCOPE-DENIED variant is NEUTRAL (state unknown or unreadable, so it must not
        # claim an open return). Still BEFORE claim_size_edit, so no claim is made and no edit
        # happens; a re-tap repeats the same refusal and hand_over_to_team merges into the one open
        # case (no second page).
        logger.info("size-change tap: declined (reverse rule) classification=%s", return_status)
        refusal_reason = "open_return" if return_status == "open" else "return_check_unavailable"
        refusal_message_key = (
            "size_change_blocked_open_return"
            if return_status == "open"
            else "size_change_blocked_unavailable"
        )
        await _size_change_case(
            c,
            cfg,
            event,
            controls,
            gid,
            lang,
            refusal_reason,
            None,
            message_key=refusal_message_key,
        )
        return

    # Eligible. Atomically claim the single allowed edit for this order (inserts `started`) BEFORE
    # the mutation, backed by the partial unique index ux_order_actions_size_change_started (one
    # `started` row per order for the size-change action, security Medium #1, owner-approved
    # 2026-12-12): of two concurrent Confirm taps EXACTLY one wins -- claim_size_edit returns True
    # only for the caller whose INSERT landed. prior_size_edit remains the cheap early check
    # upstream. It RAISES if the claim cannot be made (e.g. the index is absent on an older DB), so
    # the caller fails closed and opens a case -- never a silent double-edit.
    try:
        claimed = await c.ingest.claim_size_edit(gid, event.wa_id, event.message_id)
    except Exception:
        # The claim could not be made (e.g. the atomic index is absent on an older DB, or a store
        # error). Fail closed -- never risk a silent double-edit -- and open a case.
        logger.exception("size-change tap: claim failed; failing closed to a case")
        await _size_change_case(c, cfg, event, controls, gid, lang, "claim_failed", None)
        return
    if not claimed:
        # A concurrent/earlier tap already claimed the one edit -> say it is already being applied;
        # the loser must NOT edit, open a case, or send a failure message.
        await safe_send_text(c, cfg, event.wa_id, copy_for("size_change_already", lang))
        return
    try:
        await c.shopify.edit_order_variant(
            auth,
            old_variant_gid=line.variant_gid,
            new_variant_gid=decision.target.gid,
            quantity=line.live_quantity,
            expected_total=order.total,
        )
    except SizeEditError as exc:
        logger.warning("size-change tap: edit refused reason=%s", exc.reason)
        await c.ingest.record_order_action(
            gid,
            SIZE_CHANGE_ACTION,
            event.wa_id,
            event.message_id,
            "error",
            json.dumps({"reason": exc.reason}),
        )
        await hand_over_to_team(c, cfg, controls, event.wa_id, lang)
        await safe_send_text(c, cfg, event.wa_id, copy_for("size_change_failed", lang))
        return
    except ShopifyError as exc:
        # A GraphQL userError means the edit definitely did NOT commit; a TRANSPORT error (timeout
        # etc.) has an UNKNOWN outcome -- it may or may not have committed. Either way fail closed
        # (the `started` row blocks a retry) and never re-fetch or retry; only the owner alert text
        # differs: for the unknown case, page the owner to VERIFY the order in Shopify admin.
        transport = not isinstance(exc, ShopifyGraphQLError)
        logger.warning(
            "size-change tap: edit failed type=%s transport=%s", type(exc).__name__, transport
        )
        await c.ingest.record_order_action(
            gid,
            SIZE_CHANGE_ACTION,
            event.wa_id,
            event.message_id,
            "error",
            _shopify_error_detail(exc),
        )
        owner_text = size_change_unknown_outcome_alert_text(order.name) if transport else None
        await hand_over_to_team(c, cfg, controls, event.wa_id, lang, owner_alert_text=owner_text)
        await safe_send_text(c, cfg, event.wa_id, copy_for("size_change_failed", lang))
        return
    except Exception:
        # An UNEXPECTED non-Shopify error after `started` (a bug, not a known Shopify failure).
        # Caught HERE rather than in dispatch_button's catch-all so it is audited and a case opens;
        # the `started` row remains, so a retry stays blocked (fail closed).
        logger.exception("size-change tap: unexpected error during edit")
        await _size_change_case(c, cfg, event, controls, gid, lang, "unexpected_error", None)
        return
    # The edit is COMMITTED. From here the bookkeeping is best-effort: a failure must never turn a
    # committed edit into a customer-facing failure -- record `ok` + tag, swallowing any error, and
    # always confirm with size_change_done.
    await _record_size_change_committed(c, auth, event, gid)
    new_size = size_of_variant(decision.target) or requested_size or ""
    await safe_send_text(
        c,
        cfg,
        event.wa_id,
        copy_for("size_change_done", lang).format(
            order=order.name, product=line.title, new=new_size
        ),
    )


async def _record_size_change_committed(
    c: Container, auth: AuthorizedOrder, event: Event, gid: str
) -> None:
    """Best-effort bookkeeping AFTER a successful ``orderEditCommit``: record the ``ok`` audit row
    and add the size-changed tag. The edit already stands, so any failure here only warns and must
    never undo the confirmation -- the customer still gets ``size_change_done``."""
    try:
        await c.ingest.record_order_action(
            gid, SIZE_CHANGE_ACTION, event.wa_id, event.message_id, "ok", None
        )
    except Exception:
        logger.warning("size-change tap: post-commit 'ok' audit write failed (edit stands)")
    await _add_tags_best_effort(c, auth, [SIZE_CHANGED_TAG])


async def _handle_size_keep(
    c: Container,
    cfg: WhatsAppConfig,
    event: Event,
    auth: AuthorizedOrder,
    lang: str,
) -> None:
    """A Keep tap: no mutation. If the order already carries the size-changed tag (the swap was
    already applied, e.g. a Confirm landed first), say so rather than the misleading 'your order
    stays exactly as it is'."""
    if _has_any_tag(auth.order.tags, [SIZE_CHANGED_TAG]):
        await safe_send_text(c, cfg, event.wa_id, copy_for("size_change_already", lang))
        return
    await safe_send_text(c, cfg, event.wa_id, copy_for("size_change_kept", lang))


async def _size_change_case(
    c: Container,
    cfg: WhatsAppConfig,
    event: Event,
    controls: AdminControls,
    gid: str,
    lang: str,
    reason: str,
    size: str | None,
    *,
    detail: str | None = None,
    message_key: str | None = None,
) -> None:
    """Record the failed size change, hand the customer to the team, and send the safe reply.

    ``message_key`` overrides the customer reply with a specific copy key (e.g. the open-return
    reverse-rule refusal variants); otherwise the generic size_change_unavailable/size_change_failed
    copy is used."""
    await c.ingest.record_order_action(
        gid,
        SIZE_CHANGE_ACTION,
        event.wa_id,
        event.message_id,
        "error",
        detail if detail is not None else json.dumps({"reason": reason}),
    )
    await hand_over_to_team(c, cfg, controls, event.wa_id, lang)
    if message_key is not None:
        await safe_send_text(c, cfg, event.wa_id, copy_for(message_key, lang))
    elif reason == "size_unavailable" and size is not None:
        await safe_send_text(
            c, cfg, event.wa_id, copy_for("size_change_unavailable", lang).format(new=size)
        )
    else:
        await safe_send_text(c, cfg, event.wa_id, copy_for("size_change_failed", lang))


async def _add_tags_best_effort(c: Container, auth: AuthorizedOrder, tags: list[str]) -> None:
    try:
        await c.shopify.add_tags(auth, tags)
    except ShopifyError:
        logger.warning("button dispatch: provisional cancel tag failed (cancel already requested)")
