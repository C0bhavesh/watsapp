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
    customer_support,
    exchange,
    order_tracking,
    policy,
    product_search,
    recommendations,
)
from app.agents.base import AgentContext, AgentReply
from app.agents.router import Intent, classify_intent
from app.channels.copy import copy_for
from app.channels.whatsapp_config import WhatsAppConfig, load_whatsapp_config
from app.channels.whatsapp_inbound import InboundText
from app.channels.whatsapp_sender import (
    WhatsAppSendError,
    send_ops_alert,
    send_text,
    send_typing_indicator,
)
from app.core.ack_detector import (
    bot_asked_question,
    classify_lone_emoji,
    is_pure_acknowledgement,
)
from app.core.cancel_source import cancel_notes_for
from app.core.case_alerts import fallback_alert_text, open_alert_text
from app.core.case_flow import ComplaintDecision, apply_complaint, decide_complaint
from app.core.case_models import SupportCase
from app.core.case_triage import is_strong_threat_language
from app.core.exchange_models import ExchangeRequest
from app.core.health import (
    KIND_SLOW_TURN,
    KIND_TURN_FALLBACK,
    KIND_TURN_TIMEOUT,
    record_event,
)
from app.core.memory import history_for, inbound_created_at, open_conversation, persist_turn
from app.core.mirror_order_source import MirrorOrderSource
from app.core.order_resolver import OrderSource, resolve_by_order_name, resolve_by_phone
from app.core.phone import normalize_phone
from app.core.sanitize import strip_markdown
from app.core.timing import timed
from app.core.turn_batching import Batch, lead_turns, monotonic_now
from app.deps import Container, active_llm
from app.knowledge.loader import SEEDS_DIR, KnowledgeLoader
from app.providers.base import LLMProvider, Message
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

# A turn that completes but takes longer than this is recorded as a slow_turn health event.
# 30 s, not 20: the 3-8 s burst debounce is part of every leader's turn, so a healthy leader
# already spends most of that before the LLM starts.
SLOW_TURN_SECONDS = 30.0

# Legacy handoff pause, now only the fallback when case tracking is unavailable (a handoff
# normally opens a support case instead). Self-expiring -- no admin action is needed to resume.
HANDOFF_PAUSE_WINDOW = timedelta(hours=24)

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
    return await customer_support.run(context)


