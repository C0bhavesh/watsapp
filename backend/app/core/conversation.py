"""The Phase 4 conversation engine -- turns one fresh inbound WhatsApp text into a persisted,
conditionally-sent reply.

Lives in ``core/``, not ``channels/``, so ``channels/whatsapp.py`` stays limited to webhook
parsing/HMAC/idempotency/sending (``fastapi-layering.md``): the webhook handler's only entry
point into this module is ``run_turn``. This module is the orchestrator -- it necessarily wires
together admin controls, order resolution, knowledge, the intent router, the five specialist
agents, and the WhatsApp sender, so (unlike ``order_resolver``/``memory``/``sanitize``) it does
import concrete adapters rather than depending only on Protocols; that is the intended shape of
an orchestration module, not an oversight.
"""

import asyncio
import contextlib
import logging
import re
import time
from collections.abc import Sequence
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta

from app.admin.controls import AdminControls, load_controls
from app.agents import (
    address,
    customer_support,
    exchange,
    order_tracking,
    policy,
    product_search,
    recommendations,
)
from app.agents.base import AgentContext, AgentReply
from app.agents.intake_facts import EMPTY_FACTS, RawIntakeFacts, extract_intake_facts
from app.agents.router import Intent, classify_intent
from app.channels.copy import DEFAULT_LANGUAGE, copy_for
from app.channels.whatsapp_config import WhatsAppConfig, load_whatsapp_config
from app.channels.whatsapp_inbound import InboundText, MediaRef
from app.channels.whatsapp_sender import (
    WhatsAppSendError,
    send_buttons,
    send_list,
    send_ops_alert,
    send_text,
    send_typing_indicator,
)
from app.core.ack_detector import (
    bot_asked_question,
    classify_lone_emoji,
    is_pure_acknowledgement,
)
from app.core.address_flow import evaluate_address_change
from app.core.cancel_offer import is_cancel_request, offer_cancel
from app.core.cancel_source import admin_cancel_reasons_for, cancel_notes_for
from app.core.case_alerts import fallback_alert_text, intake_alert_text, open_alert_text
from app.core.case_flow import ComplaintDecision, apply_complaint, decide_complaint
from app.core.case_models import CaseUrgency, SupportCase
from app.core.case_triage import (
    asks_for_person,
    is_strong_threat_language,
    is_threat_language,
)
from app.core.exchange_eligibility import check_exchange_eligibility
from app.core.exchange_models import ExchangeRequest
from app.core.greeting_menu import (
    MenuChoice,
    buy_reply,
    is_greeting,
    menu_message,
    menu_transcript,
    store_link_from_business,
)
from app.core.health import (
    KIND_RETURN_SCOPE_DENIED,
    KIND_SLOW_TURN,
    KIND_TURN_FALLBACK,
    KIND_TURN_TIMEOUT,
    record_event,
)
from app.core.intake_flow import (
    IntakeDecision,
    IntakeFacts,
    decide_intake,
    intake_reply,
    match_owned_order,
    missing_items,
    should_collect_first,
)
from app.core.intake_models import ComplaintIntake, ComplaintKind
from app.core.language_pref import detect_language_switch
from app.core.language_switch import SwitchResult, apply_language_switch, stored_language
from app.core.media_markers import count_media_markers, neutralize_media_markers
from app.core.memory import history_for, inbound_created_at, open_conversation, persist_turn
from app.core.mirror_order_source import MirrorOrderSource
from app.core.order_resolver import OrderSource, resolve_by_order_name, resolve_by_phone
from app.core.phone import normalize_phone
from app.core.return_guard import OpenReturnCheck, ReturnContextReader, classify_open_return
from app.core.sanitize import strip_markdown, strip_reasoning
from app.core.send_policy import send_decision
from app.core.size_change_flow import evaluate_size_change
from app.core.timing import timed
from app.core.turn_batching import Batch, lead_turns, monotonic_now
from app.deps import Container, active_llm
from app.knowledge.loader import SEEDS_DIR, KnowledgeLoader
from app.providers.base import LLMProvider, Message
from app.providers.resilient import ResilientProvider
from app.shopify.models import ORDER_NUMBER_DIGIT_LENGTH, AuthorizedOrder

logger = logging.getLogger("app.core.conversation")

# Defense-in-depth against the platform-level function timeout, which is NOT set in this repo's
# Vercel's function timeout for this project is 300 s (Fluid compute, functionDefaultTimeout 300,
# confirmed in production 2026-12-02). History: this was 55 s back when the platform limit was
# assumed to be ~60 s (vercel.json cannot carry `maxDuration` alongside `builds`/`routes`, so it is
# a dashboard setting -- see error_learnings.md and _pipeline_status.md). A slow 35 s first LLM
# round then left only 20 s, below MIN_ROUND_BUDGET_SECONDS, so the follow-up round was skipped and
# the customer's other messages went unanswered (health event batch_leftover). 120 s keeps a wide
# margin under the 300 s platform limit, so a near-deadline turn is still cancelled and logged here
# (see `except TimeoutError` in `run_turn`) rather than hitting an uncaught platform 504. That
# matters because `record_if_new` has already marked the inbound message as seen by the time this
# runs: an uncaught 504 makes Meta's retry get dropped as a duplicate -- the customer never gets a
# reply, and nothing is logged. A caught TimeoutError here at least leaves a WARNING.
TURN_TIMEOUT_SECONDS = 120.0

# Another batched round starts only if at least this much of the turn budget is left (a round
# is the debounce plus one LLM call plus the send); otherwise the leftover messages wait for the
# next inbound message rather than risk the turn timeout cutting a round off. Must stay well
# below TURN_TIMEOUT_SECONDS, and the turn lease (turn_batching.LEASE_SECONDS) above it.
MIN_ROUND_BUDGET_SECONDS = 25.0
# Most further same-sender texts of one Meta delivery folded into a single turn (the handler
# starts another turn for any overflow, so no message is dropped).
MAX_SIBLINGS = 10

# Monotonic deadline of the turn in progress, set by run_turn so _run_turn (whose signature
# tests patch) can tell how much budget is left. None outside run_turn.
_turn_deadline: ContextVar[float | None] = ContextVar("turn_deadline", default=None)

# The greeting-menu row the customer tapped (spec 2026-12-09), set by run_turn for a menu tap and
# consumed by the FIRST batch this invocation answers, so a follow-up round never reuses it. A tap
# that lands while another invocation leads the conversation loses the choice and is classified
# from its row title like any text: a safe degradation.
_menu_choice: ContextVar[MenuChoice | None] = ContextVar("menu_choice", default=None)

# Tapped rows answered by an agent skip the LLM router entirely (no intent guess).
_MENU_INTENTS: dict[MenuChoice, Intent] = {"track": "order_tracking", "return": "policy"}


def _take_menu_choice() -> MenuChoice | None:
    choice = _menu_choice.get()
    if choice is not None:
        _menu_choice.set(None)
    return choice


# A turn that completes but takes longer than this is recorded as a slow_turn health event.
# 30 s, not 20: the 3-8 s burst debounce is part of every leader's turn, so a healthy leader
# already spends most of that before the LLM starts.
SLOW_TURN_SECONDS = 30.0

# Legacy handoff pause, now only the fallback when case tracking is unavailable (a handoff
# normally opens a support case instead). Self-expiring -- no admin action is needed to resume.
HANDOFF_PAUSE_WINDOW = timedelta(hours=24)

# Photos/videos sent just before the complaint text count towards a new intake.
RECENT_MEDIA_WINDOW = timedelta(minutes=15)

# Thetavas order names look like "tavas3733" -- the store prefix + the order number, with NO
# "#" prefix (see find_order_by_name / phase0-verification-results). Tried in priority order:
# an explicit "tavas<digits>" or "#<digits>" token is an unambiguous order-number attempt at
# any digit count; a bare run of digits only counts as a candidate at 3+ digits, since shorter
# numbers (dates, quantities) are far more likely to be something else. `[0-9]` (not `\d`) and
# a single search each keep this linear on arbitrarily long / non-ASCII input -- no
# catastrophic backtracking and no Unicode-digit surprises. `resolve_by_order_name` re-guards
# whatever candidate is extracted here (injection guard + live ownership check), so this only
# has to surface a plausible token.
_TAVAS_PREFIXED_RE = re.compile(r"tavas[0-9]+", re.IGNORECASE | re.ASCII)
_HASH_PREFIXED_RE = re.compile(r"#[0-9]+")
_BARE_DIGITS_RE = re.compile(r"\b[0-9]{3,}\b")


def _extract_order_number_candidate(text: str) -> str | None:
    """Find the best plausible order-number token in free text.

    Collects every candidate across all three forms (explicit "tavas<digits>", "#<digits>",
    and a bare 3+ digit run) instead of stopping at the first match: a message that also
    contains a pincode, phone number, or date fragment must not let one of those outrank the
    real order number just because it happens to appear earlier in the text. Prefers whichever
    candidate's digit count matches the store's actual order-number length; only when none does
    it falls back to the first candidate found (tavas/#/bare priority order), so the caller can
    still produce a "please recheck" hint instead of treating the message as having no number
    at all.
    """
    candidates = (
        [m.group(0) for m in _TAVAS_PREFIXED_RE.finditer(text)]
        + [m.group(0) for m in _HASH_PREFIXED_RE.finditer(text)]
        + [m.group(0) for m in _BARE_DIGITS_RE.finditer(text)]
    )
    if not candidates:
        return None
    for candidate in candidates:
        if len(re.sub(r"[^0-9]", "", candidate)) == ORDER_NUMBER_DIGIT_LENGTH:
            return candidate
    return candidates[0]


