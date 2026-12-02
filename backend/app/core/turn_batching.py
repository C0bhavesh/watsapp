"""Burst batching for inbound customer messages (design spec 2026-12-02).

Every inbound message is stored at arrival (answered = false). The invocation that wins the
conversation's turn lease ("leader") waits a short debounce for more messages, answers ALL
unanswered messages with ONE reply via the caller's callback, then repeats for anything that
arrived meanwhile (at most MAX_ROUNDS), always releasing the lease. Invocations that lose the
claim simply return: their message is already stored and the leader picks it up.

Pure coordination: depends only on the ConversationStore Protocol, never on asyncpg, the LLM or
WhatsApp. No DB connection is held while sleeping -- each store call acquires its own connection
for its single statement (the Vercel pool is 2 connections per instance).
"""

import asyncio
import logging
import time
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from app.store.base import ConversationStore, StoredMessage

logger = logging.getLogger("app.core.turn_batching")

DEBOUNCE_SECONDS = 3.0
DEBOUNCE_CAP_SECONDS = 8.0
MAX_ROUNDS = 3
# Comfortably above the 120 s turn timeout (>= 30 s margin), so a live leader's lease never
# expires under it; a leader that died is replaced by the next inbound message once this passes.
LEASE_SECONDS = 180
MAX_BATCH_CHARS = 4000
# An unanswered customer row older than this is a leftover of an earlier failed/cut turn: it is
# marked answered and never folded into a new prompt (the customer long since moved on).
STALE_UNANSWERED_SECONDS = 900

Sleep = Callable[[float], Awaitable[None]]
Clock = Callable[[], float]


async def _real_sleep(seconds: float) -> None:
    await asyncio.sleep(seconds)


# Test seams: read at call time (never bound as default arguments), so tests can drive the
# debounce with a fake clock/sleep and the suite-wide conftest fixture can make it instant.
_sleep: Sleep = _real_sleep
_clock: Clock = time.monotonic


def monotonic_now() -> float:
    """The coordinator's clock (injectable in tests), for callers that track a turn budget."""
    return _clock()


@dataclass(frozen=True)
class Batch:
    """The unanswered customer messages one reply will answer, in arrival order."""

    ids: tuple[int, ...]
    text: str


# Contract: return True only AFTER the batch's ids are marked answered (return False to stop
# leading). The coordinator guards against a violation by never answering an id twice.
AnswerBatch = Callable[[Batch], Awaitable[bool]]
BeforeRound = Callable[[], Awaitable[bool]]


def new_turn_owner() -> str:
    """A random lease-owner id. Never logged together with PII."""
    return uuid.uuid4().hex


def combine_texts(texts: Sequence[str]) -> str:
    """Join a batch's texts in arrival order, one per line, capped at MAX_BATCH_CHARS so a long
    burst cannot blow up the prompt."""
    return "\n".join(texts)[:MAX_BATCH_CHARS]


def _ids(messages: Sequence[StoredMessage]) -> tuple[int, ...]:
    return tuple(m.id for m in messages if m.id is not None)


def _is_stale(message: StoredMessage, now: datetime) -> bool:
    if message.created_at is None:
        return False
    try:
        created = datetime.fromisoformat(message.created_at)
    except ValueError:
        return False
    if created.tzinfo is None:
        created = created.replace(tzinfo=UTC)
    return (now - created).total_seconds() > STALE_UNANSWERED_SECONDS


async def _drop_stale(
    store: ConversationStore, pending: Sequence[StoredMessage]
) -> list[StoredMessage]:
    """Mark stale leftovers answered (never answered, never in a prompt); return the rest."""
    now = datetime.now(UTC)
    stale = [m for m in pending if _is_stale(m, now) and m.id is not None]
    if not stale:
        return list(pending)
    await store.mark_answered([m.id for m in stale if m.id is not None])
    stale_ids = {m.id for m in stale}
    logger.info("stale unanswered messages cleared: count=%d", len(stale))
    return [m for m in pending if m.id not in stale_ids]