async def run_turn(
    c: Container,
    event: InboundText,
    budget_seconds: float | None = None,
    siblings: Sequence[InboundText] = (),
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
    """
    timeout = (
        TURN_TIMEOUT_SECONDS
        if budget_seconds is None
        else min(budget_seconds, TURN_TIMEOUT_SECONDS)
    )
    started = time.monotonic()
    deadline_token = _turn_deadline.set(monotonic_now() + timeout)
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


async def _run_turn(
    c: Container, event: InboundText, siblings: Sequence[InboundText] = ()
) -> None:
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
            conversation_id, event.text, inbound_created_at(event.timestamp, now)
        )
        inbound_ids = [inbound_id]
        for sibling in siblings:
            inbound_ids.append(
                await c.conversations.append_inbound(
                    conversation_id, sibling.text, inbound_created_at(sibling.timestamp, now)
                )
            )
    paused_until = await c.conversations.get_paused_until(conversation_id)
    if paused_until is not None and now < paused_until:
        # Marked answered at once, so it is never answered after the pause ends -- together with
        # any leftovers (budget cut, round cap, kill switch, failed persist), so none of them is
        # pulled into a prompt once the pause expires.
        leftovers = await c.conversations.unanswered_user_messages(conversation_id)
        await c.conversations.mark_answered(
            sorted({*inbound_ids, *(m.id for m in leftovers if m.id is not None)})
        )
        logger.info(
            "inbound message stored but not answered: conversation %s is paused until %s",
            conversation_id, paused_until,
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
            inbound_id, conversation_id,
        )


class _BatchMarkFailedError(Exception):
    """Persist/mark failed (already recorded as a health event): stop leading, no leftover alarm."""


@dataclass(frozen=True)
class _ReplyPlan:
    """What one batch's reply is, decided before anything is persisted or sent."""

    reply_text: str
    decision: ComplaintDecision | None = None
    existing_case: SupportCase | None = None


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
    if paused_until is not None and now < paused_until:
        await c.conversations.mark_answered(batch.ids)
        logger.info(
            "batch of %d message(s) stored but not answered: conversation %s is paused until %s",
            len(batch.ids), conversation_id, paused_until,
        )
        return False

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
    if lone == "negative":
        return await _answer_negative_emoji(
            c, event, controls, wa_cfg, phone, conversation_id, batch, now, last_assistant
        )
    if lone is not None and not bot_asked_question(last_assistant):
        return await _mark_silently(c, conversation_id, batch, "lone emoji not answered")

    if is_pure_acknowledgement(batch.text, last_assistant):
        return await _mark_silently(
            c, conversation_id, batch, "pure acknowledgement not answered"
        )

    # An open support case changes two things below: the agent prompt (answer facts, leave the
    # complaint to the human) and the ack rule for a complaint message (decide_complaint).
    existing_case = await _open_case_or_none(c, conversation_id)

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
    if llm is None:
        await record_event(c, KIND_TURN_FALLBACK, "llm_not_configured")
        reply_text = copy_for("error_fallback", controls.default_language)
    else:
        try:
            agent = await _agent_reply(
                c, batch_event, history, phone, is_vip, llm, controls,
                case_open=existing_case is not None,
            )
            reply_text, handoff = agent.text, agent.handoff
        except Exception:
            # Each agent catches ProviderError itself; anything ELSE raised in this section (a
            # KeyError in prompt formatting, an unexpected store error) used to reach run_turn's
            # blanket handler, which logs and sends nothing. A specialist failure must degrade to
            # the fixed copy and still be delivered -- never silence.
            logger.exception("agent dispatch failed; degrading to the fixed fallback reply")
            await record_event(c, KIND_TURN_FALLBACK, "agent_exception")
            reply_text = copy_for("error_fallback", controls.default_language)
            handoff = False

    if not reply_text.strip():
        # A completion that's e.g. only a code fence, or an agent's own degraded reply, can strip
        # down to nothing -- never persist/send a blank WhatsApp message.
        reply_text = copy_for("error_fallback", controls.default_language)

    if lone is not None:
        # A lone emoji answering a bot question gets the AI reply, but never opens a case.
        handoff = False

    # A handoff (the agent's own judgment, or an unmistakable legal/fraud threat even when the
    # model missed it) is a complaint for a human: decide the deterministic ack now, record it on
    # the case only after the reply is persisted below. The broad threat detector only affects
    # urgency (categorize_case inside decide_complaint), never whether a case opens.
    handoff = handoff or is_strong_threat_language(batch.text)
    decision: ComplaintDecision | None = None
    if handoff:
        # Re-read: the admin may have resolved the case during the LLM call, and a resolved case
        # must not swallow this complaint as a quiet burst follow-up.
        existing_case = await _open_case_or_none(c, conversation_id)
        decision = decide_complaint(existing_case, now, controls.default_language, batch.text)

    fresh = await _reload_controls(c, conversation_id, batch)
    if fresh is None:
        return False
    return await _deliver(
        c, event, fresh, wa_cfg, phone, conversation_id, batch, now,
        _ReplyPlan(reply_text, decision, existing_case),
    )


async def _mark_silently(c: Container, conversation_id: int, batch: Batch, what: str) -> bool:
    """Answer a batch with nothing: stored, marked answered, never replied to and never sent to
    the LLM. Marked BEFORE returning True, per the coordinator's contract."""
    try:
        await c.conversations.mark_answered(batch.ids)
    except Exception as exc:
        logger.warning(
            "silent batch not marked answered: conversation=%s type=%s",
            conversation_id, type(exc).__name__,
        )
        await record_event(c, KIND_TURN_FALLBACK, "batch_mark_failed")
        raise _BatchMarkFailedError from exc
    logger.info("%s: conversation %s", what, conversation_id)
    return True


async def _answer_negative_emoji(
    c: Container,
    event: InboundText,
    controls: AdminControls,
    wa_cfg: WhatsAppConfig,
    phone: str | None,
    conversation_id: int,
    batch: Batch,
    now: datetime,
    last_assistant: str | None,
) -> bool:
    """One fixed "what went wrong?" for a lone negative emoji: no LLM call, no case, no alert.
    Asked once: a second lone negative emoji right after it gets no reply."""
    if last_assistant == copy_for("emoji_sorry", controls.default_language):
        return await _mark_silently(
            c, conversation_id, batch, "repeated negative emoji not answered"
        )
    fresh = await _reload_controls(c, conversation_id, batch)
    if fresh is None:
        return False
    return await _deliver(
        c, event, fresh, wa_cfg, phone, conversation_id, batch, now,
        _ReplyPlan(copy_for("emoji_sorry", fresh.default_language)),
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
            conversation_id, len(batch.ids),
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
                conversation_id, type(exc).__name__,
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
    try:
        async with timed("persist_turn"):
            assistant_message_id = await persist_turn(
                c.conversations, conversation_id, reply_text
            )
            await c.conversations.mark_answered(batch.ids)
    except Exception as exc:
        logger.warning(
            "batch not marked answered, leaving it for the next turn: conversation=%s "
            "messages=%d type=%s",
            conversation_id, len(batch.ids), type(exc).__name__,
        )
        await record_event(c, KIND_TURN_FALLBACK, "batch_mark_failed")
        raise _BatchMarkFailedError from exc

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
    elif will_send and existing_case is not None:
        await _touch_case(c, existing_case, now)

    # `will_send` comes from the freshly re-read controls above (shadow / not-allowlisted never
    # send). persist still runs for a shadow turn; case recording does not.
    if not will_send:
        return True

    async with timed("send_text"):
        result = await send_text(c.http, wa_cfg, event.wa_id, reply_text)
    if not result.ok:
        # SendResult.error is already secret-redacted by whatsapp_sender._safe_error, so it is
        # safe to log directly.
        logger.warning(
            "whatsapp send failed: status=%s error=%s", result.status_code, result.error
        )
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
        await _alert_owner(c, wa_cfg, controls.owner_alert_number, outcome_case)
    elif fell_back:
        await _send_owner_text(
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
            conversation_id, type(exc).__name__,
        )
        return None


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
            conversation_id, type(exc).__name__,
        )
        await record_event(c, KIND_TURN_FALLBACK, "case_record_failed")
        return None


async def _touch_case(c: Container, case: SupportCase, now: datetime) -> None:
    """Note a non-complaint customer message on the open case (best effort)."""
    try:
        await c.cases.touch_customer(case.id, now, complaint=False)
    except Exception as exc:
        logger.warning("case touch failed: case=%s type=%s", case.id, type(exc).__name__)


async def _alert_owner(
    c: Container, wa_cfg: WhatsAppConfig, owner_number: str, case: SupportCase,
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
    if await _send_owner_text(c, wa_cfg, owner_number, alert_text):
        return
    try:
        await c.cases.release_notification(case.id, "alert")
    except Exception as exc:
        logger.warning(
            "owner case alert claim not released: case=%s type=%s", case.id, type(exc).__name__
        )


async def _send_owner_text(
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
                len(digits), ORDER_NUMBER_DIGIT_LENGTH,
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
    case_open: bool = False,
) -> AgentReply:
    """Classify, dispatch to the specialist, and return its reply (markdown stripped)."""
    provider, model, api_key, extra_params = llm
    async with timed("classify_intent"):
        intent = await classify_intent(
            provider, model, api_key, event.text, history=history, extra_params=extra_params
        )
    # Classify FIRST, then resolve: resolve_by_phone re-fetches every mapped order live from
    # Shopify, and order_tracking/exchange are the only agents that read context.orders. Doing
    # it unconditionally put that latency on every "hi".
    orders: list[AuthorizedOrder] = []
    order_number_format_hint: str | None = None
    exchange_requests: list[ExchangeRequest] = []
    cancel_notes: str | None = None
    if intent in ("order_tracking", "exchange"):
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
        order_source: OrderSource = (
            c.shopify if intent == "exchange" else MirrorOrderSource(c.ingest, c.shopify)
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
                    cancel_notes = cancel_notes_for(orders, actions)
                except Exception as exc:
                    logger.warning(
                        "cancel-source lookup failed for message %s: type=%s",
                        event.message_id,
                        type(exc).__name__,
                    )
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
        language=controls.default_language,
        order_number_format_hint=order_number_format_hint,
        exchange_requests=exchange_requests,
        cancel_notes=cancel_notes,
        open_case=case_open,
    )
    async with timed("agent_run"):
        agent_reply = await _run_agent(context, intent, c)
    return replace(agent_reply, text=strip_markdown(agent_reply.text))