# At most this many eligible orders' return reads run concurrently in one exchange turn -- a small
# bound so a customer with several eligible orders cannot fan out a burst of Shopify reads.
_MAX_CONCURRENT_RETURN_READS = 3


@dataclass(frozen=True)
class _ExchangeReturnDecision:
    """Outcome of the customer-path open-return reverse rule for one turn.

    ``reply`` is a decline+handoff ``AgentReply`` when the exchange must be refused, else ``None``
    to let the exchange agent proceed. ``scope_denied`` is True when a ``read_returns`` scope denial
    was seen on an eligible order -- the exchange is declined (fail closed, same as an unavailable
    read) AND the caller emits ONE owner-visible scope-loss health event for it, per turn."""

    reply: AgentReply | None
    scope_denied: bool = False


async def _exchange_blocked_by_open_return(
    reader: ReturnContextReader,
    orders: list[AuthorizedOrder],
    language: str,
    now: datetime,
) -> _ExchangeReturnDecision:
    """Deterministic reverse rule for the CUSTOMER exchange path (gap M1 closed, owner decision
    2026-12-23). Reads the open-return state ONLY of the orders the exchange flow could actually
    act on -- not cancelled and inside the 48h window, per the SAME ``check_exchange_eligibility``
    the exchange flow enforces -- so an old / cancelled / out-of-window order with an open return
    can never block or hand off an exchange on a newer, eligible one. If the eligible set is empty
    nothing is read.

    Among the eligible orders ANY non-clear read DECLINES the exchange and hands off to a human (the
    LLM is never asked, no exchange created): an OPEN return, an UNAVAILABLE read (throttle /
    transport / unreadable-null order), or a ``read_returns`` SCOPE DENIAL -- all fail closed now.
    A scope denial additionally sets ``scope_denied`` so the caller records one owner-visible
    scope-loss health event for the turn. The reads run concurrently with a small bound. Ownership
    is already enforced upstream: only the sender's own ``orders`` are ever read, so another
    customer's open return can never affect this sender.

    The decline reply carries ``handoff_pre_ack`` so the specific reason is sent as the first
    message and the standard ``case_opened`` 48-hour ack follows (the same two-message handoff
    shape the size-change offer uses)."""
    eligible = [o for o in orders if check_exchange_eligibility(o.order, now).eligible]
    if not eligible:
        return _ExchangeReturnDecision(reply=None)

    sem = asyncio.Semaphore(_MAX_CONCURRENT_RETURN_READS)

    async def _status(order: AuthorizedOrder) -> OpenReturnCheck:
        async with sem:
            # log=False: a single de-duplicated warning (and one durable event, via the caller) is
            # emitted per turn below -- never once per order on a multi-order turn.
            return await classify_open_return(reader, order.order.gid, log=False)

    statuses = await asyncio.gather(*(_status(o) for o in eligible))
    scope_denied = "scope_denied" in statuses

    if {"open", "unavailable", "scope_denied"} & set(statuses):
        # An OPEN return wins the log classification; otherwise report the specific failure so the
        # ops log distinguishes a scope loss from a transient unavailable read.
        decisive = (
            "open" if "open" in statuses else ("scope_denied" if scope_denied else "unavailable")
        )
        logger.info("exchange declined (reverse rule): classification=%s; handing off", decisive)
        # Only a GENUINELY OPEN return may name a return; an unavailable / scope-denied read leaves
        # the state UNKNOWN, so use the NEUTRAL copy (never claims a return is open).
        copy_key = (
            "exchange_blocked_open_return" if decisive == "open" else "exchange_blocked_unavailable"
        )
        message = copy_for(copy_key, language)
        return _ExchangeReturnDecision(
            reply=AgentReply(text=message, handoff=True, handoff_pre_ack=message),
            scope_denied=scope_denied,
        )
    return _ExchangeReturnDecision(reply=None)


async def _run_agent(context: AgentContext, intent: Intent, c: Container) -> AgentReply:
    if intent == "order_tracking":
        return await order_tracking.run(context, c.http, c.ingest)
    if intent == "product_search":
        return await product_search.run(context, c.shopify)
    if intent == "policy":
        return await policy.run(context)
    if intent == "recommendations":
        return await recommendations.run(context, c.shopify)
    if intent == "exchange":
        return await exchange.run(context, c.exchanges)
    if intent == "address_change":
        return await address.run(context)
    return await customer_support.run(context)


async def run_turn(
    c: Container,
    event: InboundText,
    budget_seconds: float | None = None,
    siblings: Sequence[InboundText] = (),
    menu_choice: MenuChoice | None = None,
) -> None:
    """Run one conversation turn for a fresh inbound text message and send the reply.

    Failures anywhere in this pipeline (Shopify, the LLM provider, sending the reply) are
    swallowed here -- the webhook must still ack 200 for a message it already deduped, and a
    failed reply is a degraded conversation, not a failed webhook delivery. A turn that runs
    past its timeout is cancelled and logged as a WARNING rather than left to an uncaught
    platform-level 504 (see the module docstring for why that distinction matters).

    ``budget_seconds`` is what is left of the CALLER's whole-request budget (the webhook
    handler batches several messages per delivery); the turn gets whichever of that and
    ``TURN_TIMEOUT_SECONDS`` is smaller, so neither ceiling can be exceeded.

    ``siblings`` are further new texts from the SAME sender delivered in the same Meta webhook:
    they are stored right after ``event`` (arrival order) and answered in the same batch, so a
    burst delivered together gets one reply instead of one debounce + reply per message.

    ``menu_choice`` is set for a greeting-menu row tap; it routes that tap deterministically
    (never via the LLM router) and is consumed by the first batch this invocation answers.
    """
    timeout = (
        TURN_TIMEOUT_SECONDS
        if budget_seconds is None
        else min(budget_seconds, TURN_TIMEOUT_SECONDS)
    )
    started = time.monotonic()
    deadline_token = _turn_deadline.set(monotonic_now() + timeout)
    menu_token = _menu_choice.set(menu_choice)
    try:
        async with asyncio.timeout(timeout), timed("total"):
            if siblings:
                await _run_turn(c, event, siblings)
            else:
                await _run_turn(c, event)
    except TimeoutError:
        logger.warning("conversation turn timed out after %.2fs", timeout)
        await record_event(c, KIND_TURN_TIMEOUT, f"budget={timeout:.0f}s")
    except Exception:
        logger.exception("conversation turn failed for a fresh inbound text message")
        await record_event(c, KIND_TURN_FALLBACK, "turn_exception")
    else:
        elapsed = time.monotonic() - started
        if elapsed > SLOW_TURN_SECONDS:
            await record_event(c, KIND_SLOW_TURN, f"elapsed={elapsed:.0f}s", severity="warning")
    finally:
        _turn_deadline.reset(deadline_token)
        _menu_choice.reset(menu_token)


def _stored_text(event: InboundText) -> str:
    """The text persisted for an inbound message. Evidence markers a customer TYPES are
    neutralised here at the ingest edge so a typed "[Customer sent a photo]" can never fake
    intake evidence; only our own synthesized media markers (a real photo/video sets
    ``event.media``) are trusted and later counted by ``count_media_markers``."""
    return event.text if event.media is not None else neutralize_media_markers(event.text)


def _will_send(controls: AdminControls, phone: str | None) -> bool:
    """Whether a reply will actually go out for this sender under these controls.

    Fully decided by the send-mode gates + allowlist, so it is knowable BEFORE any LLM work:
    the typing indicator fires only for conversations that will get a reply, and shadow /
    not-allowlisted turns still persist their reply but never send it (off and paused never
    reach this point)."""
    return controls.send_mode == "live" or (
        controls.send_mode == "allowlist"
        and phone is not None
        and phone in controls.allowlist_phones
    )