async def collect_batch(
    store: ConversationStore, conversation_id: int, pending: Sequence[StoredMessage]
) -> Batch | None:
    """Debounce, then take every unanswered message as the batch.

    Waits DEBOUNCE_SECONDS; while the set of unanswered ids keeps changing it waits again, never
    past DEBOUNCE_CAP_SECONDS in total. ``pending`` is the unanswered set read just before the
    first wait. Returns None if nothing is left unanswered by the end of the wait.
    """
    started = _clock()
    seen = _ids(pending)
    current: Sequence[StoredMessage] = pending
    while True:
        remaining = DEBOUNCE_CAP_SECONDS - (_clock() - started)
        if remaining <= 0:
            break
        await _sleep(min(DEBOUNCE_SECONDS, remaining))
        current = await store.unanswered_user_messages(conversation_id)
        ids = _ids(current)
        if ids == seen:
            break
        seen = ids
    # A row without an id can be neither marked answered nor excluded from history, so it is
    # skipped from the text AND the ids together: they can never disagree.
    usable = [m for m in current if m.id is not None]
    if not usable:
        return None
    return Batch(ids=_ids(usable), text=combine_texts([m.content for m in usable]))


async def _release(store: ConversationStore, conversation_id: int, owner: str) -> None:
    try:
        # Shielded: when the turn is being cancelled (timeout), a second cancel must not abort
        # the release mid-statement and leave the lease held for LEASE_SECONDS. CancelledError
        # is not an Exception, so it still propagates from here.
        await asyncio.shield(store.release_turn(conversation_id, owner))
    except Exception as exc:
        # A failed release must not mask the turn's own outcome; the lease expires on its own
        # after LEASE_SECONDS and the next inbound message takes over.
        logger.warning(
            "turn lease release failed: conversation=%s type=%s",
            conversation_id,
            type(exc).__name__,
        )


async def lead_turns(
    store: ConversationStore,
    conversation_id: int,
    answer: AnswerBatch,
    *,
    before_round: BeforeRound | None = None,
) -> int:
    """Lead this conversation's turn if no other invocation is, and answer what is unanswered.

    Per round: ``before_round`` (if given; False stops), debounce, then ``answer(batch)`` (False
    stops). Returns the number of batches answered -- 0 means another invocation leads (or there
    was nothing left to answer). An exception from a callback or the store propagates AFTER the
    lease is released; the batch's messages stay unanswered for the next trigger.

    ``answer`` must mark the batch's ids answered before returning True. If a batch overlaps ids
    already handed to ``answer`` in this call (marking failed or was forgotten), leading stops
    without answering again, so the customer never gets a duplicate reply.
    """
    rounds = 0
    handled: set[int] = set()
    for _attempt in range(MAX_ROUNDS):
        owner = new_turn_owner()
        now = datetime.now(UTC)
        if not await store.claim_turn(
            conversation_id, owner, now, now + timedelta(seconds=LEASE_SECONDS)
        ):
            return rounds
        try:
            while rounds < MAX_ROUNDS:
                pending = await _drop_stale(
                    store, await store.unanswered_user_messages(conversation_id)
                )
                if not pending:
                    break
                if before_round is not None and not await before_round():
                    return rounds
                batch = await collect_batch(store, conversation_id, pending)
                if batch is None:
                    break
                if handled & set(batch.ids):
                    logger.warning(
                        "turn batch already handled, not answering again: conversation=%s "
                        "messages=%d",
                        conversation_id,
                        len(batch.ids),
                    )
                    return rounds
                handled.update(batch.ids)
                rounds += 1
                logger.info(
                    "turn batch: conversation=%s round=%d messages=%d",
                    conversation_id,
                    rounds,
                    len(batch.ids),
                )
                if not await answer(batch):
                    return rounds
        finally:
            await _release(store, conversation_id, owner)
        # A message whose own claim failed just BEFORE the release above would otherwise wait
        # for the next inbound message: re-check after releasing and lead again if any is left.
        if rounds >= MAX_ROUNDS or not await store.unanswered_user_messages(conversation_id):
            return rounds
    return rounds
