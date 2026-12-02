from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

from app.providers.base import Message
from app.store.base import ConversationStore

DEFAULT_WINDOW = 8
# A phone that was offline delivers old messages late; never backdate further than this, so a
# late delivery cannot sort deep into the thread or hide behind the unread marker.
MAX_BACKDATE = timedelta(seconds=60)


def inbound_created_at(timestamp: str, received_at: datetime) -> datetime:
    """The customer's send time from Meta's unix-seconds ``timestamp``, else ``received_at``.

    Stored as the inbound row's created_at so the admin thread shows customer messages in the
    order they were sent (2026-12-02 spec). A stamp in the future (clock skew) is clamped to
    ``received_at`` so a message can never sort after the bot's reply to it; an unparseable
    (incl. None), negative or out-of-range stamp falls back to the receipt time, and a stamp
    older than MAX_BACKDATE is floored to receipt time minus MAX_BACKDATE.
    """
    try:
        seconds = int(timestamp)
        if seconds < 0:
            return received_at
        sent = datetime.fromtimestamp(seconds, UTC)
    except (TypeError, ValueError, OverflowError, OSError):
        return received_at
    return max(min(sent, received_at), received_at - MAX_BACKDATE)


async def open_conversation(store: ConversationStore, wa_id: str) -> int:
    """Return the sender's conversation id, creating it on first contact, and bump its recency.

    A real inbound message IS genuine activity -- get_or_create no longer bumps an existing row
    (so display-only lookups don't corrupt recency), so the real-message path restores "recent
    activity floats to the top" via touch. Called exactly once per inbound message."""
    conversation_id = await store.get_or_create(wa_id)
    await store.touch(wa_id)
    return conversation_id


async def history_for(
    store: ConversationStore,
    conversation_id: int,
    window: int = DEFAULT_WINDOW,
    exclude_ids: Sequence[int] = (),
) -> list[Message]:
    """Recent turns as provider Message objects, oldest first. ``exclude_ids`` keeps the
    message(s) being answered out of the history (they are the prompt's user_text instead).
    Only user/assistant turns are replayed into the prompt."""
    stored = await store.recent_messages(conversation_id, window, exclude_ids=exclude_ids)
    history: list[Message] = []
    for m in stored:
        if m.role == "user":
            history.append(Message(role="user", content=m.content))
        elif m.role == "assistant":
            history.append(Message(role="assistant", content=m.content))
    return history


async def persist_turn(
    store: ConversationStore, conversation_id: int, assistant_reply: str
) -> int:
    """Persist the assistant reply, returning its new id so the caller can attach the WhatsApp
    wamid once the reply is actually sent (delivery tracking). The customer message(s) it answers
    were already stored at arrival (append_inbound); the caller marks them answered."""
    return await store.append_message(conversation_id, "assistant", assistant_reply)