async def _run_turn(c: Container, event: InboundText, siblings: Sequence[InboundText] = ()) -> None:
    siblings = siblings[:MAX_SIBLINGS]
    async with timed("load_controls"):
        controls = await load_controls(c.config)
    if controls.send_mode == "off":
        return
    async with timed("load_whatsapp_config"):
        loaded_cfg = await load_whatsapp_config(c.config)
    if loaded_cfg is None:
        return
    wa_cfg: WhatsAppConfig = loaded_cfg

    phone = normalize_phone(event.wa_id)
    # DPDP right-to-erasure depends on this key: POST /admin/erasure deletes conversations and
    # messages with `WHERE user_id = $1` bound to the customer's E.164 `phone_e164`. Keying the
    # conversation on the raw Meta `wa_id` ("919876543210") instead made that delete match zero
    # rows -- the endpoint reported success while the whole chat history survived. Fall back to
    # the raw wa_id only when normalization fails, so an unparseable number degrades to a
    # working (if un-erasable) conversation rather than crashing the turn.
    async with timed("store_inbound"):
        conversation_id = await open_conversation(c.conversations, phone or event.wa_id)
        now = datetime.now(UTC)
        # Stored the moment it arrives, stamped with the customer's send time (Meta `timestamp`),
        # so the admin thread shows customer messages in the order they were sent (spec
        # 2026-12-02). Unanswered until a reply that considered it is persisted.
        inbound_id = await c.conversations.append_inbound(
            conversation_id, _stored_text(event), inbound_created_at(event.timestamp, now)
        )
        inbound_ids = [inbound_id]
        for sibling in siblings:
            inbound_ids.append(
                await c.conversations.append_inbound(
                    conversation_id,
                    _stored_text(sibling),
                    inbound_created_at(sibling.timestamp, now),
                )
            )
    # Every video in this delivery gets a receipt row, not only the leader's: a burst can group a
    # photo with a video sibling, and Phase 2 downloads each recorded one (record is idempotent on
    # wa_media_id, so a redelivery adds nothing).
    if _will_send(controls, phone):
        for item in (event, *siblings):
            if item.media is not None and item.media.kind == "video":
                await _record_video(c, conversation_id, phone or item.wa_id, item.media, now)
    paused_until = await c.conversations.get_paused_until(conversation_id)
    # "No more AI" mute (owner decision 2026-12-13): a muted chat stays COMPLETELY SILENT to the
    # customer's inbound free-text -- no AI reply and no case-open holding ack. Short-circuiting
    # here (same place as the handoff pause, before any send or agent call) silences both. The
    # message is already stored above; it is only marked answered so it is never replayed later.
    ai_muted = await c.conversations.get_ai_muted(conversation_id)
    if ai_muted or (paused_until is not None and now < paused_until):
        # Marked answered at once, so it is never answered after the pause ends / mute clears --
        # together with any leftovers (budget cut, round cap, kill switch, failed persist), so none
        # of them is pulled into a prompt once the pause expires or the chat is unmuted.
        leftovers = await c.conversations.unanswered_user_messages(conversation_id)
        await c.conversations.mark_answered(
            sorted({*inbound_ids, *(m.id for m in leftovers if m.id is not None)})
        )
        # A language switch is still remembered, but nothing is sent or queued (no ack, no resend).
        if phone:
            for item in (event, *siblings):
                await apply_language_switch(c, phone, item.text, store_only=True)
        logger.info(
            "inbound message stored but not answered: conversation %s is %s",
            conversation_id,
            "muted (no more AI)" if ai_muted else f"paused until {paused_until}",
        )
        return

    # Burst batching (spec 2026-12-02): this invocation answers only if it wins the
    # conversation's turn lease. Otherwise its message is already stored unanswered and the
    # current leader picks it up, so this webhook simply acks. The leader re-reads the kill
    # switch before every follow-up round, so "off" still stops replies mid-burst.
    deadline = _turn_deadline.get() or monotonic_now() + TURN_TIMEOUT_SECONDS
    round_controls = controls
    rounds_started = 0

    # Every inbound message gets its OWN read receipt + 'typing...' (Meta's mark-read covers only
    # that message and earlier ones), leader and non-leader alike, as soon as it is stored and the
    # conversation is known not to be paused. Fires ONLY for conversations that will get a reply
    # (live / allowlisted); follow-up rounds send none. send_typing_indicator swallows its own
    # errors; the finally below makes sure the task never leaks or breaks the turn.
    typing_tasks: list[asyncio.Task[None]] = []
    if _will_send(controls, phone):
        typing_tasks = [
            asyncio.create_task(send_typing_indicator(c.http, wa_cfg, e.message_id))
            for e in (event, *siblings)
        ]

    async def before_round() -> bool:
        nonlocal round_controls, rounds_started
        if rounds_started > 0:
            round_controls = await load_controls(c.config)
            if round_controls.send_mode == "off":
                return False
            if deadline - monotonic_now() < MIN_ROUND_BUDGET_SECONDS:
                logger.info(
                    "no follow-up round for conversation %s: too little turn budget left",
                    conversation_id,
                )
                return False
        rounds_started += 1
        return True

    mark_failed = False

    async def answer(batch: Batch) -> bool:
        nonlocal mark_failed
        try:
            return await _answer_batch(
                c, event, round_controls, wa_cfg, phone, conversation_id, batch
            )
        except _BatchMarkFailedError:
            mark_failed = True
            return False

    completed = False
    try:
        answered_rounds = await lead_turns(
            c.conversations, conversation_id, answer, before_round=before_round
        )
        completed = True
        left = (
            await c.conversations.unanswered_user_messages(conversation_id)
            if answered_rounds > 0 and not mark_failed
            else []
        )
        if left:
            # This leader stopped (round cap, turn budget, kill switch, failed mark) with customer
            # messages still unanswered; they wait for the next inbound message.
            await record_event(c, KIND_TURN_FALLBACK, "batch_leftover")
    finally:
        for typing_task in typing_tasks:
            # A normal finish awaits the call (bounded by its own short timeout) so a non-leader
            # that returns at once still delivers its receipt; a raise or the turn timeout
            # cancels it. Either way it is awaited, so it never leaks. Suppress CancelledError
            # (awaiting a cancelled task) and any stray error.
            if not completed:
                typing_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await typing_task
    if answered_rounds == 0:
        logger.info(
            "inbound message %s left to the active turn of conversation %s",
            inbound_id,
            conversation_id,
        )


class _BatchMarkFailedError(Exception):
    """Persist/mark failed (already recorded as a health event): stop leading, no leftover alarm."""


@dataclass(frozen=True)
class _ReplyPlan:
    """What one batch's reply is, decided before anything is persisted or sent."""

    reply_text: str
    decision: ComplaintDecision | None = None
    existing_case: SupportCase | None = None
    # A complaint-intake step: its progress is saved after the reply is persisted; a hand-over
    # step links the opened case and pages the owner with the evidence summary.
    intake: IntakeDecision | None = None
    # A greeting menu: _deliver sends the fixed list message instead of plain text (the
    # transcript in reply_text is still what is persisted).
    send_menu: bool = False
    # A size-change offer: _deliver sends an interactive button message (the body in reply_text is
    # still what is persisted). Cleared when a handoff ack replaces the reply text.
    buttons: tuple[tuple[str, str], ...] | None = None
    # A size-change offer that hands over: the specific reason sent as a FIRST message before the
    # fixed ack in reply_text. Both are persisted; both are sent only when will_send (owner
    # 2026-12-12). None for every other reply.
    pre_ack_text: str | None = None
    # The chat language of the turn: the greeting menu list is sent in it.
    language: str = DEFAULT_LANGUAGE


async def _answer_batch(
    c: Container,
    event: InboundText,
    controls: AdminControls,
    wa_cfg: WhatsAppConfig,
    phone: str | None,
    conversation_id: int,
    batch: Batch,
) -> bool:
    """Answer one debounced batch of customer messages with ONE reply, exactly as a single
    message used to be answered (classify, resolve, agent, persist, send, support case + alert).

    Raises _BatchMarkFailedError (caught by the caller, which stops leading) if persisting or
    marking fails. Returns False -- stop leading -- when the conversation was paused meanwhile
    (a fallback handoff pause in an earlier round, or an admin manual pause during the debounce),
    after marking the batch answered exactly like a message that arrives during a pause.
    """
    now = datetime.now(UTC)
    paused_until = await c.conversations.get_paused_until(conversation_id)
    # "No more AI" mute: re-checked here (an admin may have muted during the debounce, exactly as
    # a manual pause is re-checked) so a muted chat produces no reply and no holding ack. Returning
    # before any send/agent/case logic is what guarantees the holding ack is silenced too.
    ai_muted = await c.conversations.get_ai_muted(conversation_id)
    if ai_muted or (paused_until is not None and now < paused_until):
        await c.conversations.mark_answered(batch.ids)
        if phone:
            await apply_language_switch(c, phone, batch.text, store_only=True)
        logger.info(
            "batch of %d message(s) stored but not answered: conversation %s is %s",
            len(batch.ids),
            conversation_id,
            "muted (no more AI)" if ai_muted else f"paused until {paused_until}",
        )
        return False

    # Hindi/English switch (spec 2026-12-15 section 7), after the kill switch / mute / pause
    # checks and before everything else: the stored preference is the chat language for the rest
    # of this turn. A bare "hindi"/"english" is acked and ends the turn; a Devanagari question
    # switches and goes on. Never raises (a store failure reads as "no switch").
    # A sender the send policy suppresses (shadow / not allowlisted) gets no resend queued: the
    # drain would suppress it forever and spend the one-time lang_resend dedupe key before go-live.
    # A typed cancel ("रद्द") is Devanagari too: it may store the preference, but must not also
    # queue a Hindi copy of the COD template on top of the cancel buttons.
    switched: SwitchResult = "none"
    if phone:
        no_resend = send_decision(
            controls.send_mode, controls.allowlist_phones, phone
        ) != "send" or is_cancel_request(batch.text)
        switched = await apply_language_switch(c, phone, batch.text, store_only=no_resend)
    if switched == "switched_keyword_only":
        return await _answer_language_switch(c, event, wa_cfg, phone, conversation_id, batch, now)
    preferred = await stored_language(c.ingest, phone)
    language = preferred or controls.default_language

    # The combined text feeds the SAME classifier and agents a single message did. Ownership is
    # still enforced downstream (resolve_by_phone / resolve_by_order_name re-fetch and check the
    # sender), never by anything the text claims; the LLM still triggers no mutation.
    batch_event = replace(event, text=batch.text)
    async with timed("load_history"):
        history = await history_for(c.conversations, conversation_id, exclude_ids=batch.ids)
    last_assistant = history[-1].content if history and history[-1].role == "assistant" else None

    # Lone emoji (spec 2026-12-09, 1.5): never a case, never an owner page. A negative one gets
    # one fixed question; positive/neutral get no reply unless they answer a bot question.
    lone = classify_lone_emoji(batch.text)

    # A collecting complaint intake owns the conversation until it hands over: its next fixed
    # question replaces the agent. A case a human already owns ends the intake.
    collecting = await _collecting_intake_or_none(c, conversation_id)
    if collecting is not None and await _open_case_or_none(c, conversation_id) is not None:
        await _abandon_intake(c, collecting.id)
        collecting = None
    if collecting is not None:
        if lone is not None:
            return await _mark_silently(c, conversation_id, batch, "lone emoji during an intake")
        return await _continue_intake(
            c, event, wa_cfg, phone, conversation_id, batch, collecting, now, language
        )

    if lone == "negative":
        return await _answer_negative_emoji(
            c, event, wa_cfg, phone, conversation_id, batch, now, last_assistant, language
        )
    if lone is not None and not bot_asked_question(last_assistant):
        return await _mark_silently(c, conversation_id, batch, "lone emoji not answered")

    if is_pure_acknowledgement(batch.text, last_assistant):
        return await _mark_silently(c, conversation_id, batch, "pure acknowledgement not answered")

    # An open support case changes two things below: the agent prompt (answer facts, leave the
    # complaint to the human) and the ack rule for a complaint message (decide_complaint).
    existing_case = await _open_case_or_none(c, conversation_id)

    # Typed "cancel" (the v2 COD template asks for it): deterministic buttons, never the LLM and
    # never a mutation (the confirm tap in order_actions is). After the kill-switch / mute / pause
    # checks above, and only with no open case -- a human-handled chat gets no bot buttons.
    if existing_case is None and is_cancel_request(batch.text):
        answered = await _answer_typed_cancel(
            c, event, wa_cfg, phone, conversation_id, batch, language
        )
        if answered is not None:
            return answered

    # A single cheap DB count -- unlike order resolution below, it costs no Shopify call, so it
    # stays unconditional and every agent's prompt can use it. count_orders (ingest) and
    # active_llm (config) are independent reads with no ordering dependency, so run them
    # concurrently. Both share the one pg pool (max_size=2), and active_llm issues its own reads
    # sequentially, so at most 2 DB calls are ever in flight -- within the cap. Nothing is
    # cached: controls/active_llm are re-read live every turn.
    async def _resolve_order_count() -> int:
        async with timed("count_orders"):
            return (await c.ingest.count_orders_by_phone(phone)) if phone else 0

    async def _resolve_llm() -> tuple[LLMProvider, str, str, dict[str, object] | None] | None:
        async with timed("active_llm"):
            return await active_llm(c.settings, c.config)

    order_count, llm = await asyncio.gather(_resolve_order_count(), _resolve_llm())
    is_vip = order_count >= controls.vip_order_count_threshold
    handoff = False
    complaint_kind: ComplaintKind | None = None
    buttons: tuple[tuple[str, str], ...] | None = None
    handoff_pre_ack: str | None = None
    send_menu = False
    menu_choice = _take_menu_choice()
    greeting_allowed = existing_case is None
    if menu_choice is None and greeting_allowed and is_greeting(batch.text):
        # The pre-filled opener or a bare greeting: ONE fixed list menu, no LLM call. The
        # transcript (body + options) is what is persisted, so history and the admin see it.
        reply_text = menu_transcript(language)
        send_menu = True
    elif menu_choice == "team":
        # The existing immediate handoff: the case flow below opens the case, replaces this with
        # the fixed 48-hour ack and pages the owner.
        reply_text = customer_support.HANDOFF_MESSAGE
        handoff = True
    elif menu_choice == "track" and order_count == 0:
        reply_text = copy_for("menu_track_ask_order", language)
    elif menu_choice == "buy":
        reply_text = buy_reply(language, await _store_link(c))
    elif llm is None:
        await record_event(c, KIND_TURN_FALLBACK, "llm_not_configured")
        reply_text = copy_for("error_fallback", language)
    else:
        provider, model, api_key, extra_params = llm
        # Retry once, then the owner's backup model, BELOW the agents (they catch ProviderError
        # themselves). A fresh wrapper per batch, so `exhausted` counts only this batch.
        resilient = ResilientProvider(provider, controls.llm_backup_model or None)
        try:
            agent = await _agent_reply(
                c,
                batch_event,
                history,
                phone,
                is_vip,
                (resilient, model, api_key, extra_params),
                controls,
                language=language,
                preferred=preferred,
                case_open=existing_case is not None,
                forced_intent=_MENU_INTENTS.get(menu_choice) if menu_choice else None,
            )
            reply_text, handoff = agent.text, agent.handoff
            complaint_kind = agent.complaint_kind
            buttons = agent.buttons
            handoff_pre_ack = agent.handoff_pre_ack
        except Exception:
            # Each agent catches ProviderError itself; anything ELSE raised in this section (a
            # KeyError in prompt formatting, an unexpected store error) used to reach run_turn's
            # blanket handler, which logs and sends nothing. A specialist failure must degrade to
            # the fixed copy and still be delivered -- never silence.
            logger.exception("agent dispatch failed; degrading to the fixed fallback reply")
            await record_event(c, KIND_TURN_FALLBACK, "agent_exception")
            reply_text = copy_for("error_fallback", language)
            handoff = False
        if resilient.exhausted:
            # Every attempt failed and the customer gets the fixed fallback. One event per batch:
            # it feeds the aggregate turn_degraded health rule, never a per-error page, and never
            # a case (spec 2026-12-09).
            await record_event(c, KIND_TURN_FALLBACK, "llm_unavailable")

    if not reply_text.strip():
        # A completion that's e.g. only a code fence, or an agent's own degraded reply, can strip
        # down to nothing -- never persist/send a blank WhatsApp message.
        reply_text = copy_for("error_fallback", language)

    if lone is not None:
        # A lone emoji answering a bot question gets the AI reply, but never opens a case and
        # never starts an intake -- clear both the handoff flag and the complaint kind.
        handoff, complaint_kind = False, None

    # A handoff (the agent's own judgment, or an unmistakable legal/fraud threat even when the
    # model missed it) is a complaint for a human: decide the deterministic ack now, record it on
    # the case only after the reply is persisted below. The broad threat detector only affects
    # urgency (categorize_case inside decide_complaint), never whether a case opens.
    handoff = handoff or is_strong_threat_language(batch.text)
    # Damaged / wrong item (spec 2026-12-09): collect the evidence first instead of paging a
    # human at once. Threats, person requests and every other category stay immediate. Both a
    # handoff AND a complaint kind are required, so a stray kind without a handoff never collects.
    collect_kind = (
        complaint_kind
        if handoff
        and complaint_kind is not None
        and existing_case is None
        and should_collect_first(complaint_kind, batch.text)
        else None
    )
    decision: ComplaintDecision | None = None
    if handoff:
        # Re-read: the admin may have resolved the case during the LLM call, and a resolved case
        # must not swallow this complaint as a quiet burst follow-up.
        existing_case = await _open_case_or_none(c, conversation_id)
        decision = decide_complaint(existing_case, now, language, batch.text)

    fresh = await _reload_controls(c, conversation_id, batch)
    if fresh is None:
        return False
    # A handoff ack (fixed copy) replaces the reply text, so a size-change offer's buttons must be
    # dropped with it -- never attach Confirm/Keep buttons to a case acknowledgement.
    ack_replaces = decision is not None and decision.reply_text is not None
    plan_buttons = None if ack_replaces else buttons
    # A size-change OFFER handoff keeps its specific reason as a FIRST message before the ack
    # (owner 2026-12-12); only meaningful when the ack actually replaces the reply text.
    pre_ack_text = handoff_pre_ack if ack_replaces else None
    plan = _ReplyPlan(
        reply_text,
        decision,
        existing_case,
        send_menu=send_menu,
        buttons=plan_buttons,
        pre_ack_text=pre_ack_text,
        language=language,
    )
    if (
        collect_kind is not None
        and existing_case is None
        and llm is not None
        and _will_send(fresh, phone)
    ):
        started = await _start_intake(
            c,
            event,
            fresh,
            phone,
            conversation_id,
            collect_kind,
            batch.text,
            llm,
            now,
            language=language,
        )
        if started is not None:
            plan = started
    return await _deliver(c, event, fresh, wa_cfg, phone, conversation_id, batch, now, plan)


async def _answer_typed_cancel(
    c: Container,
    event: InboundText,
    wa_cfg: WhatsAppConfig,
    phone: str | None,
    conversation_id: int,
    batch: Batch,
    language: str,
) -> bool | None:
    """Answer a typed cancel with offer_cancel's buttons. ``None`` lets the agent answer instead:
    a shadow / not-allowlisted sender (buttons are sent directly, so they must never go to a
    customer who gets no reply), or an offer that failed or declined the turn."""
    fresh = await _reload_controls(c, conversation_id, batch)
    if fresh is None:
        return False
    if not _will_send(fresh, phone):
        return None

    async def mark_answered() -> None:
        # Marked only once the offer will answer, and BEFORE its first send (the coordinator's
        # contract): a retry can never re-send the buttons, and a declined offer (Shopify outage)
        # leaves the batch unanswered for the agent path below.
        await _mark_silently(c, conversation_id, batch, "typed cancel answered with buttons")

    try:
        handled = await offer_cancel(
            c, wa_cfg, event.wa_id, language, controls=fresh, before_send=mark_answered
        )
    except _BatchMarkFailedError:
        raise
    except Exception as exc:
        # Type only: an exception message or trace can carry the customer's phone or order.
        logger.error(
            "typed cancel offer failed; the agent answers instead: type=%s", type(exc).__name__
        )
        await record_event(c, KIND_TURN_FALLBACK, "cancel_offer_exception")
        return None
    return True if handled else None


async def _answer_language_switch(
    c: Container,
    event: InboundText,
    wa_cfg: WhatsAppConfig,
    phone: str | None,
    conversation_id: int,
    batch: Batch,
    now: datetime,
) -> bool:
    """Ack a bare "hindi"/"english" in the chosen language; no agent call. Persisted and sent
    like any other bot reply, so the admin thread shows it and shadow mode only drafts it."""
    fresh = await _reload_controls(c, conversation_id, batch)
    if fresh is None:
        return False
    chosen = detect_language_switch(batch.text) or DEFAULT_LANGUAGE
    plan = _ReplyPlan(copy_for("language_switched", chosen))
    return await _deliver(c, event, fresh, wa_cfg, phone, conversation_id, batch, now, plan)


async def _mark_silently(c: Container, conversation_id: int, batch: Batch, what: str) -> bool:
    """Answer a batch with nothing: stored, marked answered, never replied to and never sent to
    the LLM. Marked BEFORE returning True, per the coordinator's contract."""
    try:
        await c.conversations.mark_answered(batch.ids)
    except Exception as exc:
        logger.warning(
            "silent batch not marked answered: conversation=%s type=%s",
            conversation_id,
            type(exc).__name__,
        )
        await record_event(c, KIND_TURN_FALLBACK, "batch_mark_failed")
        raise _BatchMarkFailedError from exc
    logger.info("%s: conversation %s", what, conversation_id)
    return True


async def _answer_negative_emoji(
    c: Container,
    event: InboundText,
    wa_cfg: WhatsAppConfig,
    phone: str | None,
    conversation_id: int,
    batch: Batch,
    now: datetime,
    last_assistant: str | None,
    language: str,
) -> bool:
    """One fixed "what went wrong?" for a lone negative emoji: no LLM call, no case, no alert.
    Asked once: a second lone negative emoji right after it gets no reply."""
    if last_assistant == copy_for("emoji_sorry", language):
        return await _mark_silently(
            c, conversation_id, batch, "repeated negative emoji not answered"
        )
    fresh = await _reload_controls(c, conversation_id, batch)
    if fresh is None:
        return False
    return await _deliver(
        c,
        event,
        fresh,
        wa_cfg,
        phone,
        conversation_id,
        batch,
        now,
        _ReplyPlan(copy_for("emoji_sorry", language)),
    )


async def _reload_controls(
    c: Container, conversation_id: int, batch: Batch
) -> AdminControls | None:
    """Kill-switch freshness: controls may have changed during the 3-8 s debounce or the LLM
    call, so they are re-read right before anything is persisted or sent. ``None`` means "off"
    mid-turn: stop leading, send nothing and leave the batch unanswered (no reply persisted, no
    case opened, no alert). Shadow / not-allowlisted still persist + mark answered, never send."""
    async with timed("reload_controls"):
        controls = await load_controls(c.config)
    if controls.send_mode == "off":
        logger.info(
            "send mode switched off mid-turn, batch left unanswered: conversation=%s messages=%d",
            conversation_id,
            len(batch.ids),
        )
        return None
    return controls


async def _deliver(
    c: Container,
    event: InboundText,
    controls: AdminControls,
    wa_cfg: WhatsAppConfig,
    phone: str | None,
    conversation_id: int,
    batch: Batch,
    now: datetime,
    plan: _ReplyPlan,
) -> bool:
    """Persist, mark, record the complaint, send and alert for one planned reply."""
    will_send = _will_send(controls, phone)
    case_phone = phone or event.wa_id
    reply_text = plan.reply_text
    decision = plan.decision
    existing_case = plan.existing_case
    intake_step = plan.intake

    # Cases are only opened/updated for customers who actually get the reply: a shadow or
    # not-allowlisted customer was never told anything, so a case (and its owner reminders)
    # would be a phantom. Their draft still persists the fixed ack below for review; a quiet
    # follow-up just persists the agent's draft like any other shadow turn.
    if will_send and decision is not None and decision.kind == "quiet":
        # The rest of a complaint burst right after the ack: no extra reply and no assistant row,
        # but the batch is answered and the case records that the customer is still waiting.
        try:
            await c.conversations.mark_answered(batch.ids)
        except Exception as exc:
            logger.warning(
                "quiet batch not marked answered: conversation=%s type=%s",
                conversation_id,
                type(exc).__name__,
            )
            await record_event(c, KIND_TURN_FALLBACK, "batch_mark_failed")
            raise _BatchMarkFailedError from exc
        await _record_complaint(c, decision, existing_case, conversation_id, case_phone, now)
        logger.info("complaint follow-up within the ack window: conversation %s", conversation_id)
        return True
    if decision is not None and decision.reply_text is not None:
        # The ack is fixed copy, never LLM-written: it must not promise or decide anything.
        reply_text = decision.reply_text

    # The coordinator requires the batch to be marked answered BEFORE this returns True. A failure
    # here raises _BatchMarkFailedError by design; the `answer` closure in _run_turn catches it
    # and stops leading, so it never reaches a retry that re-answers the batch. Nothing has been
    # sent yet, so the messages simply stay unanswered for the next inbound message.
    pre_ack_message_id: int | None = None
    try:
        async with timed("persist_turn"):
            # A size-change offer handoff persists its reason FIRST (message 1), then the ack
            # (message 2), so the transcript order matches what the customer sees. Both persist
            # even in shadow; sending is gated by will_send below.
            if plan.pre_ack_text is not None:
                pre_ack_message_id = await persist_turn(
                    c.conversations, conversation_id, plan.pre_ack_text
                )
            assistant_message_id = await persist_turn(c.conversations, conversation_id, reply_text)
            await c.conversations.mark_answered(batch.ids)
    except Exception as exc:
        logger.warning(
            "batch not marked answered, leaving it for the next turn: conversation=%s "
            "messages=%d type=%s",
            conversation_id,
            len(batch.ids),
            type(exc).__name__,
        )
        await record_event(c, KIND_TURN_FALLBACK, "batch_mark_failed")
        raise _BatchMarkFailedError from exc

    # A still-collecting intake step saves its progress once the reply is safely persisted; a
    # hand-over step is handled below alongside the case it opens.
    if will_send and intake_step is not None and intake_step.action != "hand_over":
        await _save_intake_progress(c, intake_step.intake)

    # Only after the reply is persisted and the batch marked answered: a failed persist/mark must
    # never leave a case open (or the conversation paused) for a customer who got no reply.
    # All five specialists ask the model for the same {"reply", "handoff"} contract and parse the
    # flag, so a model-judged escalation opens a case from whichever one answered. If the case
    # store is unavailable the turn falls back to the legacy 24 h pause, so a human still takes
    # over instead of the AI arguing with an unresolved complaint.
    outcome_case: SupportCase | None = None
    newly_opened = False
    fell_back = False
    if will_send and decision is not None:
        # Both store calls are bookkeeping: a failure must never stop the customer's reply.
        try:
            await c.conversations.mark_handoff_attempted(conversation_id, now)
        except Exception as exc:
            logger.warning("mark_handoff_attempted failed: type=%s", type(exc).__name__)
        recorded = await _record_complaint(
            c, decision, existing_case, conversation_id, case_phone, now
        )
        if recorded is None:
            fell_back = True
            try:
                await c.conversations.pause_until(conversation_id, now + HANDOFF_PAUSE_WINDOW)
            except Exception as exc:
                logger.warning("fallback pause_until failed: type=%s", type(exc).__name__)
        else:
            outcome_case, newly_opened = recorded
            if intake_step is not None and intake_step.action == "hand_over":
                await _link_intake(c, intake_step.intake.id, outcome_case.id)
    elif will_send and existing_case is not None:
        await _touch_case(c, existing_case, now)

    # `will_send` comes from the freshly re-read controls above (shadow / not-allowlisted never
    # send). persist still runs for a shadow turn; case recording does not.
    if not will_send:
        return True

    # Message 1 of a size-change offer handoff: the specific reason, sent (only after the batch is
    # marked answered, so a retry can't double-send) BEFORE the fixed ack below.
    if plan.pre_ack_text is not None:
        pre_result = await send_text(c.http, wa_cfg, event.wa_id, plan.pre_ack_text)
        if pre_ack_message_id is not None and pre_result.ok and pre_result.wamid:
            try:
                await c.conversations.set_message_wamid(pre_ack_message_id, pre_result.wamid)
            except Exception:
                logger.warning("size-change offer: reason wamid not recorded (best effort)")

    async with timed("send_text"):
        if plan.send_menu:
            menu = menu_message(plan.language)
            result = await send_list(
                c.http,
                wa_cfg,
                event.wa_id,
                menu.body,
                menu.button,
                menu.section_title,
                menu.rows,
            )
        elif plan.buttons:
            result = await send_buttons(c.http, wa_cfg, event.wa_id, reply_text, list(plan.buttons))
        else:
            result = await send_text(c.http, wa_cfg, event.wa_id, reply_text)
    if not result.ok:
        # SendResult.error is already secret-redacted by whatsapp_sender._safe_error, so it is
        # safe to log directly.
        logger.warning("whatsapp send failed: status=%s error=%s", result.status_code, result.error)
        # The batch is already marked answered, so there is no retry; surface it for health.
        await record_event(c, KIND_TURN_FALLBACK, "send_failed")
    elif result.wamid:
        # Only after a genuine, successful send: attach WhatsApp's wamid to the assistant row so
        # a later delivery/read status callback can be routed back to this message. A transient
        # failure here must NOT propagate: the customer's reply already went out, and an
        # unhandled exception would abort the handoff owner-alert below. Delivery-status tracking
        # is best-effort telemetry -- swallow and warn, never block the alert.
        try:
            await c.conversations.set_message_wamid(assistant_message_id, result.wamid)
        except Exception:
            logger.exception("failed to record wamid for delivery-status tracking")

    # Deliberately after the customer's reply and inside the same send gating above: off/shadow
    # suppress all outbound traffic, and in allowlist mode a conversation that was never answered
    # must not page the owner either. Only a NEWLY opened case alerts; a re-ack never re-pages.
    if newly_opened and outcome_case is not None:
        alert_text = (
            intake_alert_text(outcome_case, _handed_over(intake_step))
            if intake_step is not None and intake_step.action == "hand_over"
            else None
        )
        await alert_owner(c, wa_cfg, controls.owner_alert_number, outcome_case, alert_text)
    elif fell_back:
        await send_owner_text(
            c, wa_cfg, controls.owner_alert_number, fallback_alert_text(case_phone)
        )
    return True


async def _open_case_or_none(c: Container, conversation_id: int) -> SupportCase | None:
    """The conversation's open case. A store failure (including a not-yet-applied migration)
    degrades to 'no case' so a missing table can never silence the live bot."""
    try:
        return await c.cases.get_open(conversation_id)
    except Exception as exc:
        logger.warning(
            "open-case lookup failed for conversation %s: type=%s",
            conversation_id,
            type(exc).__name__,
        )
        return None


async def _store_link(c: Container) -> str | None:
    """The store website from the owner-editable business knowledge, or None. Never raises."""
    try:
        raw = await KnowledgeLoader(c.config_repo, SEEDS_DIR).get("business")
    except Exception as exc:
        logger.warning("store link lookup failed: type=%s", type(exc).__name__)
        return None
    return store_link_from_business(raw)


async def _record_complaint(
    c: Container,
    decision: ComplaintDecision,
    existing: SupportCase | None,
    conversation_id: int,
    phone_e164: str,
    now: datetime,
) -> tuple[SupportCase, bool] | None:
    """Record the complaint on the case; ``None`` means the case store failed (already logged
    and recorded as a health event) so the caller can fall back."""
    try:
        return await apply_complaint(c.cases, decision, existing, conversation_id, phone_e164, now)
    except Exception as exc:
        logger.warning(
            "recording complaint failed: conversation=%s type=%s",
            conversation_id,
            type(exc).__name__,
        )
        await record_event(c, KIND_TURN_FALLBACK, "case_record_failed")
        return None


async def _touch_case(c: Container, case: SupportCase, now: datetime) -> None:
    """Note a non-complaint customer message on the open case (best effort)."""
    try:
        await c.cases.touch_customer(case.id, now, complaint=False)
    except Exception as exc:
        logger.warning("case touch failed: case=%s type=%s", case.id, type(exc).__name__)


async def _collecting_intake_or_none(c: Container, conversation_id: int) -> ComplaintIntake | None:
    """The conversation's collecting intake. A store failure (including a not-yet-applied
    migration) degrades to 'no intake', i.e. today's behaviour."""
    try:
        return await c.intakes.get_collecting(conversation_id)
    except Exception as exc:
        logger.warning(
            "intake lookup failed for conversation %s: type=%s",
            conversation_id,
            type(exc).__name__,
        )
        return None


async def _intake_orders(c: Container, wa_id: str, text: str) -> list[AuthorizedOrder]:
    """Orders this sender OWNS (order_resolver ownership check), plus one named in the text if
    it resolves to the sender. Mirror first, live Shopify fallback. Never raises."""
    source = MirrorOrderSource(c.ingest, c.shopify)
    try:
        orders = await resolve_by_phone(source, c.ingest, wa_id)
        extra, _hint = await _recover_order_by_name(source, wa_id, text)
    except Exception as exc:
        logger.warning("intake order lookup failed: type=%s", type(exc).__name__)
        return []
    for order in extra:
        if not any(o.order.gid == order.order.gid for o in orders):
            orders.append(order)
    return orders


async def _intake_facts(
    c: Container,
    llm: tuple[LLMProvider, str, str, dict[str, object] | None] | None,
    intake: ComplaintIntake,
    text: str,
    owned: Sequence[AuthorizedOrder],
) -> IntakeFacts:
    """Resolve one batch into IntakeFacts: the model reports facts, ownership and media are
    decided here (an order is only ever matched among ``owned``)."""
    raw: RawIntakeFacts = EMPTY_FACTS
    names = [o.order.name for o in owned]
    if llm is not None:
        provider, model, api_key, extra_params = llm
        try:
            async with timed("intake_facts"):
                raw = await extract_intake_facts(
                    provider,
                    model,
                    api_key,
                    extra_params,
                    text=text,
                    kind=intake.kind,
                    pending=missing_items(intake),
                    order_names=names,
                )
        except Exception as exc:
            logger.warning(
                "intake facts extraction failed: intake=%s type=%s", intake.id, type(exc).__name__
            )
    matched = match_owned_order(raw.order_name, [(o.order.name, o.order.gid) for o in owned])
    photos, videos = count_media_markers(text)
    return IntakeFacts(
        order_gid=matched[1] if matched else None,
        order_name=matched[0] if matched else None,
        product_text=raw.product_text,
        photos=photos,
        videos=videos,
        declined=raw.declined,
        wants_person=raw.wants_person or asks_for_person(text),
        threat=is_threat_language(text),
    )


def _parse_created_at(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


async def _recent_media_counts(
    c: Container, conversation_id: int, phone_e164: str, now: datetime
) -> tuple[int, int]:
    """Photos/videos received in the last RECENT_MEDIA_WINDOW (sent before the complaint text).
    Best effort: a failing lookup counts nothing."""
    since = now - RECENT_MEDIA_WINDOW
    photos = videos = 0
    try:
        for image in await c.ingest.find_inbound_images_by_phone(phone_e164, limit=20):
            created = _parse_created_at(image.created_at)
            if created is not None and created >= since:
                photos += 1
    except Exception as exc:
        logger.warning("recent photo lookup failed: type=%s", type(exc).__name__)
    try:
        videos = sum(
            1
            for m in await c.media.list_for_conversation(conversation_id)
            if m.kind == "video" and m.created_at >= since
        )
    except Exception as exc:
        logger.warning("recent video lookup failed: type=%s", type(exc).__name__)
    return photos, videos


async def _start_intake(
    c: Container,
    event: InboundText,
    controls: AdminControls,
    phone: str | None,
    conversation_id: int,
    kind: ComplaintKind,
    text: str,
    llm: tuple[LLMProvider, str, str, dict[str, object] | None],
    now: datetime,
    *,
    language: str,
) -> _ReplyPlan | None:
    """Open a collect-first intake instead of an immediate handoff. ``None`` means the intake
    store is unavailable (missing table, DB blip): the caller keeps the immediate handoff."""
    owned = await _intake_orders(c, event.wa_id, text)
    single = owned[0].order if len(owned) == 1 else None
    phone_e164 = phone or event.wa_id
    try:
        intake, created = await c.intakes.start(
            conversation_id,
            phone_e164,
            kind,
            len(owned) > 1,
            single.gid if single else None,
            single.name if single else None,
            now,
        )
    except Exception as exc:
        logger.warning(
            "intake start failed: conversation=%s type=%s", conversation_id, type(exc).__name__
        )
        await record_event(c, KIND_TURN_FALLBACK, "intake_store_failed")
        return None
    if not created:
        # An intake is already collecting (a redelivery, or the race loser of two turns): Task 11
        # only STARTS intakes -- continuing one is Task 12. Until then do not re-ask or bump the
        # ask budget; keep today's immediate-handoff flow for this message.
        return None
    # Everything after the row exists is best-effort setup; if any of it raises, abandon the
    # half-started intake and degrade to the immediate handoff, like the store-failure path above.
    try:
        facts = await _intake_facts(c, llm, intake, text, owned)
        recent_photos, recent_videos = await _recent_media_counts(
            c, conversation_id, phone_e164, now
        )
        facts = replace(
            facts, photos=max(facts.photos, recent_photos), videos=max(facts.videos, recent_videos)
        )
        return await _intake_plan(
            c,
            controls,
            conversation_id,
            intake,
            facts,
            owned,
            now,
            language,
            first_turn=True,
            will_send=True,
        )
    except Exception as exc:
        logger.warning(
            "intake setup failed after start: intake=%s type=%s", intake.id, type(exc).__name__
        )
        await _abandon_intake(c, intake.id)
        await record_event(c, KIND_TURN_FALLBACK, "intake_store_failed")
        return None


async def _intake_plan(
    c: Container,
    controls: AdminControls,
    conversation_id: int,
    intake: ComplaintIntake,
    facts: IntakeFacts,
    owned: Sequence[AuthorizedOrder],
    now: datetime,
    language: str,
    *,
    first_turn: bool,
    will_send: bool,
) -> _ReplyPlan:
    """Turn decide_intake's step into a reply plan. A hand-over is claimed atomically first
    (the stall sweep may race it) and then opens the case through the normal complaint path."""
    step = decide_intake(intake, facts, now)
    names = [o.order.name for o in owned]
    if step.action != "hand_over":
        return _ReplyPlan(intake_reply(step, language, names, first_turn=first_turn), intake=step)
    ack = copy_for("case_opened", language)
    if not will_send:
        # Shadow / not allowlisted: draft the ack only; nothing is claimed, opened or paged.
        return _ReplyPlan(ack)
    await _save_intake_progress(c, step.intake)
    existing = await _open_case_or_none(c, conversation_id)
    if not await _claim_hand_over(c, step):
        # The stall sweep handed this intake over meanwhile: its case is the open one.
        decision = decide_complaint(existing, now, language, "")
        return _ReplyPlan(decision.reply_text or ack, decision, existing)
    urgency: CaseUrgency = "urgent" if facts.threat else "normal"
    return _ReplyPlan(
        ack, ComplaintDecision("open", ack, step.intake.kind, urgency), existing, intake=step
    )


def _handed_over(step: IntakeDecision) -> ComplaintIntake:
    return replace(step.intake, status="handed_over", handed_over_reason=step.reason)


async def _claim_hand_over(c: Container, step: IntakeDecision) -> bool:
    """Single-shot claim of the hand-over. A store error still hands over: a possible duplicate
    is better than a complaint that never reaches a human."""
    try:
        return await c.intakes.mark_handed_over(step.intake.id, step.reason or "complete")
    except Exception as exc:
        logger.warning(
            "intake hand-over claim failed: intake=%s type=%s", step.intake.id, type(exc).__name__
        )
        return True


async def _save_intake_progress(c: Container, intake: ComplaintIntake) -> None:
    try:
        await c.intakes.save_progress(intake)
    except Exception as exc:
        logger.warning(
            "intake progress not saved: intake=%s type=%s", intake.id, type(exc).__name__
        )


async def _abandon_intake(c: Container, intake_id: int) -> None:
    try:
        await c.intakes.abandon(intake_id)
    except Exception as exc:
        logger.warning("intake not abandoned: intake=%s type=%s", intake_id, type(exc).__name__)


async def _link_intake(c: Container, intake_id: int, case_id: int) -> None:
    try:
        await c.intakes.link_case(intake_id, case_id)
    except Exception as exc:
        logger.warning(
            "intake not linked to case: intake=%s type=%s", intake_id, type(exc).__name__
        )


async def _record_video(
    c: Container, conversation_id: int, phone_e164: str, media: MediaRef, now: datetime
) -> None:
    """Receipt record of a customer video (Phase 2 downloads it). Best effort: a missing table
    or DB blip never stops the turn; the synthesized marker still counts it for the intake."""
    intake = await _collecting_intake_or_none(c, conversation_id)
    try:
        await c.media.record(
            conversation_id,
            phone_e164,
            intake.id if intake else None,
            "video",
            media.media_id,
            media.mime_type,
            now,
        )
    except Exception as exc:
        logger.warning(
            "video receipt not recorded: conversation=%s type=%s",
            conversation_id,
            type(exc).__name__,
        )


async def _continue_intake(
    c: Container,
    event: InboundText,
    wa_cfg: WhatsAppConfig,
    phone: str | None,
    conversation_id: int,
    batch: Batch,
    intake: ComplaintIntake,
    now: datetime,
    language: str,
) -> bool:
    """Answer a batch of a collecting intake: facts in, next fixed question (or hand-over) out.
    No agent call. An unconfigured LLM still counts media markers and person/threat words."""
    llm = await active_llm(c.settings, c.config)
    owned = await _intake_orders(c, event.wa_id, batch.text)
    facts = await _intake_facts(c, llm, intake, batch.text, owned)
    fresh = await _reload_controls(c, conversation_id, batch)
    if fresh is None:
        return False
    plan = await _intake_plan(
        c,
        fresh,
        conversation_id,
        intake,
        facts,
        owned,
        now,
        language,
        first_turn=False,
        will_send=_will_send(fresh, phone),
    )
    return await _deliver(c, event, fresh, wa_cfg, phone, conversation_id, batch, now, plan)


async def alert_owner(
    c: Container,
    wa_cfg: WhatsAppConfig,
    owner_number: str,
    case: SupportCase,
    text: str | None = None,
) -> None:
    """Page the store owner that a new support case is waiting for a human.

    The case ack promises the customer a reply within 48 hours in this same chat -- without this
    notification nobody learns the customer is waiting. The ``alert`` notification is claimed on
    the case first so it goes out once; a failed send releases the claim, but nothing retries the
    ``alert`` kind -- the first reminder (4 h, or 1 h if urgent) is the safety net.
    An unset ``owner_alert_number`` degrades silently (same posture as an empty
    ``allowlist_phones``) and claims nothing. A claim that fails on a store error still sends:
    a possible duplicate page is better than a silent case.
    ``text`` overrides the standard open-case text (the complaint-intake evidence summary).
    """
    if not owner_number:
        return
    now = datetime.now(UTC)
    claimed = True
    try:
        claimed = await c.cases.claim_notification(case.id, "alert", now)
    except Exception as exc:
        logger.warning(
            "owner case alert claim failed: case=%s type=%s", case.id, type(exc).__name__
        )
    if not claimed:
        return
    alert_text = open_alert_text(case) if text is None else text
    if await send_owner_text(c, wa_cfg, owner_number, alert_text):
        return
    try:
        await c.cases.release_notification(case.id, "alert")
    except Exception as exc:
        logger.warning(
            "owner case alert claim not released: case=%s type=%s", case.id, type(exc).__name__
        )


async def send_owner_text(
    c: Container, wa_cfg: WhatsAppConfig, owner_number: str, text: str
) -> bool:
    """Send one owner ops alert through the approved ``ops_alert_v2`` template (deliverable
    outside the 24 h customer-service window, unlike free text). Returns whether it was sent.

    A failure only warns and records a health event: the customer's reply already went out and
    must not be re-sent by a retry of the whole turn."""
    if not owner_number:
        return False
    try:
        result = await send_ops_alert(c.http, wa_cfg, owner_number, text)
    except WhatsAppSendError:
        logger.warning("owner case alert failed to send (transport error)")
        await record_event(c, KIND_TURN_FALLBACK, "owner_alert_failed")
        return False
    if not result.ok:
        # SendResult.error is already secret-redacted by whatsapp_sender._safe_error.
        logger.warning(
            "owner case alert failed: status=%s error=%s", result.status_code, result.error
        )
        await record_event(c, KIND_TURN_FALLBACK, "owner_alert_failed")
        return False
    return True


async def _recover_order_by_name(
    shopify: OrderSource, wa_id: str, text: str
) -> tuple[list[AuthorizedOrder], str | None]:
    """Recover an order the sender OWNS from an order-name token in their own message, and flag
    a number-shaped token that doesn't match the store's order-ID format.

    Runs on every order_tracking turn, not only when the phone lookup found nothing: a customer
    can own more than one order, or one placed under different contact info, so a message
    mentioning a different order number should still be checked even when the phone path already
    found something. ``resolve_by_order_name`` re-fetches the order live and enforces ownership,
    returning None both for "no such order" AND for "belongs to a different number" -- so
    nothing is revealed for an order the sender does not own, and a reply can never be used to
    enumerate order numbers.

    Returns ``(orders, format_hint)``: ``format_hint`` is set (and ``orders`` is empty) when the
    extracted candidate's digit count doesn't match ``ORDER_NUMBER_DIGIT_LENGTH`` -- Shopify is
    never queried for a token already known to be the wrong shape; the caller threads the hint
    to the agent so it can ask the customer to double-check their order ID instead of silently
    finding nothing, which reads to the customer as "that order doesn't exist."

    ``format_hint`` is ALSO set (again with ``orders`` empty) when a shape-valid candidate does
    not resolve to an order the sender owns -- so this case is distinct from "no order number
    was mentioned at all" (both had previously returned ``([], None)``) and the caller is not
    left guessing which happened. The hint stays non-enumerable: it never implies whether the
    order belongs to a different number or does not exist.
    """
    candidate = _extract_order_number_candidate(text)
    if candidate is None:
        return [], None
    digits = re.sub(r"[^0-9]", "", candidate)
    if len(digits) != ORDER_NUMBER_DIGIT_LENGTH:
        if len(digits) == ORDER_NUMBER_DIGIT_LENGTH + 1:
            # A same-shaped-but-one-digit-longer candidate is the leading signal that the
            # store's order numbers have grown past ORDER_NUMBER_DIGIT_LENGTH digits (Shopify
            # order numbers are sequential) -- surfaced here so that day is observable in logs
            # instead of silently telling every genuine customer their order ID is malformed.
            logger.warning(
                "order-number candidate is %d digits, one more than ORDER_NUMBER_DIGIT_LENGTH "
                "(%d) -- the store's order numbers may have grown past the configured length",
                len(digits),
                ORDER_NUMBER_DIGIT_LENGTH,
            )
        return [], (
            f"The customer mentioned a number that doesn't match our order ID format (ours "
            f"are exactly {ORDER_NUMBER_DIGIT_LENGTH} digits, e.g. "
            f"tavas{'9' * ORDER_NUMBER_DIGIT_LENGTH}) -- ask them to double-check and resend "
            f"their order ID."
        )
    order = await resolve_by_order_name(shopify, wa_id, candidate)
    if order is not None:
        return [order], None
    return [], (
        f"The customer gave the order number '{candidate}', but it is not linked to this "
        f"WhatsApp number -- it may belong to a different phone, or may not exist at all; "
        f"you cannot tell which, and must not imply either. Tell them, in your own words: "
        f"you could not find that order linked to this WhatsApp number, and ask if they "
        f"used a different phone number when placing the order -- if so, invite them to "
        f"message from that number, or share the order email so you can look into it "
        f"another way. Do not ask them to resend their order number (they already gave a "
        f"valid one). Guiding them to the different-phone or order-email path is itself how "
        f"you help here: it counts as answering the customer, and is NOT the reply "
        f"contract's case of 'genuinely cannot answer or resolve their request with what "
        f"you know' (you have told them exactly what to say and do next) -- so keep "
        f"'handoff' false for this reason alone; only set 'handoff' to true if the customer "
        f"explicitly asks to speak with a person."
    )


async def _agent_reply(
    c: Container,
    event: InboundText,
    history: list[Message],
    phone: str | None,
    is_vip: bool,
    llm: tuple[LLMProvider, str, str, dict[str, object] | None],
    controls: AdminControls,
    *,
    language: str,
    preferred: str | None = None,
    case_open: bool = False,
    forced_intent: Intent | None = None,
) -> AgentReply:
    """Classify, dispatch to the specialist, and return its reply (markdown stripped)."""
    provider, model, api_key, extra_params = llm
    if forced_intent is not None:
        # A greeting-menu tap: the customer chose the topic, so no LLM intent guess.
        intent: Intent = forced_intent
    else:
        async with timed("classify_intent"):
            intent = await classify_intent(
                provider,
                model,
                api_key,
                event.text,
                history=history,
                extra_params=extra_params,
            )
    # Classify FIRST, then resolve: resolve_by_phone re-fetches every mapped order live from
    # Shopify, and order_tracking/exchange are the only agents that read context.orders. Doing
    # it unconditionally put that latency on every "hi".
    orders: list[AuthorizedOrder] = []
    order_number_format_hint: str | None = None
    exchange_requests: list[ExchangeRequest] = []
    cancel_notes: str | None = None
    if intent in ("order_tracking", "exchange", "address_change"):
        # order_tracking Q&A reads from our database first (near-real-time via the
        # orders/create, orders/updated, customers/update webhooks), falling back to live
        # Shopify on a miss or database error. This does NOT apply to the Confirm/Cancel
        # mutation path (order_actions.py's resolve_by_gid) -- that keeps re-fetching from
        # Shopify directly, per Critical Rule 3.
        #
        # exchange CANNOT use the mirror-first path: check_exchange_eligibility depends
        # entirely on Fulfillment.delivered_at being accurate, and that field is populated
        # ONLY by a genuine live Shopify GraphQL read (see its docstring in shopify/models.py)
        # -- the webhook/mirror-ingestion path never sets it. A mirror-served order would
        # almost always show delivered_at=None, wrongly telling an eligible customer their
        # order "hasn't been delivered yet". So exchange always resolves via c.shopify
        # directly, accepting the extra live-Shopify latency on this rarer intent in exchange
        # for eligibility correctness.
        #
        # address_change likewise resolves live: the mirror's Order carries no shipping address,
        # so the address agent could not tell which orders are still editable from it.
        order_source: OrderSource = (
            c.shopify
            if intent in ("exchange", "address_change")
            else MirrorOrderSource(c.ingest, c.shopify)
        )
        async with timed("resolve_orders"):
            orders = await resolve_by_phone(order_source, c.ingest, event.wa_id)
            # Always attempted, not only when the phone path found nothing: a customer can own
            # more than one order, or ask about one placed under different contact info.
            # Ownership re-checked, live-refetched, non-enumerable inside resolve_by_order_name.
            extra_orders, order_number_format_hint = await _recover_order_by_name(
                order_source, event.wa_id, event.text
            )
            for extra in extra_orders:
                if not any(o.order.name == extra.order.name for o in orders):
                    orders.append(extra)
            if intent == "exchange":
                # A cheap DB-only read of our own store -- no mirror/live distinction applies
                # here, unlike order resolution above. Guarded exactly like the admin thread-
                # detail lookup (admin/router.py get_conversation_thread): a transient exchange-
                # store failure (DB blip, schema drift, connection issue) must never crash the
                # live customer's turn. The store sits behind the ExchangeStore Protocol, so the
                # concrete failure (asyncpg PostgresError, OSError, ...) is caught as Exception
                # here. On failure we degrade to an empty list -- identical to "no existing
                # exchange requests found", which is how exchange_requests is consumed downstream
                # (context.exchange_requests) -- and let the conversation flow continue rather
                # than raising.
                try:
                    exchange_requests = await c.exchanges.list_for_phone(phone or event.wa_id)
                except Exception as exc:
                    logger.warning(
                        "failed to load exchange requests for message %s: type=%s",
                        event.message_id,
                        type(exc).__name__,
                    )
            if intent == "order_tracking" and any(o.order.is_cancelled() for o in orders):
                # Only the already ownership-resolved `orders` are annotated; the lookup is
                # keyed on the sender's own ids (order_actions stores the raw wa_id). Guarded so
                # a store blip degrades to "no notes" instead of crashing the customer's turn.
                try:
                    actions = await c.ingest.find_order_actions_by_wa_ids(
                        list({phone or event.wa_id, event.wa_id, event.wa_id.lstrip("+")})
                    )
                    # Admin-written cancel reasons come from OUR OWN order_actions store keyed on
                    # the order gid (fix A) -- not the forgeable Shopify note, and reachable even
                    # though the mirror-sourced order carries no note. Only the sender's OWN
                    # cancelled orders (already ownership-resolved) are looked up, so nothing leaks.
                    admin_reasons = await admin_cancel_reasons_for(c.ingest, orders)
                    cancel_notes = cancel_notes_for(orders, actions, admin_reasons)
                except Exception as exc:
                    logger.warning(
                        "cancel-source lookup failed for message %s: type=%s",
                        event.message_id,
                        type(exc).__name__,
                    )
    if intent == "exchange":
        # Reverse rule (gap M1): an order the exchange flow could act on that already has an OPEN
        # Shopify return cannot also be exchanged. Decided here in deterministic code BEFORE the
        # exchange agent / LLM is reached, so the model never promises an exchange and no record is
        # created. c.shopify satisfies the ReturnContextReader Protocol (get_return_context).
        decision = await _exchange_blocked_by_open_return(
            c.shopify, orders, language, datetime.now(UTC)
        )
        if decision.scope_denied:
            # Owner-visible, once per turn: the returns read was denied for a missing read_returns
            # scope, so the exchange was declined + handed off (fail closed). Record it under
            # KIND_RETURN_SCOPE_DENIED (NOT a TURN_KIND): a scope-loss signal is traceable, never a
            # turn failure, so it never drives the turn_degraded alert.
            await record_event(
                c, KIND_RETURN_SCOPE_DENIED, "exchange_return_scope_denied", severity="warning"
            )
        if decision.reply is not None:
            return decision.reply

    async with timed("knowledge"):
        loader = KnowledgeLoader(c.config_repo, SEEDS_DIR)
        knowledge = await loader.assemble_all()
    context = AgentContext(
        wa_id=event.wa_id,
        phone_e164=phone or event.wa_id,
        user_text=event.text,
        history=history,
        orders=orders,
        is_vip=is_vip,
        knowledge=knowledge,
        provider=provider,
        model=model,
        api_key=api_key,
        extra_params=extra_params,
        # The admin's disclosure control, carried per-turn exactly like is_vip: order_tracking
        # renders only these fields into its prompt, so an unticked field never reaches the model.
        reveal_fields=tuple(controls.reveal_fields),
        language=language,
        order_number_format_hint=order_number_format_hint,
        exchange_requests=exchange_requests,
        cancel_notes=cancel_notes,
        open_case=case_open,
        # Thread the owner's size-change kill switch to the exchange agent: the size-change
        # guidance + JSON contract are gated at the PROMPT level (error_learnings 2026-12-12),
        # so with the switch OFF the agent behaves exactly as before the feature. Without this
        # flag the agent never learns the capability and the feature can never trigger live.
        size_change_enabled=controls.size_change == "on",
    )
    async with timed("agent_run"):
        agent_reply = await _run_agent(context, intent, c)
    if agent_reply.size_change is not None:
        # The exchange agent only reports facts; the deterministic offer step re-fetches the order
        # LIVE, re-checks ownership and eligibility, and returns the Confirm/Keep offer (or a fixed
        # too-late/case reply). It never mutates. The controls switch gates it a second time (the
        # agent only emits facts when it is on), fail-safe. Any raise here is caught by the
        # _answer_batch handler and degrades to the fixed fallback.
        if controls.size_change == "on":
            async with timed("size_change_offer"):
                outcome = await evaluate_size_change(
                    c.shopify,
                    c.ingest,
                    event.wa_id,
                    agent_reply.size_change,
                    language,
                    preferred=preferred,
                )
            agent_reply = replace(
                agent_reply,
                text=outcome.text,
                handoff=outcome.handoff,
                buttons=outcome.buttons,
                size_change=None,
                # When the offer hands over, keep the specific reason as a leading message: _deliver
                # sends it first, then the case_opened ack as a second message (owner 2026-12-12).
                handoff_pre_ack=outcome.text if outcome.handoff else None,
            )
        else:
            agent_reply = replace(agent_reply, size_change=None)
    if agent_reply.address_change is not None:
        # The address agent only reports facts; the deterministic step re-fetches the order LIVE,
        # re-checks ownership, merges, validates and builds the read-back with one button. It
        # never mutates (the only mutation is the later "Yes, update address" tap).
        async with timed("address_change_offer"):
            address_outcome = await evaluate_address_change(
                c.shopify,
                c.ingest,
                event.wa_id,
                agent_reply.address_change,
                language,
                preferred=preferred,
            )
        agent_reply = replace(
            agent_reply,
            text=address_outcome.text,
            handoff=address_outcome.handoff,
            buttons=address_outcome.buttons,
            address_change=None,
            handoff_pre_ack=address_outcome.text if address_outcome.handoff else None,
        )
    # Single sanitize choke point for every LLM specialist reply: strip any leaked
    # chain-of-thought <think> block FIRST (NVIDIA NIM safety net), then convert markdown to
    # WhatsApp-plain text. Deterministic replies (no think markers) pass strip_reasoning through
    # untouched.
    return replace(agent_reply, text=strip_markdown(strip_reasoning(agent_reply.text)))
