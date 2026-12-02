# Message Arrival Storage and Burst Batching Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Every customer WhatsApp message is stored the moment it arrives (stamped with the customer's send time), and a burst of 2-3 quick messages is answered by ONE reply that considers all of them, without ever leaving a message unanswered.

**Architecture:** `messages.answered` marks which customer rows a reply has considered; `conversations.turn_owner/turn_lease_until` is a per-conversation lease taken by one atomic conditional `UPDATE ... RETURNING`. A new pure coordinator `app/core/turn_batching.py` (depends only on the `ConversationStore` Protocol) claims the lease, debounces (3 s, restarting, capped at 8 s), hands each batch to a callback, repeats for late arrivals (max 3 rounds) and always releases the lease. `core/conversation.py` stores the inbound row at arrival, then lets the coordinator drive the UNCHANGED reply pipeline once per batch.

**Tech Stack:** Python 3.12+ (dev machine PATH `python` is 3.14), FastAPI, asyncpg via `LazyPool`, pytest + pytest-asyncio (`asyncio_mode = "auto"`), ruff, mypy.

**Spec:** `docs/superpowers/specs/2026-12-02-message-batching-design.md`

## Global Constraints

- Gates, run from `backend/`, green before EVERY commit: `python -m pytest -q -p no:warnings`, `python -m ruff check .`, `python -m mypy app`.
- Constants (exact): `DEBOUNCE_SECONDS = 3.0`, `DEBOUNCE_CAP_SECONDS = 8.0`, `MAX_ROUNDS = 3`, `LEASE_SECONDS = 90`, `MAX_BATCH_CHARS = 4000` -- all in `app/core/turn_batching.py`.
- SQL rule (production incident 2026-12-02): NEVER write `$n - $m::interval` (or any parameter arithmetic) in asyncpg SQL -- it fails to PREPARE on Postgres. Compute every timestamp/cutoff in Python and pass plain `datetime` parameters. Any `$n` used twice in one statement must carry an explicit cast. Nullable parameters whose type Postgres cannot infer get an explicit cast (`$3::timestamptz`, `$1::bigint[]`).
- Every new or changed SQL statement gets a SQL-shape test (fake connection, exact text + args). Before merge the controller verifies the new statements with a `PREPARE` on temp tables through the Supabase MCP (Task 2 Step 9). Implementers never touch the live database.
- `claim_turn` is ONE atomic conditional `UPDATE ... WHERE ... RETURNING id` -- no SELECT-then-UPDATE.
- The asyncpg pool is `max_size=2` per Vercel instance: the debounce sleep must NOT hold a DB connection. Every store method acquires a connection for its own statement only (`async with self._pool.acquire()` inside the method); the coordinator never holds a connection across `await _sleep(...)`.
- In-memory and Postgres stores have identical semantics, proven by the SAME parity scenarios (`tests/store/batching_cases.py`) run against both; the Postgres run is gated on `TEST_DATABASE_URL` (pattern: `tests/store/test_health_store_pg.py`). Never point `TEST_DATABASE_URL` at production.
- Layering: `app/core/turn_batching.py` imports only stdlib + `app.store.base` (Protocol + `StoredMessage`). No `asyncpg` outside `app/store/`.
- Logs carry ids/counts only -- never message text, phone numbers or `turn_owner` values next to PII.
- The LLM never triggers a mutation; ownership checks (`resolve_by_phone`, `resolve_by_order_name`) and `_agent_reply` logic are untouched -- the combined batch text only feeds the same classifier/agents.
- Unchanged behaviors that existing tests pin and must stay green without edits: `tests/core/test_typing_indicator_wiring.py`, `tests/core/test_turn_health_events.py`, `tests/core/test_conversation.py`, every `tests/test_whatsapp_webhook.py` test except the one listed in Task 3.
- Existing tests that ARE deliberately changed (and only these): `tests/core/test_memory.py` (Task 3, `persist_turn` is assistant-only), `tests/test_whatsapp_webhook.py::test_post_text_event_send_mode_off_does_not_send` (Task 3, patch target `load_history` -> `open_conversation`), `tests/conftest.py` (Task 5, adds an instant-debounce autouse fixture). Never weaken an assertion silently; if any other existing test fails, stop and report it.
- `append_message` (Postgres) writes the new `answered` column, so the code REQUIRES the migration to be applied before deploy (Task 6 order).
- Never `git push`. Never apply migrations, never change Vercel/env/deploy config, never schedule jobs -- Task 6 is controller + owner only.
- Commit trailer on every commit, exactly: `Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>`
- Out of scope (do not build): queue/reply-first webhook, cheaper classifier, admin template bubbles, merging several messages that arrive inside ONE Meta delivery (see self-review notes), per-feature flag.

## File Structure

| File | Responsibility |
|---|---|
| `backend/app/store/schema.sql` (modify) | Source-of-truth DDL: `messages.answered`, `idx_messages_unanswered`, `conversations.turn_owner`, `conversations.turn_lease_until` |
| `backend/app/store/base.py` (modify) | `StoredMessage.id`; `ConversationStore` Protocol additions |
| `backend/app/store/memory.py` (modify) | `InMemoryConversationStore` batching methods, (created_at, id) read ordering |
| `backend/app/store/postgres.py` (modify) | `PostgresConversationStore` batching methods, `_stored_message` helper, id tie-break ordering |
| `backend/app/core/memory.py` (modify) | `inbound_created_at`, `open_conversation`, `history_for`, `load_history` (composition), assistant-only `persist_turn` |
| `backend/app/core/turn_batching.py` (create) | Constants, `Batch`, `combine_texts`, `collect_batch`, `lead_turns`, lease release |
| `backend/app/core/conversation.py` (modify) | Store at arrival; `_will_send`; `_answer_batch`; wiring to `lead_turns` |
| `backend/tests/conftest.py` (modify) | Autouse instant debounce for the whole suite |

Test files: `tests/store/batching_cases.py` (shared scenarios, not collected), `tests/store/test_turn_batching_store.py`, `tests/store/test_turn_batching_store_pg.py`, `tests/store/test_turn_batching_store_shape.py`, `tests/core/test_memory.py` (rewrite), `tests/core/test_arrival_storage.py`, `tests/admin/test_thread_arrival_order.py`, `tests/core/test_turn_batching.py`, `tests/core/test_turn_batching_wiring.py`.

---

### Task 1: Schema DDL and in-memory store (with shared parity scenarios)

**Files:**
- Modify: `backend/app/store/schema.sql` (insert after line 164, `ALTER TABLE messages ADD COLUMN IF NOT EXISTS sender text;`)
- Modify: `backend/app/store/base.py:475-481` (`StoredMessage`)
- Modify: `backend/app/store/memory.py` (`_MessageRow` ~80-103, `_message_view` ~106-114, `InMemoryConversationStore` ~1043-1311)
- Create: `backend/tests/store/batching_cases.py`
- Test: `backend/tests/store/test_turn_batching_store.py`

**Interfaces:**
- Consumes: nothing new.
- Produces (exact; Task 2 adds the same signatures to the Protocol and Postgres):
  - `StoredMessage(role: str, content: str, created_at: str | None, delivery_status: str | None = None, sender: str | None = None, id: int | None = None)` -- `id` is populated by EVERY store read from now on.
  - `InMemoryConversationStore.append_inbound(conversation_id: int, content: str, created_at: datetime | None = None) -> int`
  - `InMemoryConversationStore.unanswered_user_messages(conversation_id: int) -> list[StoredMessage]` (role `user`, not answered, ordered by id)
  - `InMemoryConversationStore.mark_answered(message_ids: Sequence[int]) -> None`
  - `InMemoryConversationStore.claim_turn(conversation_id: int, owner: str, now: datetime, lease_until: datetime) -> bool`
  - `InMemoryConversationStore.release_turn(conversation_id: int, owner: str) -> None`
  - `InMemoryConversationStore.recent_messages(conversation_id: int, limit: int, exclude_ids: Sequence[int] = ()) -> list[StoredMessage]`
  - `append_message` rows are ALWAYS `answered = True`; only `append_inbound` creates unanswered rows.
  - Reads (`recent_messages`, `find_messages_by_user_id`, `last_messages_by_user_ids`) order by `(created_at, id)` -- matches Postgres `ORDER BY created_at, id` after Task 2.
  - `tests/store/batching_cases.py::CASES: list[Callable[[ConversationStore, str], Awaitable[None]]]`

- [ ] **Step 1: Add the DDL to `schema.sql`**

Insert this block immediately after the line `ALTER TABLE messages ADD COLUMN IF NOT EXISTS sender text;` (currently line 164):

```sql

-- Message arrival storage + burst batching (2026-12-02,
-- docs/superpowers/specs/2026-12-02-message-batching-design.md). A customer row stored at ARRIVAL
-- (ConversationStore.append_inbound) starts answered = false and is flipped to true by
-- mark_answered once a reply that considered it is persisted (or at once when the chat is paused).
-- Every other insert path (assistant replies, admin manual replies) writes answered = true
-- explicitly. The column DEFAULT is true ON PURPOSE (owner/controller decision 2026-12-02): every
-- existing row, and any customer row written by pre-batching code (between the migration and the
-- deploy, or after a rollback), counts as already answered and can never be answered twice; only
-- append_inbound writes answered = false, explicitly. Adding the column with a constant DEFAULT
-- fills existing rows with true, so NO backfill UPDATE is needed. NOTE: an OWNER-RUN manual
-- migration -- nothing in the app executes schema.sql automatically; documented here as the
-- source-of-truth DDL.
ALTER TABLE messages ADD COLUMN IF NOT EXISTS answered boolean NOT NULL DEFAULT true;
-- Partial index: the coordinator's unanswered_user_messages read is
-- WHERE conversation_id = $1 AND role = 'user' AND NOT answered, and almost every row is answered.
CREATE INDEX IF NOT EXISTS idx_messages_unanswered ON messages (conversation_id)
    WHERE role = 'user' AND NOT answered;
-- Per-conversation turn lease: exactly one webhook invocation (the "leader") answers a burst.
-- claim_turn is one atomic conditional UPDATE (free, or lease expired); release_turn clears it
-- only for the same owner. turn_owner is a random uuid4 hex, never PII.
ALTER TABLE conversations ADD COLUMN IF NOT EXISTS turn_owner text;
ALTER TABLE conversations ADD COLUMN IF NOT EXISTS turn_lease_until timestamptz;
```

- [ ] **Step 2: Add `id` to `StoredMessage` in `backend/app/store/base.py`**

Replace:

```python
@dataclass(frozen=True)
class StoredMessage:
    role: str
    content: str
    created_at: str | None
    delivery_status: str | None = None
    sender: str | None = None
```

with:

```python
@dataclass(frozen=True)
class StoredMessage:
    role: str
    content: str
    created_at: str | None
    delivery_status: str | None = None
    sender: str | None = None
    # The messages-row id (message batching, 2026-12-02): the coordinator marks exactly these ids
    # answered and excludes them from the LLM history. Populated by every store read; defaulted so
    # keyword construction sites stay valid.
    id: int | None = None
```

- [ ] **Step 3: Write the shared parity scenarios `backend/tests/store/batching_cases.py`**

```python
"""Store-agnostic parity scenarios for message batching (2026-12-02 spec).

Each case gets a fresh ConversationStore and a unique user_id and asserts one behavior. The SAME
functions run against InMemoryConversationStore (test_turn_batching_store.py) and, gated on
TEST_DATABASE_URL, PostgresConversationStore (test_turn_batching_store_pg.py), so the two
implementations are held to identical semantics. Not collected by pytest (no test_ prefix).
"""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta

from app.store.base import ConversationStore

T0 = datetime(2026, 12, 2, 10, 0, 0, tzinfo=UTC)


def _at(stamp: str | None) -> datetime:
    assert stamp is not None
    return datetime.fromisoformat(stamp)


async def case_append_inbound_keeps_arrival_order_and_send_time(
    store: ConversationStore, user_id: str
) -> None:
    conv = await store.get_or_create(user_id)
    first = await store.append_inbound(conv, "where is my order", T0)
    second = await store.append_inbound(conv, "tavas1234", T0)
    pending = await store.unanswered_user_messages(conv)
    assert [m.id for m in pending] == [first, second]
    assert [m.content for m in pending] == ["where is my order", "tavas1234"]
    assert [m.role for m in pending] == ["user", "user"]
    assert [_at(m.created_at) for m in pending] == [T0, T0]


async def case_append_inbound_defaults_created_at_to_now(
    store: ConversationStore, user_id: str
) -> None:
    conv = await store.get_or_create(user_id)
    before = datetime.now(UTC) - timedelta(seconds=30)
    await store.append_inbound(conv, "hi", None)
    (message,) = await store.unanswered_user_messages(conv)
    assert before <= _at(message.created_at) <= datetime.now(UTC) + timedelta(seconds=30)


async def case_only_inbound_user_rows_are_unanswered(
    store: ConversationStore, user_id: str
) -> None:
    conv = await store.get_or_create(user_id)
    await store.append_message(conv, "user", "seeded history")
    await store.append_message(conv, "assistant", "a reply")
    fresh = await store.append_inbound(conv, "new question", None)
    assert [m.id for m in await store.unanswered_user_messages(conv)] == [fresh]


async def case_mark_answered_by_ids(store: ConversationStore, user_id: str) -> None:
    conv = await store.get_or_create(user_id)
    one = await store.append_inbound(conv, "one", None)
    two = await store.append_inbound(conv, "two", None)
    await store.mark_answered([one])
    assert [m.id for m in await store.unanswered_user_messages(conv)] == [two]
    await store.mark_answered([])
    assert [m.id for m in await store.unanswered_user_messages(conv)] == [two]
    await store.mark_answered([two])
    assert await store.unanswered_user_messages(conv) == []


async def case_unanswered_is_per_conversation(store: ConversationStore, user_id: str) -> None:
    conv = await store.get_or_create(user_id)
    other = await store.get_or_create(user_id + "-other")
    await store.append_inbound(other, "not mine", None)
    mine = await store.append_inbound(conv, "mine", None)
    assert [m.id for m in await store.unanswered_user_messages(conv)] == [mine]


async def case_claim_turn_is_exclusive_under_concurrency(
    store: ConversationStore, user_id: str
) -> None:
    conv = await store.get_or_create(user_id)
    now = datetime.now(UTC)
    lease = now + timedelta(seconds=90)
    results = await asyncio.gather(
        store.claim_turn(conv, "owner-a", now, lease),
        store.claim_turn(conv, "owner-b", now, lease),
    )
    assert sorted(results) == [False, True]


async def case_expired_lease_can_be_stolen(store: ConversationStore, user_id: str) -> None:
    conv = await store.get_or_create(user_id)
    now = datetime.now(UTC)
    assert await store.claim_turn(conv, "dead-leader", now, now + timedelta(seconds=90))
    assert not await store.claim_turn(
        conv, "next", now + timedelta(seconds=89), now + timedelta(seconds=179)
    )
    assert await store.claim_turn(
        conv, "next", now + timedelta(seconds=90), now + timedelta(seconds=180)
    )


async def case_release_turn_only_by_owner(store: ConversationStore, user_id: str) -> None:
    conv = await store.get_or_create(user_id)
    now = datetime.now(UTC)
    lease = now + timedelta(seconds=90)
    assert await store.claim_turn(conv, "owner-a", now, lease)
    await store.release_turn(conv, "owner-b")
    assert not await store.claim_turn(conv, "owner-c", now, lease)
    await store.release_turn(conv, "owner-a")
    assert await store.claim_turn(conv, "owner-c", now, lease)


async def case_claim_turn_unknown_conversation_is_false(
    store: ConversationStore, user_id: str
) -> None:
    now = datetime.now(UTC)
    assert not await store.claim_turn(2**62, "owner", now, now + timedelta(seconds=90))


async def case_recent_messages_excludes_ids(store: ConversationStore, user_id: str) -> None:
    conv = await store.get_or_create(user_id)
    await store.append_message(conv, "user", "earlier question")
    await store.append_message(conv, "assistant", "earlier answer")
    batch = await store.append_inbound(conv, "the batch", None)
    excluded = await store.recent_messages(conv, 10, exclude_ids=[batch])
    assert [m.content for m in excluded] == ["earlier question", "earlier answer"]
    everything = await store.recent_messages(conv, 10)
    assert [m.content for m in everything] == ["earlier question", "earlier answer", "the batch"]


async def case_same_second_messages_keep_arrival_order(
    store: ConversationStore, user_id: str
) -> None:
    conv = await store.get_or_create(user_id)
    sent = datetime.now(UTC).replace(microsecond=0) - timedelta(seconds=5)
    one = await store.append_inbound(conv, "customer one", sent)
    two = await store.append_inbound(conv, "customer two", sent)
    await store.mark_answered([one, two])
    await store.append_message(conv, "assistant", "bot reply")
    expected = ["customer one", "customer two", "bot reply"]
    assert [m.content for m in await store.recent_messages(conv, 10)] == expected
    assert [m.content for m in await store.find_messages_by_user_id(user_id, 10)] == expected
    latest = await store.last_messages_by_user_ids([user_id])
    assert latest[user_id].content == "bot reply"


async def case_reads_carry_message_ids(store: ConversationStore, user_id: str) -> None:
    conv = await store.get_or_create(user_id)
    reply = await store.append_message(conv, "assistant", "hello")
    assert [m.id for m in await store.recent_messages(conv, 10)] == [reply]
    assert [m.id for m in await store.find_messages_by_user_id(user_id, 10)] == [reply]
    assert (await store.last_messages_by_user_ids([user_id]))[user_id].id == reply


Case = Callable[[ConversationStore, str], Awaitable[None]]

CASES: list[Case] = [
    case_append_inbound_keeps_arrival_order_and_send_time,
    case_append_inbound_defaults_created_at_to_now,
    case_only_inbound_user_rows_are_unanswered,
    case_mark_answered_by_ids,
    case_unanswered_is_per_conversation,
    case_claim_turn_is_exclusive_under_concurrency,
    case_expired_lease_can_be_stolen,
    case_release_turn_only_by_owner,
    case_claim_turn_unknown_conversation_is_false,
    case_recent_messages_excludes_ids,
    case_same_second_messages_keep_arrival_order,
    case_reads_carry_message_ids,
]
```

- [ ] **Step 4: Write the in-memory test `backend/tests/store/test_turn_batching_store.py`**

```python
"""In-memory run of the message-batching parity scenarios (see batching_cases.py)."""

import uuid

import pytest

from app.store.memory import InMemoryConversationStore
from tests.store.batching_cases import CASES, Case


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.__name__)
async def test_parity_in_memory(case: Case) -> None:
    await case(InMemoryConversationStore(), f"+91{uuid.uuid4().int % 10**10:010d}")
```

- [ ] **Step 5: Run it to verify it fails**

Run (from `backend/`): `python -m pytest tests/store/test_turn_batching_store.py -q -p no:warnings`
Expected: FAIL -- `AttributeError: 'InMemoryConversationStore' object has no attribute 'append_inbound'` (and `case_reads_carry_message_ids` fails on `id is None`).

- [ ] **Step 6: Implement in `backend/app/store/memory.py`**

6a. In `_MessageRow` (after the `sender: str | None = None` field, ~line 103) add:

```python
    # Message batching (2026-12-02): False only for a customer row stored at arrival by
    # append_inbound and not yet considered by a reply. Defaulted True so append_message rows
    # (assistant replies, admin replies, seeded history) never look unanswered -- the in-memory
    # analogue of the Postgres append_message writing answered = true explicitly.
    answered: bool = True
```

6b. Replace `_message_view` with:

```python
def _message_view(row: _MessageRow) -> StoredMessage:
    """Convert an internal mutable row to its frozen public view at the read boundary."""
    return StoredMessage(
        role=row.role,
        content=row.content,
        created_at=row.created_at,
        delivery_status=row.delivery_status,
        sender=row.sender,
        id=row.id,
    )


_MIN_TS = datetime.min.replace(tzinfo=UTC)


def _message_sort_key(row: _MessageRow) -> tuple[datetime, int]:
    """(created_at, id) -- mirrors the Postgres ORDER BY created_at, id. created_at can now be the
    customer's send time (append_inbound), so insertion order alone is no longer chronological, and
    two messages sent in the same second keep their arrival (id) order."""
    return (_parse_iso(row.created_at) or _MIN_TS, row.id)
```

6c. In `InMemoryConversationStore.__init__`, after `self._last_read_at: dict[int, datetime] = {}`, add:

```python
        # Turn lease (message batching, 2026-12-02): mirrors conversations.turn_owner /
        # turn_lease_until. claim_turn / release_turn are the only writers.
        self._turn_owner: dict[int, str] = {}
        self._turn_lease_until: dict[int, datetime] = {}
```

6d. Add this method to the class (next to `_conversation_id_of`):

```python
    def _ordered_rows(self, conversation_id: int) -> list[_MessageRow]:
        return sorted(self._messages.get(conversation_id, []), key=_message_sort_key)
```

6e. In `last_messages_by_user_ids`, replace:

```python
            rows = self._messages.get(conversation_id, [])
            if rows:
                result[user_id] = _message_view(rows[-1])
```

with:

```python
            rows = self._ordered_rows(conversation_id)
            if rows:
                result[user_id] = _message_view(rows[-1])
```

6f. Replace `recent_messages`:

```python
    async def recent_messages(self, conversation_id: int, limit: int) -> list[StoredMessage]:
        return [_message_view(r) for r in self._messages.get(conversation_id, [])[-limit:]]
```

with:

```python
    async def recent_messages(
        self, conversation_id: int, limit: int, exclude_ids: Sequence[int] = ()
    ) -> list[StoredMessage]:
        # exclude_ids: the batch being answered must not also appear as history (2026-12-02).
        excluded = set(exclude_ids)
        rows = [r for r in self._ordered_rows(conversation_id) if r.id not in excluded]
        return [_message_view(r) for r in rows[-limit:]]
```

6g. In `find_messages_by_user_id`, replace:

```python
        return [_message_view(r) for r in self._messages.get(conversation_id, [])[-limit:]]
```

with:

```python
        return [_message_view(r) for r in self._ordered_rows(conversation_id)[-limit:]]
```

6h. Add after `append_message`:

```python
    async def append_inbound(
        self, conversation_id: int, content: str, created_at: datetime | None = None
    ) -> int:
        # A customer message stored the moment it arrives (unanswered), stamped with the
        # customer's send time when known, else now -- mirrors the Postgres
        # COALESCE($3::timestamptz, now()).
        row = _MessageRow(
            id=self._message_next_id,
            role="user",
            content=content,
            created_at=(created_at or datetime.now(UTC)).isoformat(),
            wamid=None,
            delivery_status=None,
            answered=False,
        )
        self._message_next_id += 1
        self._messages.setdefault(conversation_id, []).append(row)
        self._messages_by_id[row.id] = row
        return row.id

    async def unanswered_user_messages(self, conversation_id: int) -> list[StoredMessage]:
        rows = [
            r
            for r in self._messages.get(conversation_id, [])
            if r.role == "user" and not r.answered
        ]
        return [_message_view(r) for r in sorted(rows, key=lambda r: r.id)]

    async def mark_answered(self, message_ids: Sequence[int]) -> None:
        for message_id in message_ids:
            row = self._messages_by_id.get(message_id)
            if row is not None:
                row.answered = True

    async def claim_turn(
        self, conversation_id: int, owner: str, now: datetime, lease_until: datetime
    ) -> bool:
        # Same predicate as the Postgres UPDATE: the row must exist, and the lease must be free
        # (turn_owner IS NULL) or expired (turn_lease_until <= now). No await between the check
        # and the write, so this is atomic under asyncio's cooperative scheduling.
        if conversation_id not in self._last_active_at:
            return False
        current = self._turn_owner.get(conversation_id)
        lease = self._turn_lease_until.get(conversation_id)
        if current is not None and not (lease is not None and lease <= now):
            return False
        self._turn_owner[conversation_id] = owner
        self._turn_lease_until[conversation_id] = lease_until
        return True

    async def release_turn(self, conversation_id: int, owner: str) -> None:
        if self._turn_owner.get(conversation_id) == owner:
            del self._turn_owner[conversation_id]
            self._turn_lease_until.pop(conversation_id, None)
```

- [ ] **Step 7: Run the parity tests and the existing store tests**

Run: `python -m pytest tests/store/test_turn_batching_store.py tests/store/test_conversation_store.py tests/store/test_chat_reads.py -q -p no:warnings`
Expected: PASS (12 parity cases + all existing).

- [ ] **Step 8: Gates and commit**

Run from `backend/`: `python -m pytest -q -p no:warnings`, `python -m ruff check .`, `python -m mypy app` -- all green.

```bash
git add backend/app/store/schema.sql backend/app/store/base.py backend/app/store/memory.py backend/tests/store/batching_cases.py backend/tests/store/test_turn_batching_store.py
git commit -m "feat(store): in-memory answered flag and turn lease for message batching" -m "Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

---

### Task 2: ConversationStore Protocol and Postgres implementation

**Files:**
- Modify: `backend/app/store/base.py:528-532` (`recent_messages`, `append_message` in `ConversationStore`)
- Modify: `backend/app/store/postgres.py` (`PostgresConversationStore` ~1660-2045; new module helper before the class)
- Create: `backend/tests/store/test_turn_batching_store_shape.py`
- Create: `backend/tests/store/test_turn_batching_store_pg.py`

**Interfaces:**
- Consumes: `StoredMessage.id` and `tests/store/batching_cases.py::CASES` (Task 1).
- Produces (Protocol `ConversationStore`, exact):
  - `async def recent_messages(self, conversation_id: int, limit: int, exclude_ids: Sequence[int] = ()) -> list[StoredMessage]`
  - `async def append_inbound(self, conversation_id: int, content: str, created_at: datetime | None = None) -> int`
  - `async def unanswered_user_messages(self, conversation_id: int) -> list[StoredMessage]`
  - `async def mark_answered(self, message_ids: Sequence[int]) -> None`
  - `async def claim_turn(self, conversation_id: int, owner: str, now: datetime, lease_until: datetime) -> bool`
  - `async def release_turn(self, conversation_id: int, owner: str) -> None`
  - Postgres implements all of them; module helper `_stored_message(r: asyncpg.Record) -> StoredMessage`.

- [ ] **Step 1: Write the SQL-shape tests `backend/tests/store/test_turn_batching_store_shape.py`**

```python
"""SQL-shape tests for the message-batching statements in PostgresConversationStore (no DB).

These pin the exact SQL text and bound args so a reviewer can diff them against Postgres'
semantics. They do NOT prove the SQL prepares -- in-memory tests passed the 2026-12-02 interval
bug. The controller additionally PREPAREs these statements on temp tables via the Supabase MCP.
"""

from datetime import UTC, datetime, timedelta
from typing import Any

from app.store.postgres import PostgresConversationStore

NOW = datetime(2026, 12, 2, 10, 0, tzinfo=UTC)


def _row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": 3,
        "role": "user",
        "content": "hi",
        "created_at": NOW,
        "delivery_status": None,
        "sender": None,
    }
    row.update(overrides)
    return row


class _FakeConn:
    def __init__(
        self,
        *,
        row: dict[str, Any] | None = None,
        rows: list[dict[str, Any]] | None = None,
        value: object = None,
    ) -> None:
        self._row = row
        self._rows = rows or []
        self._value = value
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    async def fetchrow(self, sql: str, *args: Any) -> dict[str, Any] | None:
        self.calls.append((sql, args))
        return self._row

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        self.calls.append((sql, args))
        return self._rows

    async def fetchval(self, sql: str, *args: Any) -> object:
        self.calls.append((sql, args))
        return self._value

    async def execute(self, sql: str, *args: Any) -> str:
        self.calls.append((sql, args))
        return "UPDATE 1"


class _FakePool:
    def __init__(self, conn: _FakeConn) -> None:
        self._conn = conn

    def acquire(self) -> Any:
        conn = self._conn

        class _Acq:
            async def __aenter__(self) -> _FakeConn:
                return conn

            async def __aexit__(self, *exc: object) -> bool:
                return False

        return _Acq()


def _store(conn: _FakeConn) -> PostgresConversationStore:
    return PostgresConversationStore(_FakePool(conn))  # type: ignore[arg-type]


async def test_append_inbound_inserts_an_unanswered_user_row_with_a_cast_timestamp() -> None:
    conn = _FakeConn(row={"id": 41})
    assert await _store(conn).append_inbound(7, "hi", NOW) == 41
    sql, args = conn.calls[0]
    assert sql == (
        "INSERT INTO messages (conversation_id, role, content, answered, created_at)"
        " VALUES ($1, 'user', $2, false, COALESCE($3::timestamptz, now())) RETURNING id"
    )
    assert args == (7, "hi", NOW)


async def test_append_inbound_passes_none_so_the_db_clock_stamps_it() -> None:
    conn = _FakeConn(row={"id": 42})
    await _store(conn).append_inbound(7, "hi", None)
    assert conn.calls[0][1] == (7, "hi", None)


async def test_append_message_writes_answered_true_explicitly() -> None:
    conn = _FakeConn(row={"id": 5})
    assert await _store(conn).append_message(7, "assistant", "reply") == 5
    sql, args = conn.calls[0]
    assert sql == (
        "INSERT INTO messages (conversation_id, role, content, sender, answered) VALUES"
        " ($1, $2, $3, $4, true) RETURNING id"
    )
    assert args == (7, "assistant", "reply", None)


async def test_unanswered_reads_user_rows_not_answered_in_id_order() -> None:
    conn = _FakeConn(rows=[_row()])
    messages = await _store(conn).unanswered_user_messages(7)
    sql, args = conn.calls[0]
    assert sql == (
        "SELECT id, role, content, created_at, delivery_status, sender FROM messages"
        " WHERE conversation_id = $1 AND role = 'user' AND NOT answered ORDER BY id"
    )
    assert args == (7,)
    assert messages[0].id == 3
    assert messages[0].content == "hi"
    assert messages[0].created_at == NOW.isoformat()


async def test_mark_answered_uses_a_bigint_array_and_skips_an_empty_list() -> None:
    conn = _FakeConn()
    await _store(conn).mark_answered([])
    assert conn.calls == []
    await _store(conn).mark_answered((3, 4))
    sql, args = conn.calls[0]
    assert sql == "UPDATE messages SET answered = true WHERE id = ANY($1::bigint[])"
    assert args == ([3, 4],)


async def test_claim_turn_is_one_conditional_update_with_python_timestamps() -> None:
    conn = _FakeConn(value=7)
    lease = NOW + timedelta(seconds=90)
    assert await _store(conn).claim_turn(7, "abc", NOW, lease) is True
    assert len(conn.calls) == 1
    sql, args = conn.calls[0]
    assert sql == (
        "UPDATE conversations SET turn_owner = $2, turn_lease_until = $4"
        " WHERE id = $1 AND (turn_owner IS NULL OR turn_lease_until <= $3)"
        " RETURNING id"
    )
    assert "::interval" not in sql and "now()" not in sql
    assert args == (7, "abc", NOW, lease)


async def test_claim_turn_is_false_when_no_row_is_returned() -> None:
    conn = _FakeConn(value=None)
    assert await _store(conn).claim_turn(7, "abc", NOW, NOW + timedelta(seconds=90)) is False


async def test_release_turn_clears_only_the_callers_lease() -> None:
    conn = _FakeConn()
    await _store(conn).release_turn(7, "abc")
    sql, args = conn.calls[0]
    assert sql == (
        "UPDATE conversations SET turn_owner = NULL, turn_lease_until = NULL"
        " WHERE id = $1 AND turn_owner = $2"
    )
    assert args == (7, "abc")


async def test_recent_messages_excludes_ids_and_breaks_ties_by_id() -> None:
    conn = _FakeConn(rows=[_row(id=2, content="b"), _row(id=1, content="a")])
    messages = await _store(conn).recent_messages(7, 8, exclude_ids=[9])
    sql, args = conn.calls[0]
    assert sql == (
        "SELECT id, role, content, created_at, delivery_status, sender FROM messages"
        " WHERE conversation_id = $1 AND NOT (id = ANY($3::bigint[]))"
        " ORDER BY created_at DESC, id DESC LIMIT $2"
    )
    assert args == (7, 8, [9])
    assert [m.content for m in messages] == ["a", "b"]
    await _store(conn).recent_messages(7, 8)
    assert conn.calls[1][1] == (7, 8, [])


async def test_thread_reads_break_created_at_ties_by_id() -> None:
    conn = _FakeConn(rows=[_row(user_id="+911")])
    await _store(conn).find_messages_by_user_id("+911", limit=5)
    find_sql, _ = conn.calls[0]
    assert "SELECT m.id, m.role, m.content, m.created_at, m.delivery_status, m.sender" in find_sql
    assert find_sql.endswith("ORDER BY m.created_at DESC, m.id DESC LIMIT $2")
    latest = await _store(conn).last_messages_by_user_ids(["+911"])
    last_sql, _ = conn.calls[1]
    assert "c.user_id, m.id, m.role" in last_sql
    assert last_sql.endswith("ORDER BY c.user_id, m.created_at DESC, m.id DESC")
    assert latest["+911"].id == 3
```

- [ ] **Step 2: Run it to verify it fails**

Run: `python -m pytest tests/store/test_turn_batching_store_shape.py -q -p no:warnings`
Expected: FAIL -- `AttributeError: 'PostgresConversationStore' object has no attribute 'append_inbound'` (and the `append_message`/`recent_messages`/thread-read SQL assertions differ).

- [ ] **Step 3: Extend the Protocol in `backend/app/store/base.py`**

Replace:

```python
    async def recent_messages(self, conversation_id: int, limit: int) -> list[StoredMessage]: ...

    async def append_message(
        self, conversation_id: int, role: str, content: str, sender: str | None = None
    ) -> int: ...
```

with:

```python
    # exclude_ids (message batching, 2026-12-02): ids of the batch being answered, which must not
    # also be replayed as history. Ordered oldest-first by (created_at, id).
    async def recent_messages(
        self, conversation_id: int, limit: int, exclude_ids: Sequence[int] = ()
    ) -> list[StoredMessage]: ...

    # Writes answered = true: a row stored through this method never needs a reply (assistant
    # replies, admin manual replies). Customer messages arrive through append_inbound instead.
    async def append_message(
        self, conversation_id: int, role: str, content: str, sender: str | None = None
    ) -> int: ...

    # --- Message arrival storage + burst batching (2026-12-02 spec) ---

    # Stores a customer (role='user') message the moment it arrives, answered = false, stamped
    # with the customer's send time when known (created_at) else the DB clock. Returns the id.
    async def append_inbound(
        self, conversation_id: int, content: str, created_at: datetime | None = None
    ) -> int: ...

    # role='user' AND NOT answered for this conversation, ordered by id (arrival order).
    async def unanswered_user_messages(self, conversation_id: int) -> list[StoredMessage]: ...

    # answered = true for exactly these ids. An empty sequence is a no-op.
    async def mark_answered(self, message_ids: Sequence[int]) -> None: ...

    # ONE atomic conditional UPDATE: takes the conversation's turn lease for `owner` until
    # `lease_until` if it is free or expired (turn_lease_until <= now). True = this caller leads.
    # `now`/`lease_until` are computed by the caller in Python (no SQL interval arithmetic).
    async def claim_turn(
        self, conversation_id: int, owner: str, now: datetime, lease_until: datetime
    ) -> bool: ...

    # Clears the lease only if `owner` still holds it (a late release never frees a successor's).
    async def release_turn(self, conversation_id: int, owner: str) -> None: ...
```

- [ ] **Step 4: Add the row helper in `backend/app/store/postgres.py`**

Immediately above `class PostgresConversationStore:` add:

```python
def _stored_message(r: asyncpg.Record) -> StoredMessage:
    return StoredMessage(
        role=str(r["role"]),
        content=str(r["content"]),
        created_at=r["created_at"].isoformat() if r["created_at"] else None,
        delivery_status=r["delivery_status"],
        sender=r["sender"],
        id=int(r["id"]),
    )
```

- [ ] **Step 5: Update the three existing reads in `PostgresConversationStore`**

5a. `last_messages_by_user_ids`: replace its `conn.fetch(...)` SQL and the dict comprehension with:

```python
            rows = await conn.fetch(
                "SELECT DISTINCT ON (c.user_id) c.user_id, m.id, m.role, m.content, m.created_at,"
                " m.delivery_status, m.sender"
                " FROM messages m JOIN conversations c ON c.id = m.conversation_id"
                " WHERE c.user_id = ANY($1)"
                " ORDER BY c.user_id, m.created_at DESC, m.id DESC",
                user_ids,
            )
        return {str(r["user_id"]): _stored_message(r) for r in rows}
```

5b. Replace the whole `recent_messages` method with:

```python
    async def recent_messages(
        self, conversation_id: int, limit: int, exclude_ids: Sequence[int] = ()
    ) -> list[StoredMessage]:
        # id DESC breaks created_at ties: customer messages are stamped with Meta's whole-second
        # send time, so two sent in the same second must keep their arrival (id) order.
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT id, role, content, created_at, delivery_status, sender FROM messages"
                " WHERE conversation_id = $1 AND NOT (id = ANY($3::bigint[]))"
                " ORDER BY created_at DESC, id DESC LIMIT $2",
                conversation_id,
                limit,
                list(exclude_ids),
            )
        return [_stored_message(r) for r in reversed(rows)]
```

5c. In `find_messages_by_user_id`, replace the SQL and the return with:

```python
            rows = await conn.fetch(
                "SELECT m.id, m.role, m.content, m.created_at, m.delivery_status, m.sender"
                " FROM messages m"
                " JOIN conversations c ON c.id = m.conversation_id"
                " WHERE c.user_id = $1 ORDER BY m.created_at DESC, m.id DESC LIMIT $2",
                user_id, limit,
            )
        return [_stored_message(r) for r in reversed(rows)]
```

(Keep the method's existing explanatory comment.)

- [ ] **Step 6: Update `append_message` and add the five new methods**

Replace the `append_message` SQL string with (keep the args):

```python
            row = await conn.fetchrow(
                "INSERT INTO messages (conversation_id, role, content, sender, answered) VALUES"
                " ($1, $2, $3, $4, true) RETURNING id",
                conversation_id,
                role,
                content,
                sender,
            )
```

Then add directly after `append_message`:

```python
    async def append_inbound(
        self, conversation_id: int, content: str, created_at: datetime | None = None
    ) -> int:
        # The customer's send time when known; COALESCE falls back to the DB clock, the same clock
        # domain as every other messages.created_at. The ::timestamptz cast pins $3's type so a
        # None still PREPAREs (error_learnings 2026-12-02: never leave a parameter's type to guess).
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "INSERT INTO messages (conversation_id, role, content, answered, created_at)"
                " VALUES ($1, 'user', $2, false, COALESCE($3::timestamptz, now())) RETURNING id",
                conversation_id,
                content,
                created_at,
            )
        return int(row["id"])

    async def unanswered_user_messages(self, conversation_id: int) -> list[StoredMessage]:
        # Served by the partial index idx_messages_unanswered.
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT id, role, content, created_at, delivery_status, sender FROM messages"
                " WHERE conversation_id = $1 AND role = 'user' AND NOT answered ORDER BY id",
                conversation_id,
            )
        return [_stored_message(r) for r in rows]

    async def mark_answered(self, message_ids: Sequence[int]) -> None:
        if not message_ids:
            return
        async with self._pool.acquire() as conn:
            await conn.execute(
                "UPDATE messages SET answered = true WHERE id = ANY($1::bigint[])",
                list(message_ids),
            )

    async def claim_turn(
        self, conversation_id: int, owner: str, now: datetime, lease_until: datetime
    ) -> bool:
        # ONE atomic conditional UPDATE. Two concurrent claims serialize on the row lock; the
        # second re-evaluates the WHERE after the first commits and matches nothing, so exactly
        # one caller gets a row back. now / lease_until are plain Python timestamps -- each
        # parameter is used once and its type is inferred from its column (no interval math).
        async with self._pool.acquire() as conn:
            claimed = await conn.fetchval(
                "UPDATE conversations SET turn_owner = $2, turn_lease_until = $4"
                " WHERE id = $1 AND (turn_owner IS NULL OR turn_lease_until <= $3)"
                " RETURNING id",
                conversation_id,
                owner,
                now,
                lease_until,
            )
        return claimed is not None

    async def release_turn(self, conversation_id: int, owner: str) -> None:
        async with self._pool.acquire() as conn:
            await conn.execute(
                "UPDATE conversations SET turn_owner = NULL, turn_lease_until = NULL"
                " WHERE id = $1 AND turn_owner = $2",
                conversation_id,
                owner,
            )
```

(`Sequence` and `datetime` are already imported at the top of `postgres.py`.)

- [ ] **Step 7: Run the shape tests**

Run: `python -m pytest tests/store/test_turn_batching_store_shape.py tests/store/test_turn_batching_store.py -q -p no:warnings`
Expected: PASS.

- [ ] **Step 8: Write the gated Postgres parity test `backend/tests/store/test_turn_batching_store_pg.py`**

```python
"""Gated real-Postgres run of the message-batching parity scenarios (see batching_cases.py).
Skips cleanly without TEST_DATABASE_URL (never point it at production). The fixture applies the
same idempotent DDL as schema.sql to the scratch database."""

import os
import uuid
from collections.abc import AsyncIterator

import pytest

from app.store.pg_factory import LazyPool
from app.store.postgres import PostgresConversationStore
from tests.store.batching_cases import CASES, Case

DSN = os.environ.get("TEST_DATABASE_URL", "")
pytestmark = pytest.mark.skipif(not DSN, reason="TEST_DATABASE_URL not set")

_DDL = """
ALTER TABLE messages ADD COLUMN IF NOT EXISTS answered boolean NOT NULL DEFAULT true;
CREATE INDEX IF NOT EXISTS idx_messages_unanswered ON messages (conversation_id)
    WHERE role = 'user' AND NOT answered;
ALTER TABLE conversations ADD COLUMN IF NOT EXISTS turn_owner text;
ALTER TABLE conversations ADD COLUMN IF NOT EXISTS turn_lease_until timestamptz;
"""


@pytest.fixture
async def pool() -> AsyncIterator[LazyPool]:
    p = LazyPool(DSN)
    async with p.acquire() as conn:
        await conn.execute(_DDL)
    yield p
    await p.close()


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.__name__)
async def test_parity_postgres(pool: LazyPool, case: Case) -> None:
    await case(PostgresConversationStore(pool), f"test-batching-{uuid.uuid4().hex}")
```

Run: `python -m pytest tests/store/test_turn_batching_store_pg.py -q -p no:warnings`
Expected: 12 SKIPPED (no `TEST_DATABASE_URL` on the dev machine). If a scratch DB is available, set `TEST_DATABASE_URL` and expect 12 PASSED.

- [ ] **Step 9: Controller-only PREPARE verification (NOT the implementer)**

The controller runs this ONE statement block through the Supabase MCP `execute_sql` before merge (temp tables shadow the real ones inside that session only; `PREPARE` never executes the real statement; nothing persists). Every `PREPARE` must succeed; the two `EXECUTE`s must return one row each.

```sql
CREATE TEMP TABLE conversations (
    id bigserial PRIMARY KEY, user_id text NOT NULL, paused_until timestamptz,
    last_active_at timestamptz NOT NULL DEFAULT now(), turn_owner text, turn_lease_until timestamptz
);
CREATE TEMP TABLE messages (
    id bigserial PRIMARY KEY, conversation_id bigint NOT NULL, role text NOT NULL,
    content text NOT NULL, created_at timestamptz NOT NULL DEFAULT now(), delivery_status text,
    sender text, answered boolean NOT NULL DEFAULT false
);
PREPARE p_append_inbound AS INSERT INTO messages (conversation_id, role, content, answered, created_at) VALUES ($1, 'user', $2, false, COALESCE($3::timestamptz, now())) RETURNING id;
PREPARE p_append_message AS INSERT INTO messages (conversation_id, role, content, sender, answered) VALUES ($1, $2, $3, $4, true) RETURNING id;
PREPARE p_unanswered AS SELECT id, role, content, created_at, delivery_status, sender FROM messages WHERE conversation_id = $1 AND role = 'user' AND NOT answered ORDER BY id;
PREPARE p_mark AS UPDATE messages SET answered = true WHERE id = ANY($1::bigint[]);
PREPARE p_claim AS UPDATE conversations SET turn_owner = $2, turn_lease_until = $4 WHERE id = $1 AND (turn_owner IS NULL OR turn_lease_until <= $3) RETURNING id;
PREPARE p_release AS UPDATE conversations SET turn_owner = NULL, turn_lease_until = NULL WHERE id = $1 AND turn_owner = $2;
PREPARE p_recent AS SELECT id, role, content, created_at, delivery_status, sender FROM messages WHERE conversation_id = $1 AND NOT (id = ANY($3::bigint[])) ORDER BY created_at DESC, id DESC LIMIT $2;
PREPARE p_find AS SELECT m.id, m.role, m.content, m.created_at, m.delivery_status, m.sender FROM messages m JOIN conversations c ON c.id = m.conversation_id WHERE c.user_id = $1 ORDER BY m.created_at DESC, m.id DESC LIMIT $2;
PREPARE p_last AS SELECT DISTINCT ON (c.user_id) c.user_id, m.id, m.role, m.content, m.created_at, m.delivery_status, m.sender FROM messages m JOIN conversations c ON c.id = m.conversation_id WHERE c.user_id = ANY($1) ORDER BY c.user_id, m.created_at DESC, m.id DESC;
INSERT INTO conversations (user_id) VALUES ('prepare-check');
EXECUTE p_append_inbound(1, 'x', NULL);
EXECUTE p_claim(1, 'owner', now(), now() + interval '90 seconds');
SELECT name, parameter_types FROM pg_prepared_statements ORDER BY name;
DEALLOCATE ALL;
DROP TABLE pg_temp.messages;
DROP TABLE pg_temp.conversations;
```

Expected `parameter_types`: `p_claim` = `{bigint,text,"timestamp with time zone","timestamp with time zone"}`, `p_append_inbound` = `{bigint,text,"timestamp with time zone"}`, `p_mark` = `{bigint[]}`, `p_recent` = `{bigint,bigint,bigint[]}`. Any PREPARE error blocks the merge.

- [ ] **Step 10: Gates and commit**

Run from `backend/`: `python -m pytest -q -p no:warnings`, `python -m ruff check .`, `python -m mypy app` -- all green.

```bash
git add backend/app/store/base.py backend/app/store/postgres.py backend/tests/store/test_turn_batching_store_shape.py backend/tests/store/test_turn_batching_store_pg.py
git commit -m "feat(store): Postgres answered flag, turn lease and id tie-break ordering" -m "Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

---

### Task 3: Store customer messages at arrival (assistant-only persist)

This task alone fixes Problem 1 (panel order): each turn still answers its own message, but the message is stored when it arrives with the customer's send time.

**Files:**
- Modify: `backend/app/core/memory.py` (whole file)
- Modify: `backend/app/core/conversation.py:42` (import), `:188-198` (history/pause block), `:269-272` (persist)
- Modify: `backend/tests/core/test_memory.py` (rewrite -- deliberate: `persist_turn` signature changed)
- Modify: `backend/tests/test_whatsapp_webhook.py:613-620` (deliberate: patch target)
- Create: `backend/tests/core/test_arrival_storage.py`, `backend/tests/admin/test_thread_arrival_order.py`

**Interfaces:**
- Consumes: `ConversationStore.append_inbound / mark_answered / unanswered_user_messages / recent_messages(..., exclude_ids)` (Task 2).
- Produces (exact, in `app.core.memory`):
  - `def inbound_created_at(timestamp: str, received_at: datetime) -> datetime`
  - `async def open_conversation(store: ConversationStore, wa_id: str) -> int`
  - `async def history_for(store: ConversationStore, conversation_id: int, window: int = DEFAULT_WINDOW, exclude_ids: Sequence[int] = ()) -> list[Message]`
  - `async def load_history(store: ConversationStore, wa_id: str, window: int = DEFAULT_WINDOW) -> tuple[int, list[Message]]` (kept; composition of the two above; still used by four test modules)
  - `async def persist_turn(store: ConversationStore, conversation_id: int, assistant_reply: str) -> int` (assistant row only)

- [ ] **Step 1: Rewrite `backend/tests/core/test_memory.py`**

```python
from datetime import UTC, datetime, timedelta

from app.core.memory import (
    history_for,
    inbound_created_at,
    load_history,
    open_conversation,
    persist_turn,
)
from app.store.memory import InMemoryConversationStore

RECEIVED = datetime(2026, 12, 2, 10, 0, 5, tzinfo=UTC)


async def test_first_load_creates_conversation_with_empty_history() -> None:
    store = InMemoryConversationStore()
    conversation_id, history = await load_history(store, "919999999999")
    assert conversation_id is not None
    assert history == []


async def test_persist_turn_stores_only_the_assistant_reply() -> None:
    store = InMemoryConversationStore()
    conversation_id = await open_conversation(store, "919999999999")
    inbound = await store.append_inbound(conversation_id, "where is my order", None)
    await store.mark_answered([inbound])
    await persist_turn(store, conversation_id, "let me check")
    _, history = await load_history(store, "919999999999")
    assert [m.content for m in history] == ["where is my order", "let me check"]
    assert [m.role for m in history] == ["user", "assistant"]


async def test_persist_turn_returns_the_assistant_message_id() -> None:
    store = InMemoryConversationStore()
    conversation_id = await open_conversation(store, "919876500060")
    msg_id = await persist_turn(store, conversation_id, "hello there")
    (stored,) = await store.recent_messages(conversation_id, 10)
    assert stored.id == msg_id and stored.role == "assistant"


async def test_same_wa_id_reuses_conversation() -> None:
    store = InMemoryConversationStore()
    id1 = await open_conversation(store, "919999999999")
    id2 = await open_conversation(store, "919999999999")
    assert id1 == id2


async def test_window_limits_history_length() -> None:
    store = InMemoryConversationStore()
    conversation_id = await open_conversation(store, "919999999999")
    for i in range(10):
        await store.append_message(conversation_id, "user", f"msg{i}")
        await persist_turn(store, conversation_id, f"reply{i}")
    assert len(await history_for(store, conversation_id, window=4)) == 4


async def test_history_for_excludes_the_batch_being_answered() -> None:
    store = InMemoryConversationStore()
    conversation_id = await open_conversation(store, "919999999999")
    await store.append_message(conversation_id, "user", "earlier")
    batch = await store.append_inbound(conversation_id, "now", None)
    history = await history_for(store, conversation_id, exclude_ids=[batch])
    assert [m.content for m in history] == ["earlier"]


def test_inbound_created_at_uses_the_meta_send_time() -> None:
    sent = RECEIVED - timedelta(seconds=4)
    assert inbound_created_at(str(int(sent.timestamp())), RECEIVED) == sent


def test_inbound_created_at_falls_back_to_receipt_time_when_unparseable() -> None:
    assert inbound_created_at("", RECEIVED) == RECEIVED
    assert inbound_created_at("not-a-number", RECEIVED) == RECEIVED
    assert inbound_created_at("9" * 30, RECEIVED) == RECEIVED


def test_inbound_created_at_clamps_a_future_stamp_to_receipt_time() -> None:
    future = RECEIVED + timedelta(minutes=5)
    assert inbound_created_at(str(int(future.timestamp())), RECEIVED) == RECEIVED
```

- [ ] **Step 2: Write `backend/tests/core/test_arrival_storage.py`**

```python
"""Arrival-time storage (2026-12-02 spec, Problem 1): the customer message is stored when it
arrives, stamped with Meta's send time, marked answered once the reply is persisted."""

import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import pytest

from app.admin.controls import AdminControls, save_controls
from app.agents.base import AgentContext, AgentReply
from app.channels.whatsapp_inbound import InboundText
from app.channels.whatsapp_sender import SendResult
from app.core import conversation as conv
from app.deps import Container, get_container, reset_container

PHONE = "+919999999999"
SENT_TS = str(int(time.time()) - 60)
SENT = datetime.fromtimestamp(int(SENT_TS), UTC)


def _event(text: str, timestamp: str = SENT_TS) -> InboundText:
    return InboundText(
        message_id="wamid.in.1", wa_id="919999999999", text=text, timestamp=timestamp
    )


@dataclass
class _Harness:
    c: Container
    sent: list[str] = field(default_factory=list)
    contexts: list[AgentContext] = field(default_factory=list)
    unanswered_during_agent: list[list[str]] = field(default_factory=list)


@pytest.fixture
async def h(master_key: str, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_Harness]:
    monkeypatch.setenv("APP_MASTER_KEY", master_key)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    reset_container()
    c = get_container()
    await c.config.set_secret("whatsapp:access_token", "tok")
    await c.config.set_secret("whatsapp:app_secret", "sec")
    await c.config.set_secret("whatsapp:verify_token", "vtok")
    await c.config.set_plain("whatsapp:phone_number_id", "123")
    await c.config.set_plain("whatsapp:waba_id", "456")
    await c.config.set_plain("whatsapp:api_version", "v23.0")
    await save_controls(c.config, AdminControls(send_mode="live"))
    # "vertex" is an env-auth provider -- active_llm resolves without a stored key.
    await c.config.set_plain("llm:active_provider", "vertex")
    harness = _Harness(c=c)

    async def fake_classify(*a: object, **k: object) -> str:
        return "customer_support"

    async def fake_assemble(self: object) -> dict[str, str]:
        return {}

    async def fake_run_agent(context: AgentContext, intent: str, container: object) -> AgentReply:
        harness.contexts.append(context)
        conversation_id = await c.conversations.get_or_create(PHONE)
        pending = await c.conversations.unanswered_user_messages(conversation_id)
        harness.unanswered_during_agent.append([m.content for m in pending])
        return AgentReply(text="hi there", handoff=False)

    async def fake_send_text(
        http: object, cfg: object, to: str, body: str, timeout: float = 20.0
    ) -> SendResult:
        harness.sent.append(body)
        return SendResult(ok=True, status_code=200, wamid="wamid.out", error=None)

    async def fake_typing(*a: object, **k: object) -> None:
        return None

    monkeypatch.setattr(conv, "classify_intent", fake_classify)
    monkeypatch.setattr(conv.KnowledgeLoader, "assemble_all", fake_assemble)
    monkeypatch.setattr(conv, "_run_agent", fake_run_agent)
    monkeypatch.setattr(conv, "send_text", fake_send_text)
    monkeypatch.setattr(conv, "send_typing_indicator", fake_typing)
    yield harness
    reset_container()


async def test_inbound_is_stored_before_the_llm_runs_with_the_meta_send_time(
    h: _Harness,
) -> None:
    await conv.run_turn(h.c, _event("where is my order"))
    assert h.unanswered_during_agent == [["where is my order"]]
    conversation_id = await h.c.conversations.get_or_create(PHONE)
    assert await h.c.conversations.unanswered_user_messages(conversation_id) == []
    stored = await h.c.conversations.recent_messages(conversation_id, 10)
    assert [(m.role, m.content) for m in stored] == [
        ("user", "where is my order"),
        ("assistant", "hi there"),
    ]
    assert stored[0].created_at == SENT.isoformat()
    assert h.sent == ["hi there"]


async def test_unparseable_timestamp_falls_back_to_receipt_time(h: _Harness) -> None:
    before = datetime.now(UTC) - timedelta(seconds=5)
    await conv.run_turn(h.c, _event("hello", timestamp=""))
    conversation_id = await h.c.conversations.get_or_create(PHONE)
    first = (await h.c.conversations.recent_messages(conversation_id, 10))[0]
    assert first.created_at is not None
    assert datetime.fromisoformat(first.created_at) >= before


async def test_paused_inbound_is_stored_and_marked_answered(h: _Harness) -> None:
    conversation_id = await h.c.conversations.get_or_create(PHONE)
    await h.c.conversations.pause_until(conversation_id, datetime.now(UTC) + timedelta(hours=1))
    await conv.run_turn(h.c, _event("still there?"))
    assert h.sent == [] and h.contexts == []
    assert await h.c.conversations.unanswered_user_messages(conversation_id) == []
    stored = await h.c.conversations.recent_messages(conversation_id, 10)
    assert [m.content for m in stored] == ["still there?"]


async def test_history_excludes_the_new_message_but_keeps_earlier_turns(h: _Harness) -> None:
    conversation_id = await h.c.conversations.get_or_create(PHONE)
    await h.c.conversations.append_message(conversation_id, "user", "earlier question")
    await h.c.conversations.append_message(conversation_id, "assistant", "earlier answer")
    await conv.run_turn(h.c, _event("new question"))
    (context,) = h.contexts
    assert context.user_text == "new question"
    assert [m.content for m in context.history] == ["earlier question", "earlier answer"]


async def test_shadow_mode_persists_the_reply_and_marks_the_message_answered(
    h: _Harness,
) -> None:
    await save_controls(h.c.config, AdminControls(send_mode="shadow"))
    await conv.run_turn(h.c, _event("hello"))
    assert h.sent == []
    conversation_id = await h.c.conversations.get_or_create(PHONE)
    assert await h.c.conversations.unanswered_user_messages(conversation_id) == []
    assert len(await h.c.conversations.recent_messages(conversation_id, 10)) == 2
```

Note on the "earlier turns" test: the seeded rows are stamped now, the new inbound with `SENT` (60 s earlier), so history order is by `(created_at, id)`; the new message is excluded either way.

- [ ] **Step 3: Write `backend/tests/admin/test_thread_arrival_order.py`**

```python
"""Admin thread order (2026-12-02 spec): two customer messages sent in the same second, then the
bot reply, must render as customer 1, customer 2, bot reply."""

from collections.abc import AsyncIterator
from datetime import UTC, datetime

import pytest

from app.admin.router import get_conversation_thread
from app.core.memory import inbound_created_at
from app.deps import Container, get_container, reset_container

PHONE = "+919876500111"


@pytest.fixture
async def c(master_key: str, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Container]:
    monkeypatch.setenv("APP_MASTER_KEY", master_key)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    reset_container()
    yield get_container()
    reset_container()


async def test_thread_lists_both_customer_messages_before_the_bot_reply(c: Container) -> None:
    thread_id = await c.conversations.get_or_create(PHONE)
    received = datetime.now(UTC)
    sent_ts = str(int(received.timestamp()) - 4)
    first = await c.conversations.append_inbound(
        thread_id, "where is my order", inbound_created_at(sent_ts, received)
    )
    second = await c.conversations.append_inbound(
        thread_id, "it is tavas1234", inbound_created_at(sent_ts, received)
    )
    await c.conversations.mark_answered([first, second])
    await c.conversations.append_message(thread_id, "assistant", "Let me check that for you.")

    body = await get_conversation_thread(thread_id)

    entries = body["entries"]
    assert isinstance(entries, list)
    assert [(e["type"], e["text"]) for e in entries] == [
        ("customer_message", "where is my order"),
        ("customer_message", "it is tavas1234"),
        ("ai_reply", "Let me check that for you."),
    ]
```

- [ ] **Step 4: Run the new/updated tests to verify they fail**

Run: `python -m pytest tests/core/test_memory.py tests/core/test_arrival_storage.py tests/admin/test_thread_arrival_order.py -q -p no:warnings`
Expected: FAIL -- `ImportError: cannot import name 'history_for' from 'app.core.memory'` (the admin order test may already pass: it only uses Task 1/2 store behavior; that is fine, it is the regression guard).

- [ ] **Step 5: Rewrite `backend/app/core/memory.py`**

```python
from collections.abc import Sequence
from datetime import UTC, datetime

from app.providers.base import Message
from app.store.base import ConversationStore

DEFAULT_WINDOW = 8


def inbound_created_at(timestamp: str, received_at: datetime) -> datetime:
    """The customer's send time from Meta's unix-seconds ``timestamp``, else ``received_at``.

    Stored as the inbound row's created_at so the admin thread shows customer messages in the
    order they were sent (2026-12-02 spec). A stamp in the future (clock skew) is clamped to
    ``received_at`` so a message can never sort after the bot's reply to it; an unparseable or
    out-of-range stamp falls back to the receipt time.
    """
    try:
        sent = datetime.fromtimestamp(int(timestamp), UTC)
    except (ValueError, OverflowError, OSError):
        return received_at
    return min(sent, received_at)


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


async def load_history(
    store: ConversationStore, wa_id: str, window: int = DEFAULT_WINDOW
) -> tuple[int, list[Message]]:
    """Return (conversation_id, recent turns), creating the conversation on first contact."""
    conversation_id = await open_conversation(store, wa_id)
    return conversation_id, await history_for(store, conversation_id, window)


async def persist_turn(
    store: ConversationStore, conversation_id: int, assistant_reply: str
) -> int:
    """Persist the assistant reply, returning its new id so the caller can attach the WhatsApp
    wamid once the reply is actually sent (delivery tracking). The customer message(s) it answers
    were already stored at arrival (append_inbound); the caller marks them answered."""
    return await store.append_message(conversation_id, "assistant", assistant_reply)
```

- [ ] **Step 6: Edit `backend/app/core/conversation.py`**

6a. Replace the import line:

```python
from app.core.memory import load_history, persist_turn
```

with:

```python
from app.core.memory import history_for, inbound_created_at, open_conversation, persist_turn
```

6b. Replace this block (currently lines 188-198):

```python
    async with timed("load_history"):
        conversation_id, history = await load_history(c.conversations, phone or event.wa_id)
    now = datetime.now(UTC)
    paused_until = await c.conversations.get_paused_until(conversation_id)
    if paused_until is not None and now < paused_until:
        await c.conversations.append_message(conversation_id, "user", event.text)
        logger.info(
            "inbound message stored but not answered: conversation %s is paused until %s",
            conversation_id, paused_until,
        )
        return
```

with:

```python
    async with timed("store_inbound"):
        conversation_id = await open_conversation(c.conversations, phone or event.wa_id)
        now = datetime.now(UTC)
        # Stored the moment it arrives, stamped with the customer's send time (Meta `timestamp`),
        # so the admin thread shows customer messages in the order they were sent -- not at the
        # time the bot's reply is persisted (design spec 2026-12-02).
        inbound_id = await c.conversations.append_inbound(
            conversation_id, event.text, inbound_created_at(event.timestamp, now)
        )
    paused_until = await c.conversations.get_paused_until(conversation_id)
    if paused_until is not None and now < paused_until:
        # Marked answered at once, so it is never answered after the pause ends.
        await c.conversations.mark_answered([inbound_id])
        logger.info(
            "inbound message stored but not answered: conversation %s is paused until %s",
            conversation_id, paused_until,
        )
        return
    async with timed("load_history"):
        history = await history_for(c.conversations, conversation_id, exclude_ids=[inbound_id])
```

6c. Replace:

```python
        async with timed("persist_turn"):
            assistant_message_id = await persist_turn(
                c.conversations, conversation_id, event.text, reply_text
            )
```

with:

```python
        async with timed("persist_turn"):
            assistant_message_id = await persist_turn(c.conversations, conversation_id, reply_text)
            await c.conversations.mark_answered([inbound_id])
```

- [ ] **Step 7: Update the one webhook test whose patch target no longer exists (deliberate)**

In `backend/tests/test_whatsapp_webhook.py::test_post_text_event_send_mode_off_does_not_send`, replace:

```python
    async def fake_load_history(*args, **kwargs):
        called["loaded_history"] = True
        return 1, []
```

with:

```python
    async def fake_open_conversation(*args, **kwargs):
        called["loaded_history"] = True
        return 1
```

and replace:

```python
    monkeypatch.setattr("app.core.conversation.load_history", fake_load_history)
```

with:

```python
    monkeypatch.setattr("app.core.conversation.open_conversation", fake_open_conversation)
```

(The assertion `called["loaded_history"] is False` is unchanged: the off gate must still stop the turn before the conversation is even opened.)

- [ ] **Step 8: Run the tests**

Run: `python -m pytest tests/core/test_memory.py tests/core/test_arrival_storage.py tests/admin/test_thread_arrival_order.py tests/test_whatsapp_webhook.py tests/core/test_typing_indicator_wiring.py tests/core/test_turn_health_events.py -q -p no:warnings`
Expected: PASS.

- [ ] **Step 9: Gates, compliance grep and commit**

Run from `backend/`: `python -m pytest -q -p no:warnings`, `python -m ruff check .`, `python -m mypy app` -- green. Then (must print nothing):

```bash
grep -nE "sk-[A-Za-z0-9]{20,}|AIza[0-9A-Za-z_-]{30,}|shpat_[A-Za-z0-9]{16,}|shpss_[A-Za-z0-9]{16,}|EAA[A-Za-z0-9]{40,}|api[_-]?key\s*=\s*['\"][^'\"]+" backend/app/core/memory.py backend/app/core/conversation.py
```

```bash
git add backend/app/core/memory.py backend/app/core/conversation.py backend/tests/core/test_memory.py backend/tests/core/test_arrival_storage.py backend/tests/admin/test_thread_arrival_order.py backend/tests/test_whatsapp_webhook.py
git commit -m "feat(conversation): store customer messages at arrival with the Meta send time" -m "Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

---

### Task 4: Turn-batching coordinator (`app/core/turn_batching.py`)

**Files:**
- Create: `backend/app/core/turn_batching.py`
- Test: `backend/tests/core/test_turn_batching.py`

**Interfaces:**
- Consumes: `ConversationStore.unanswered_user_messages / claim_turn / release_turn`, `StoredMessage.id` (Tasks 1-2).
- Produces (exact):
  - Constants `DEBOUNCE_SECONDS = 3.0`, `DEBOUNCE_CAP_SECONDS = 8.0`, `MAX_ROUNDS = 3`, `LEASE_SECONDS = 90`, `MAX_BATCH_CHARS = 4000`
  - `@dataclass(frozen=True) class Batch: ids: tuple[int, ...]; text: str`
  - `AnswerBatch = Callable[[Batch], Awaitable[bool]]` (return False = stop leading)
  - `BeforeRound = Callable[[], Awaitable[bool]]` (called before each round's debounce; False = stop)
  - `def new_turn_owner() -> str`
  - `def combine_texts(texts: Sequence[str]) -> str`
  - `async def collect_batch(store: ConversationStore, conversation_id: int, pending: Sequence[StoredMessage]) -> Batch | None`
  - `async def lead_turns(store: ConversationStore, conversation_id: int, answer: AnswerBatch, *, before_round: BeforeRound | None = None) -> int` (returns batches answered; 0 = not the leader / nothing to do)
  - Test seams: module attributes `_sleep: Callable[[float], Awaitable[None]]` and `_clock: Callable[[], float]`, read at call time.

- [ ] **Step 1: Write the failing tests `backend/tests/core/test_turn_batching.py`**

```python
"""Unit tests for the burst-batching coordinator, driven by a fake clock/sleep on the in-memory
store (no real waiting)."""

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta

import pytest

from app.core import turn_batching as tb
from app.core.turn_batching import (
    LEASE_SECONDS,
    MAX_BATCH_CHARS,
    MAX_ROUNDS,
    AnswerBatch,
    Batch,
    collect_batch,
    combine_texts,
    lead_turns,
)
from app.store.memory import InMemoryConversationStore

USER = "+919999999999"
Hook = Callable[[], Awaitable[None]]


class FakeTime:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []
        # One hook per sleep call, consumed in order: simulates messages arriving mid-debounce.
        self.on_sleep: list[Hook] = []

    def clock(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds
        if self.on_sleep:
            await self.on_sleep.pop(0)()


@pytest.fixture
def fake_time(monkeypatch: pytest.MonkeyPatch) -> FakeTime:
    ft = FakeTime()
    monkeypatch.setattr(tb, "_sleep", ft.sleep)
    monkeypatch.setattr(tb, "_clock", ft.clock)
    return ft


@pytest.fixture
async def store() -> InMemoryConversationStore:
    return InMemoryConversationStore()


async def _conv(store: InMemoryConversationStore) -> int:
    return await store.get_or_create(USER)


def _marking_answer(
    store: InMemoryConversationStore,
    answered: list[Batch],
    on_answer: Callable[[int], Awaitable[None]] | None = None,
) -> AnswerBatch:
    async def answer(batch: Batch) -> bool:
        answered.append(batch)
        if on_answer is not None:
            await on_answer(len(answered))
        await store.mark_answered(batch.ids)
        return True

    return answer


async def _lease_is_free(store: InMemoryConversationStore, conv: int) -> bool:
    now = datetime.now(UTC)
    claimed = await store.claim_turn(conv, "probe", now, now + timedelta(seconds=90))
    if claimed:
        await store.release_turn(conv, "probe")
    return claimed


async def test_single_message_waits_one_debounce(
    fake_time: FakeTime, store: InMemoryConversationStore
) -> None:
    conv = await _conv(store)
    mid = await store.append_inbound(conv, "hi", None)
    batch = await collect_batch(store, conv, await store.unanswered_user_messages(conv))
    assert fake_time.sleeps == [3.0]
    assert batch == Batch(ids=(mid,), text="hi")


async def test_debounce_restarts_on_new_messages_and_is_capped_at_eight_seconds(
    fake_time: FakeTime, store: InMemoryConversationStore
) -> None:
    conv = await _conv(store)
    first = await store.append_inbound(conv, "one", None)
    texts = iter(["two", "three", "four"])

    async def arrive() -> None:
        await store.append_inbound(conv, next(texts), None)

    fake_time.on_sleep = [arrive, arrive, arrive]
    batch = await collect_batch(store, conv, await store.unanswered_user_messages(conv))
    assert fake_time.sleeps == [3.0, 3.0, 2.0]
    assert batch is not None
    assert batch.text == "one\ntwo\nthree\nfour"
    assert batch.ids[0] == first and len(batch.ids) == 4


async def test_collect_batch_is_none_when_everything_was_answered_meanwhile(
    fake_time: FakeTime, store: InMemoryConversationStore
) -> None:
    conv = await _conv(store)
    mid = await store.append_inbound(conv, "hi", None)

    async def answered_elsewhere() -> None:
        await store.mark_answered([mid])

    fake_time.on_sleep = [answered_elsewhere]
    assert await collect_batch(store, conv, await store.unanswered_user_messages(conv)) is None


def test_combine_texts_joins_in_order_and_truncates() -> None:
    assert combine_texts(["a", "b"]) == "a\nb"
    combined = combine_texts(["x" * 3000, "y" * 3000])
    assert len(combined) == MAX_BATCH_CHARS
    assert combined.startswith("x" * 3000 + "\n")


async def test_non_leader_returns_without_answering(
    fake_time: FakeTime, store: InMemoryConversationStore
) -> None:
    conv = await _conv(store)
    now = datetime.now(UTC)
    assert await store.claim_turn(conv, "other-leader", now, now + timedelta(seconds=90))
    await store.append_inbound(conv, "hi", None)
    answered: list[Batch] = []
    assert await lead_turns(store, conv, _marking_answer(store, answered)) == 0
    assert answered == []
    assert [m.content for m in await store.unanswered_user_messages(conv)] == ["hi"]


async def test_leader_answers_a_burst_once_and_releases_the_lease(
    fake_time: FakeTime, store: InMemoryConversationStore
) -> None:
    conv = await _conv(store)
    await store.append_inbound(conv, "a", None)
    await store.append_inbound(conv, "b", None)
    answered: list[Batch] = []
    assert await lead_turns(store, conv, _marking_answer(store, answered)) == 1
    assert [b.text for b in answered] == ["a\nb"]
    assert await store.unanswered_user_messages(conv) == []
    assert await _lease_is_free(store, conv)


async def test_lease_is_taken_for_lease_seconds(
    fake_time: FakeTime, store: InMemoryConversationStore
) -> None:
    conv = await _conv(store)
    await store.append_inbound(conv, "hi", None)
    leases: list[timedelta] = []
    real_claim = store.claim_turn

    async def spy_claim(cid: int, owner: str, now: datetime, lease_until: datetime) -> bool:
        leases.append(lease_until - now)
        return await real_claim(cid, owner, now, lease_until)

    store.claim_turn = spy_claim  # type: ignore[method-assign]
    await lead_turns(store, conv, _marking_answer(store, []))
    assert leases == [timedelta(seconds=LEASE_SECONDS)]


async def test_message_arriving_mid_answer_gets_a_follow_up_round(
    fake_time: FakeTime, store: InMemoryConversationStore
) -> None:
    conv = await _conv(store)
    await store.append_inbound(conv, "first", None)

    async def arrive_during_first(n: int) -> None:
        if n == 1:
            await store.append_inbound(conv, "second", None)

    answered: list[Batch] = []
    rounds = await lead_turns(store, conv, _marking_answer(store, answered, arrive_during_first))
    assert rounds == 2
    assert [b.text for b in answered] == ["first", "second"]


async def test_rounds_are_capped_and_leftovers_wait_for_the_next_message(
    fake_time: FakeTime, store: InMemoryConversationStore
) -> None:
    conv = await _conv(store)
    await store.append_inbound(conv, "m0", None)

    async def always_another(n: int) -> None:
        await store.append_inbound(conv, f"m{n}", None)

    answered: list[Batch] = []
    rounds = await lead_turns(store, conv, _marking_answer(store, answered, always_another))
    assert rounds == MAX_ROUNDS
    assert [b.text for b in answered] == ["m0", "m1", "m2"]
    assert [m.content for m in await store.unanswered_user_messages(conv)] == ["m3"]
    assert await _lease_is_free(store, conv)


async def test_exception_releases_the_lease_and_leaves_messages_unanswered(
    fake_time: FakeTime, store: InMemoryConversationStore
) -> None:
    conv = await _conv(store)
    await store.append_inbound(conv, "hi", None)

    async def boom(batch: Batch) -> bool:
        raise RuntimeError("llm down")

    with pytest.raises(RuntimeError):
        await lead_turns(store, conv, boom)
    assert [m.content for m in await store.unanswered_user_messages(conv)] == ["hi"]
    assert await _lease_is_free(store, conv)


async def test_answer_returning_false_stops_further_rounds(
    fake_time: FakeTime, store: InMemoryConversationStore
) -> None:
    conv = await _conv(store)
    await store.append_inbound(conv, "first", None)

    async def stop(batch: Batch) -> bool:
        await store.mark_answered(batch.ids)
        await store.append_inbound(conv, "later", None)
        return False

    assert await lead_turns(store, conv, stop) == 1
    assert [m.content for m in await store.unanswered_user_messages(conv)] == ["later"]
    assert await _lease_is_free(store, conv)


async def test_before_round_false_stops_without_answering(
    fake_time: FakeTime, store: InMemoryConversationStore
) -> None:
    conv = await _conv(store)
    await store.append_inbound(conv, "hi", None)
    answered: list[Batch] = []

    async def refuse() -> bool:
        return False

    assert await lead_turns(store, conv, _marking_answer(store, answered), before_round=refuse) == 0
    assert answered == []
    assert fake_time.sleeps == []
    assert await _lease_is_free(store, conv)


async def test_before_round_runs_once_per_round_before_the_debounce(
    fake_time: FakeTime, store: InMemoryConversationStore
) -> None:
    conv = await _conv(store)
    await store.append_inbound(conv, "first", None)
    events: list[str] = []

    async def before() -> bool:
        events.append(f"before@{len(fake_time.sleeps)}")
        return True

    async def arrive_during_first(n: int) -> None:
        if n == 1:
            await store.append_inbound(conv, "second", None)

    await lead_turns(
        store, conv, _marking_answer(store, [], arrive_during_first), before_round=before
    )
    assert events == ["before@0", "before@1"]


class _LateArrivalStore(InMemoryConversationStore):
    """A message lands while the lease is still held, right before the leader releases it, so its
    own invocation's claim fails. The leader must still answer it."""

    def __init__(self) -> None:
        super().__init__()
        self.late_sent = False

    async def release_turn(self, conversation_id: int, owner: str) -> None:
        if not self.late_sent:
            self.late_sent = True
            await self.append_inbound(conversation_id, "late", None)
            now = datetime.now(UTC)
            assert not await self.claim_turn(
                conversation_id, "late-invocation", now, now + timedelta(seconds=90)
            )
        await super().release_turn(conversation_id, owner)


async def test_arrival_racing_the_release_is_still_answered(fake_time: FakeTime) -> None:
    store = _LateArrivalStore()
    conv = await store.get_or_create(USER)
    await store.append_inbound(conv, "first", None)
    answered: list[Batch] = []
    assert await lead_turns(store, conv, _marking_answer(store, answered)) == 2
    assert [b.text for b in answered] == ["first", "late"]
    assert await store.unanswered_user_messages(conv) == []
```

- [ ] **Step 2: Run it to verify it fails**

Run: `python -m pytest tests/core/test_turn_batching.py -q -p no:warnings`
Expected: FAIL -- `ModuleNotFoundError: No module named 'app.core.turn_batching'`.

- [ ] **Step 3: Create `backend/app/core/turn_batching.py`**

```python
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
# Comfortably above the 55 s turn timeout, so a live leader's lease never expires under it; a
# leader that died is replaced by the next inbound message once this passes.
LEASE_SECONDS = 90
MAX_BATCH_CHARS = 4000

Sleep = Callable[[float], Awaitable[None]]
Clock = Callable[[], float]


async def _real_sleep(seconds: float) -> None:
    await asyncio.sleep(seconds)


# Test seams: read at call time (never bound as default arguments), so tests can drive the
# debounce with a fake clock/sleep and the suite-wide conftest fixture can make it instant.
_sleep: Sleep = _real_sleep
_clock: Clock = time.monotonic


@dataclass(frozen=True)
class Batch:
    """The unanswered customer messages one reply will answer, in arrival order."""

    ids: tuple[int, ...]
    text: str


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
    if not current:
        return None
    return Batch(ids=_ids(current), text=combine_texts([m.content for m in current]))


async def _release(store: ConversationStore, conversation_id: int, owner: str) -> None:
    try:
        await store.release_turn(conversation_id, owner)
    except Exception as exc:
        # A failed release must not mask the turn's own outcome; the lease expires on its own
        # after LEASE_SECONDS and the next inbound message takes over.
        logger.warning(
            "turn lease release failed: conversation=%s type=%s",
            conversation_id, type(exc).__name__,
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
    """
    rounds = 0
    for _attempt in range(MAX_ROUNDS):
        owner = new_turn_owner()
        now = datetime.now(UTC)
        if not await store.claim_turn(
            conversation_id, owner, now, now + timedelta(seconds=LEASE_SECONDS)
        ):
            return rounds
        try:
            while rounds < MAX_ROUNDS:
                pending = await store.unanswered_user_messages(conversation_id)
                if not pending:
                    break
                if before_round is not None and not await before_round():
                    return rounds
                batch = await collect_batch(store, conversation_id, pending)
                if batch is None:
                    break
                rounds += 1
                logger.info(
                    "turn batch: conversation=%s round=%d messages=%d",
                    conversation_id, rounds, len(batch.ids),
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
```

- [ ] **Step 4: Run the tests**

Run: `python -m pytest tests/core/test_turn_batching.py -q -p no:warnings`
Expected: PASS (14 tests).

- [ ] **Step 5: Gates and commit**

Run from `backend/`: `python -m pytest -q -p no:warnings`, `python -m ruff check .`, `python -m mypy app` -- green.

```bash
git add backend/app/core/turn_batching.py backend/tests/core/test_turn_batching.py
git commit -m "feat(core): turn-batching coordinator with debounce, lease and bounded rounds" -m "Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

---

### Task 5: Wire the coordinator into the conversation turn

**Files:**
- Modify: `backend/app/core/conversation.py` (imports; replace the whole `_run_turn` function -- from `async def _run_turn(c: Container, event: InboundText) -> None:` down to, not including, `async def _alert_owner(`)
- Modify: `backend/tests/conftest.py` (append an autouse fixture -- deliberate, keeps the suite fast)
- Test: `backend/tests/core/test_turn_batching_wiring.py`

**Interfaces:**
- Consumes: `lead_turns`, `Batch` (Task 4); `open_conversation`, `history_for`, `inbound_created_at`, `persist_turn` (Task 3); `append_inbound`, `mark_answered`, `get_paused_until` (Task 2).
- Produces: `run_turn(c, event, budget_seconds=None)` -- signature and outer wrapper UNCHANGED; `_run_turn(c, event)` signature UNCHANGED (tests monkeypatch it); new private `_will_send(controls: AdminControls, phone: str | None) -> bool` and `_answer_batch(c: Container, event: InboundText, controls: AdminControls, wa_cfg: WhatsAppConfig, phone: str | None, conversation_id: int, batch: Batch) -> bool`. `_agent_reply`, `_run_agent`, `_recover_order_by_name`, `_alert_owner` are untouched.

- [ ] **Step 1: Add the suite-wide instant debounce to `backend/tests/conftest.py`**

Append:

```python
@pytest.fixture(autouse=True)
def _instant_debounce(monkeypatch: pytest.MonkeyPatch) -> None:
    """Burst batching debounces 3 s per turn (app/core/turn_batching.py); every run_turn test
    in the suite would otherwise really wait. Tests that exercise the debounce patch
    turn_batching._sleep / _clock again themselves."""
    from app.core import turn_batching

    async def _no_sleep(seconds: float) -> None:
        return None

    monkeypatch.setattr(turn_batching, "_sleep", _no_sleep)
```

- [ ] **Step 2: Write the failing wiring tests `backend/tests/core/test_turn_batching_wiring.py`**

```python
"""run_turn-level burst batching: concurrent invocations, follow-up rounds, lease release on
failure/timeout, and the unchanged gates (off / paused / handoff / kill switch)."""

import asyncio
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import pytest

from app.admin.controls import AdminControls, save_controls
from app.agents.base import AgentContext, AgentReply
from app.channels.whatsapp_inbound import InboundText
from app.channels.whatsapp_sender import SendResult
from app.core import conversation as conv
from app.core import turn_batching as tb
from app.deps import Container, get_container, reset_container

PHONE = "+919999999999"
SENT_TS = str(int(time.time()) - 60)


def _event(text: str, message_id: str) -> InboundText:
    return InboundText(
        message_id=message_id, wa_id="919999999999", text=text, timestamp=SENT_TS
    )


class _YieldingTime:
    """Fake debounce clock: advances instantly but yields, so concurrent turns interleave."""

    def __init__(self) -> None:
        self.now = 0.0

    def clock(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now += seconds
        await asyncio.sleep(0)


@dataclass
class _Harness:
    c: Container
    sent: list[str] = field(default_factory=list)
    typing: list[str] = field(default_factory=list)
    contexts: list[AgentContext] = field(default_factory=list)
    replies: list[AgentReply] = field(default_factory=list)
    on_agent: Callable[[int], Awaitable[None]] | None = None
    late: list[asyncio.Task[None]] = field(default_factory=list)

    async def conversation_id(self) -> int:
        return await self.c.conversations.get_or_create(PHONE)

    async def unanswered(self) -> list[str]:
        cid = await self.conversation_id()
        return [m.content for m in await self.c.conversations.unanswered_user_messages(cid)]

    def arrive_later(self, text: str, message_id: str) -> None:
        self.late.append(asyncio.create_task(conv.run_turn(self.c, _event(text, message_id))))


@pytest.fixture
async def h(master_key: str, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_Harness]:
    monkeypatch.setenv("APP_MASTER_KEY", master_key)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    reset_container()
    c = get_container()
    await c.config.set_secret("whatsapp:access_token", "tok")
    await c.config.set_secret("whatsapp:app_secret", "sec")
    await c.config.set_secret("whatsapp:verify_token", "vtok")
    await c.config.set_plain("whatsapp:phone_number_id", "123")
    await c.config.set_plain("whatsapp:waba_id", "456")
    await c.config.set_plain("whatsapp:api_version", "v23.0")
    await save_controls(c.config, AdminControls(send_mode="live"))
    await c.config.set_plain("llm:active_provider", "vertex")
    harness = _Harness(c=c)
    fake_time = _YieldingTime()
    monkeypatch.setattr(tb, "_sleep", fake_time.sleep)
    monkeypatch.setattr(tb, "_clock", fake_time.clock)

    async def fake_classify(*a: object, **k: object) -> str:
        return "customer_support"

    async def fake_assemble(self: object) -> dict[str, str]:
        return {}

    async def fake_run_agent(context: AgentContext, intent: str, container: object) -> AgentReply:
        harness.contexts.append(context)
        if harness.on_agent is not None:
            await harness.on_agent(len(harness.contexts))
        if harness.replies:
            return harness.replies.pop(0)
        return AgentReply(text=f"reply{len(harness.contexts)}", handoff=False)

    async def fake_send_text(
        http: object, cfg: object, to: str, body: str, timeout: float = 20.0
    ) -> SendResult:
        harness.sent.append(body)
        return SendResult(ok=True, status_code=200, wamid=f"wamid.out.{len(harness.sent)}",
                          error=None)

    async def fake_typing(http: object, cfg: object, message_id: str, timeout: float = 3.0) -> None:
        harness.typing.append(message_id)

    monkeypatch.setattr(conv, "classify_intent", fake_classify)
    monkeypatch.setattr(conv.KnowledgeLoader, "assemble_all", fake_assemble)
    monkeypatch.setattr(conv, "_run_agent", fake_run_agent)
    monkeypatch.setattr(conv, "send_text", fake_send_text)
    monkeypatch.setattr(conv, "send_typing_indicator", fake_typing)
    yield harness
    reset_container()


async def _count(c: Container, kind: str) -> int:
    return await c.health.count_events([kind], datetime.now(UTC) - timedelta(minutes=1))


async def test_concurrent_burst_gets_one_reply_with_every_text(h: _Harness) -> None:
    await asyncio.gather(
        conv.run_turn(h.c, _event("where is my order", "wamid.a")),
        conv.run_turn(h.c, _event("tavas1234", "wamid.b")),
        conv.run_turn(h.c, _event("please hurry", "wamid.c")),
    )
    assert h.sent == ["reply1"]
    assert [ctx.user_text for ctx in h.contexts] == ["where is my order\ntavas1234\nplease hurry"]
    assert h.contexts[0].history == []
    assert len(h.typing) == 1
    assert await h.unanswered() == []
    thread = await h.c.conversations.find_messages_by_user_id(PHONE, limit=10)
    assert [(m.role, m.content) for m in thread] == [
        ("user", "where is my order"),
        ("user", "tavas1234"),
        ("user", "please hurry"),
        ("assistant", "reply1"),
    ]


async def test_message_arriving_during_the_llm_call_is_answered_in_a_follow_up_round(
    h: _Harness,
) -> None:
    async def arrive(n: int) -> None:
        if n == 1:
            h.arrive_later("one more thing", "wamid.b")
            await asyncio.sleep(0)

    h.on_agent = arrive
    await conv.run_turn(h.c, _event("first question", "wamid.a"))
    await asyncio.gather(*h.late)
    assert h.sent == ["reply1", "reply2"]
    assert [ctx.user_text for ctx in h.contexts] == ["first question", "one more thing"]
    assert [m.content for m in h.contexts[1].history] == ["first question", "reply1"]
    assert await h.unanswered() == []


async def test_non_leader_stores_its_message_and_returns_without_replying(h: _Harness) -> None:
    cid = await h.conversation_id()
    now = datetime.now(UTC)
    assert await h.c.conversations.claim_turn(cid, "busy", now, now + timedelta(seconds=90))
    await conv.run_turn(h.c, _event("hello?", "wamid.a"))
    assert h.sent == [] and h.contexts == [] and h.typing == []
    assert await h.unanswered() == ["hello?"]


async def test_leader_failure_releases_the_lease_and_a_later_message_answers_leftovers(
    h: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_persist = conv.persist_turn
    calls = {"n": 0}

    async def flaky_persist(store: object, conversation_id: int, assistant_reply: str) -> int:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("db blip")
        return await real_persist(store, conversation_id, assistant_reply)

    monkeypatch.setattr(conv, "persist_turn", flaky_persist)
    await conv.run_turn(h.c, _event("first", "wamid.a"))
    assert h.sent == []
    assert await _count(h.c, "turn_fallback") == 1
    assert await h.unanswered() == ["first"]

    await conv.run_turn(h.c, _event("second", "wamid.b"))
    assert h.sent == ["reply2"]
    assert h.contexts[-1].user_text == "first\nsecond"
    assert await h.unanswered() == []


async def test_leader_timeout_releases_the_lease_and_leaves_messages_for_the_next_turn(
    h: _Harness,
) -> None:
    async def hang_first(n: int) -> None:
        if n == 1:
            await asyncio.sleep(5)

    h.on_agent = hang_first
    await conv.run_turn(h.c, _event("first", "wamid.a"), budget_seconds=0.05)
    assert await _count(h.c, "turn_timeout") == 1
    assert h.sent == []
    assert await h.unanswered() == ["first"]

    await conv.run_turn(h.c, _event("second", "wamid.b"))
    assert h.sent == ["reply2"]
    assert h.contexts[-1].user_text == "first\nsecond"


async def test_handoff_pauses_and_a_message_that_arrived_meanwhile_gets_no_ai_reply(
    h: _Harness,
) -> None:
    h.replies = [AgentReply(text="Connecting you to our team.", handoff=True)]

    async def arrive(n: int) -> None:
        if n == 1:
            h.arrive_later("hello??", "wamid.b")
            await asyncio.sleep(0)

    h.on_agent = arrive
    await conv.run_turn(h.c, _event("I want a person", "wamid.a"))
    await asyncio.gather(*h.late)
    assert h.sent == ["Connecting you to our team."]
    assert len(h.contexts) == 1
    assert await h.unanswered() == []
    assert await h.c.conversations.get_paused_until(await h.conversation_id()) is not None


async def test_kill_switch_flipped_during_a_turn_stops_the_follow_up_round(h: _Harness) -> None:
    async def arrive_then_switch_off(n: int) -> None:
        if n == 1:
            h.arrive_later("one more thing", "wamid.b")
            await asyncio.sleep(0)
            await save_controls(h.c.config, AdminControls(send_mode="off"))

    h.on_agent = arrive_then_switch_off
    await conv.run_turn(h.c, _event("first question", "wamid.a"))
    await asyncio.gather(*h.late)
    assert h.sent == ["reply1"]
    assert await h.unanswered() == ["one more thing"]


async def test_send_mode_off_stores_nothing(h: _Harness) -> None:
    await save_controls(h.c.config, AdminControls(send_mode="off"))
    await conv.run_turn(h.c, _event("hello", "wamid.a"))
    assert await h.c.conversations.find_messages_by_user_id(PHONE, limit=10) == []
    assert h.sent == [] and h.typing == []


async def test_paused_message_is_stored_answered_and_no_lease_is_taken(h: _Harness) -> None:
    cid = await h.conversation_id()
    await h.c.conversations.pause_until(cid, datetime.now(UTC) + timedelta(hours=1))
    await conv.run_turn(h.c, _event("still there?", "wamid.a"))
    assert h.sent == [] and h.typing == [] and h.contexts == []
    assert await h.unanswered() == []
    now = datetime.now(UTC)
    assert await h.c.conversations.claim_turn(cid, "probe", now, now + timedelta(seconds=90))
```

- [ ] **Step 3: Run it to verify it fails**

Run: `python -m pytest tests/core/test_turn_batching_wiring.py -q -p no:warnings`
Expected: FAIL -- e.g. `test_concurrent_burst_gets_one_reply_with_every_text` sends three replies (`['reply1', 'reply2', 'reply3']`) because each turn still answers only its own message.

- [ ] **Step 4: Update the imports in `backend/app/core/conversation.py`**

Replace:

```python
from datetime import UTC, datetime, timedelta
```

with:

```python
from dataclasses import replace
from datetime import UTC, datetime, timedelta
```

and after the line `from app.core.timing import timed` add:

```python
from app.core.turn_batching import Batch, lead_turns
```

- [ ] **Step 5: Replace `_run_turn` in `backend/app/core/conversation.py`**

Delete the whole current `_run_turn` (from `async def _run_turn(c: Container, event: InboundText) -> None:` through its final `finally:` block ending `                await typing_task`) and put this in its place (directly above `async def _alert_owner(`):

```python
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


async def _run_turn(c: Container, event: InboundText) -> None:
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
    paused_until = await c.conversations.get_paused_until(conversation_id)
    if paused_until is not None and now < paused_until:
        # Marked answered at once, so it is never answered after the pause ends.
        await c.conversations.mark_answered([inbound_id])
        logger.info(
            "inbound message stored but not answered: conversation %s is paused until %s",
            conversation_id, paused_until,
        )
        return

    # Burst batching (spec 2026-12-02): this invocation answers only if it wins the
    # conversation's turn lease. Otherwise its message is already stored unanswered and the
    # current leader picks it up, so this webhook simply acks. The leader re-reads the kill
    # switch before every follow-up round, so "off" still stops replies mid-burst.
    round_controls = controls
    rounds_started = 0
    typing_tasks: list[asyncio.Task[None]] = []

    async def before_round() -> bool:
        nonlocal round_controls, rounds_started
        if rounds_started > 0:
            round_controls = await load_controls(c.config)
            if round_controls.send_mode == "off":
                return False
        rounds_started += 1
        if _will_send(round_controls, phone):
            # Mark read + show 'typing...' while the debounce and the LLM run. It fires ONLY for
            # conversations that will get a reply. send_typing_indicator swallows its own errors;
            # the finally below cancels/awaits every task so none can leak or break the turn.
            typing_tasks.append(
                asyncio.create_task(send_typing_indicator(c.http, wa_cfg, event.message_id))
            )
        return True

    async def answer(batch: Batch) -> bool:
        return await _answer_batch(
            c, event, round_controls, wa_cfg, phone, conversation_id, batch
        )

    try:
        answered_rounds = await lead_turns(
            c.conversations, conversation_id, answer, before_round=before_round
        )
    finally:
        for task in typing_tasks:
            # Cancel + await so a task never leaks if the turn returns early, raises, or is
            # cancelled by the timeout. Suppress CancelledError (awaiting a cancelled task) and
            # any stray error (send_typing_indicator already swallows its own).
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
    if answered_rounds == 0:
        logger.info(
            "inbound message %s left to the active turn of conversation %s",
            inbound_id, conversation_id,
        )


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
    message used to be answered (classify, resolve, agent, persist, send, handoff alert).

    Returns False -- stop leading -- when the conversation was paused meanwhile (a handoff in an
    earlier round, or an admin manual reply during the debounce), after marking the batch
    answered exactly like a message that arrives during a pause.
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

    will_send = _will_send(controls, phone)
    # The combined text feeds the SAME classifier and agents a single message did. Ownership is
    # still enforced downstream (resolve_by_phone / resolve_by_order_name re-fetch and check the
    # sender), never by anything the text claims; the LLM still triggers no mutation.
    batch_event = replace(event, text=batch.text)
    async with timed("load_history"):
        history = await history_for(c.conversations, conversation_id, exclude_ids=batch.ids)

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
            reply_text, handoff = await _agent_reply(
                c, batch_event, history, phone, is_vip, llm, controls
            )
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

    if handoff:
        # All five specialists ask the model for the same {"reply", "handoff"} contract and parse
        # the flag, so a model-judged "I can't resolve this" escalates from whichever one
        # answered. The reply itself is still sent below; the pause also stops any follow-up
        # round of this burst (checked at the top of the next _answer_batch).
        await c.conversations.pause_until(conversation_id, now + HANDOFF_PAUSE_WINDOW)
        await c.conversations.mark_handoff_attempted(conversation_id, now)

    async with timed("persist_turn"):
        assistant_message_id = await persist_turn(c.conversations, conversation_id, reply_text)
        await c.conversations.mark_answered(batch.ids)

    # Same decision as `will_send` above (shadow / not-allowlisted never send). persist +
    # handoff-pause above still run for a shadow turn.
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

    if handoff:
        # Deliberately after the customer's reply and inside the same send gating above:
        # off/shadow suppress all outbound traffic, and in allowlist mode a conversation that was
        # never answered must not page the owner either.
        await _alert_owner(c, wa_cfg, controls.owner_alert_number, phone or event.wa_id)
    return True
```

- [ ] **Step 6: Run the wiring tests plus every guard of the old behavior**

Run: `python -m pytest tests/core/test_turn_batching_wiring.py tests/core/test_typing_indicator_wiring.py tests/core/test_turn_health_events.py tests/core/test_arrival_storage.py tests/core/test_conversation.py tests/test_whatsapp_webhook.py tests/admin/test_erasure.py -q -p no:warnings`
Expected: PASS, with NO edits to `test_typing_indicator_wiring.py`, `test_turn_health_events.py`, `test_conversation.py`, `test_erasure.py`, or (beyond Task 3's one patch-target edit) `test_whatsapp_webhook.py`. If any of these fails, stop and report -- do not adjust its assertions.

- [ ] **Step 7: Gates, compliance grep and commit**

Run from `backend/`: `python -m pytest -q -p no:warnings`, `python -m ruff check .`, `python -m mypy app` -- green. Then (must print nothing):

```bash
grep -nE "sk-[A-Za-z0-9]{20,}|AIza[0-9A-Za-z_-]{30,}|shpat_[A-Za-z0-9]{16,}|shpss_[A-Za-z0-9]{16,}|EAA[A-Za-z0-9]{40,}|api[_-]?key\s*=\s*['\"][^'\"]+" backend/app/core/conversation.py backend/app/core/turn_batching.py
```

```bash
git add backend/app/core/conversation.py backend/tests/conftest.py backend/tests/core/test_turn_batching_wiring.py
git commit -m "feat(conversation): answer bursts of customer messages with one batched reply" -m "Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

---

### Task 6: Rollout (controller + owner; NOT delegated to the developer agent)

These steps change the production database and deployment. The controller performs them only after Tasks 1-5 are reviewed and committed, and each step needs the owner's explicit go-ahead at that moment. Never `git push` without that approval.

- [ ] **Step 1: Pre-merge SQL proof.** Run Task 2 Step 9 (PREPARE block) through the Supabase MCP `execute_sql`. If a scratch database is available, also run `python -m pytest tests/store/test_turn_batching_store_pg.py tests/store/test_chat_reads_pg.py tests/store/test_conversation_store.py -q -p no:warnings` with `TEST_DATABASE_URL` set to it. Any failure blocks the rollout.

- [ ] **Step 2: Show the owner the exact migration SQL** (copy verbatim) and get approval:

```sql
ALTER TABLE messages ADD COLUMN IF NOT EXISTS answered boolean NOT NULL DEFAULT true;
CREATE INDEX IF NOT EXISTS idx_messages_unanswered ON messages (conversation_id)
    WHERE role = 'user' AND NOT answered;
ALTER TABLE conversations ADD COLUMN IF NOT EXISTS turn_owner text;
ALTER TABLE conversations ADD COLUMN IF NOT EXISTS turn_lease_until timestamptz;
```

Plain-language note for the owner: adding the column is instant; because its default is "already answered", every existing message (and anything the old code writes before the deploy or after a rollback) counts as handled, so nothing old is ever answered again. Only messages the new code stores on arrival start as "waiting for a reply". Both tables already have RLS enabled; no policy change.

- [ ] **Step 3: Apply it** via Supabase `apply_migration` named `message_batching` with exactly that SQL, immediately before Step 5 (keep the gap short -- see Step 6). Verify:

```sql
SELECT column_name, data_type, is_nullable, column_default FROM information_schema.columns
WHERE table_name IN ('messages', 'conversations')
  AND column_name IN ('answered', 'turn_owner', 'turn_lease_until');
SELECT indexname, indexdef FROM pg_indexes WHERE indexname = 'idx_messages_unanswered';
SELECT count(*) AS unanswered_after_backfill FROM messages WHERE NOT answered;
SELECT relname, relrowsecurity FROM pg_class WHERE relname IN ('messages', 'conversations');
```

Expected: 3 columns, the index, `unanswered_after_backfill = 0`, `relrowsecurity = true` for both.

- [ ] **Step 4: Owner approves the push.** Ask explicitly; only then `git push` (Vercel auto-deploys `main`). Order matters: the new code writes `messages.answered`, so it must never run before Step 3.

- [ ] **Step 5: (resolved, no action).** The controller chose `DEFAULT true` (self-review ambiguity 1), so rows written by the old code between Step 3 and the deploy are already marked answered. No cut-over cleanup is needed. Steps 5-6 of the original draft are intentionally empty; continue with Step 7.

- [ ] **Step 7: Live burst test** from an allowlisted test number (do not change `send_mode`): send three messages within about two seconds. Confirm exactly ONE reply that addresses all three; the admin panel shows the three customer messages, then the reply; then:

```sql
SELECT m.id, m.role, m.answered, m.created_at FROM messages m
JOIN conversations c ON c.id = m.conversation_id
WHERE c.user_id = '<test number E.164>' ORDER BY m.id DESC LIMIT 6;
SELECT turn_owner, turn_lease_until FROM conversations WHERE user_id = '<test number E.164>';
```

Expected: the three user rows `answered = true`, one assistant row after them, `turn_owner` NULL. Also send one single message and confirm a reply arrives after roughly 3 s. In the Vercel logs look for `turn batch: conversation=... round=1 messages=3`.

- [ ] **Step 8: Rollback plan (if needed).** Redeploy the previous commit; the old code ignores the new columns. Before rolling FORWARD again, repeat Steps 5-6 (rows the old code stored meanwhile are `answered = false`).

- [ ] **Step 9: Docs** (route to `doc-updater`): `docs/memory/component_registry.md` -- `ConversationStore` (`append_inbound`, `unanswered_user_messages`, `mark_answered`, `claim_turn`, `release_turn`, `recent_messages(..., exclude_ids)`, `StoredMessage.id`, `append_message` writes `answered = true`), `core.memory` (`inbound_created_at`, `open_conversation`, `history_for`, assistant-only `persist_turn`), new `core.turn_batching`; timing labels now include `store_inbound`; `docs/FR/_pipeline_status.md` -- message batching DONE; `docs/memory/error_learnings.md` -- add an entry only if the rollout surfaced something non-obvious.

---

## Self-Review

### 1. Spec coverage

| Spec requirement | Task |
|---|---|
| `messages.answered boolean NOT NULL DEFAULT false` + backfill to true | 1 (schema.sql DDL), 6 Step 2-3 (migration incl. backfill) |
| Partial index `idx_messages_unanswered` | 1, 6 |
| `conversations.turn_owner`, `turn_lease_until` | 1, 6 |
| Per-row flag (not an id cursor) | 1-2 (`answered` column, `mark_answered` by ids) |
| `append_inbound(conversation_id, content, created_at)` defaulting to now | 1 (memory), 2 (Postgres `COALESCE($3::timestamptz, now())`) |
| `unanswered_user_messages` ordered by id | 1, 2 |
| `mark_answered(ids)` via `= ANY($1)` | 1, 2 (`$1::bigint[]`) |
| `claim_turn` single atomic UPDATE with Python timestamps | 2 (shape test pins SQL, no `::interval`) |
| `release_turn` only by owner | 1, 2 |
| `recent_messages(..., exclude_ids)` | 1, 2, 3 (`history_for`), 5 (batch ids) |
| Constants 3.0 / 8.0 / 3 / 90 / 4000 | 4 |
| Gates unchanged: off returns without storing; no WhatsApp config returns | 5 (`_run_turn` top), test `test_send_mode_off_stores_nothing` + existing webhook off test |
| Store at arrival with Meta timestamp, else receipt time | 3 (`inbound_created_at`, `append_inbound`) |
| Paused: stored + immediately marked answered, no reply | 3, 5 (`test_paused_message_is_stored_answered_and_no_lease_is_taken`) |
| Not claimed -> return 200 at once | 4 (`lead_turns` returns 0), 5 (`test_non_leader_...`) |
| Leader: typing indicator (will_send gating), then debounce 3 s restart, cap 8 s | 4 (`collect_batch`, `before_round` before debounce), 5 (`before_round` fires typing) |
| One pipeline run, texts joined by newlines, truncated to 4000, history excludes batch | 4 (`combine_texts`), 5 (`_answer_batch`, `batch_event`, `history_for(exclude_ids)`) |
| Persist only assistant; mark_answered; send; handoff/ownership/kill switch/wamid/owner alert unchanged | 3, 5 |
| Re-read after send; repeat while rounds < MAX_ROUNDS; release in finally | 4 |
| Dead/timed-out leader: messages stay unanswered; lease expiry; next message answers leftovers | 4 (exception test), 5 (failure + timeout tests) |
| `persist_turn` assistant-only; every other `role='user'` write fixed | 3 (`conversation.py` paused path -> `append_inbound` + `mark_answered`; `persist_turn`); `append_message` now writes `answered = true` so the only other user-row writers (tests seeding history) never look unanswered. Grep result: no other app call site writes `role='user'` (`admin/router.py:1242` writes `assistant`; image intake goes through `run_turn`). |
| Admin panel needs no change; order customer 1, customer 2, reply | 1-2 (`(created_at, id)` ordering), 3 (`test_thread_arrival_order.py`), 5 (burst test thread order) |
| Error handling: exceptions log type only, health events, release in finally | 4 (`_release`), existing `run_turn` wrapper unchanged (`turn_timeout` / `turn_fallback` / `slow_turn`) |
| `claim_turn`/`append_inbound` DB failure -> swallow, ack 200, `turn_fallback` | unchanged `run_turn` `except Exception` -> `record_event(KIND_TURN_FALLBACK, "turn_exception")` |
| Webhook ack within the per-delivery budget | `run_turn` budget/timeout wrapper unchanged; debounce max 8 s inside it |
| Security: random uuid4 owner, parameterized SQL, RLS, no text in logs | 2, 4, Global Constraints, 6 Step 3 (RLS check) |
| Testing list: parity (memory + gated PG), concurrency, coordinator, admin order, PREPARE check | 1, 2, 3, 4, 5, 6 Step 1 |
| Rollout: show SQL, apply, verify, deploy, test burst, rollback | 6 |

### 2. Placeholder scan

No "TBD"/"TODO"/"similar to Task N". The only angle-bracket values are owner-supplied runtime facts in Task 6 (`<cutover_id from Step 5>`, `<test number E.164>`), which cannot be known in advance.

### 3. Type consistency

`append_inbound(conversation_id: int, content: str, created_at: datetime | None = None) -> int`, `unanswered_user_messages(conversation_id: int) -> list[StoredMessage]`, `mark_answered(message_ids: Sequence[int]) -> None`, `claim_turn(conversation_id: int, owner: str, now: datetime, lease_until: datetime) -> bool`, `release_turn(conversation_id: int, owner: str) -> None`, `recent_messages(conversation_id: int, limit: int, exclude_ids: Sequence[int] = ()) -> list[StoredMessage]` are identical in Task 1 (in-memory), Task 2 (Protocol + Postgres) and their uses in Tasks 3-5. `Batch(ids: tuple[int, ...], text: str)`, `AnswerBatch`, `BeforeRound`, `lead_turns(..., *, before_round=...)`, `collect_batch(store, conversation_id, pending)` match between Task 4 and Task 5. `persist_turn(store, conversation_id, assistant_reply)` is the 3-argument form everywhere from Task 3 on (including the flaky wrapper in Task 5's test). `history_for(store, conversation_id, window=..., exclude_ids=...)` matches Tasks 3 and 5. Module seams `turn_batching._sleep` / `_clock` are the names patched in Tasks 4-5 and `tests/conftest.py`.

### 4. Decisions the controller must confirm (also listed in the hand-off report)

1. Column DEFAULT: the spec says `DEFAULT false`; old code running between migration and deploy (and after a rollback) stores already-answered customer rows as `false`, which the new code would re-answer. The plan keeps the spec and adds Task 6 Step 6 (cut-over cleanup). Alternative: `DEFAULT true` (no code change needed -- both new inserts write the value explicitly) removes the window entirely.
2. `StoredMessage` had no `id`; the plan adds `id: int | None = None` and populates it on every read.
3. Several text messages inside ONE Meta delivery are processed sequentially by `channels/whatsapp.py`, so they are NOT merged (each answered in its own turn, each paying the debounce). The spec does not cover this; the plan leaves the webhook loop unchanged.
4. Meta timestamp handling: a future stamp is clamped to receipt time; a stale stamp (late Meta retry) is used as-is, which can place the message earlier in the thread and stop it counting as unread (`created_at > last_read_at`).
5. `MAX_BATCH_CHARS` truncation keeps the FIRST 4000 characters.
6. Beyond the spec text, the leader re-checks pause and the kill switch before each follow-up round, and re-claims after release to close the claim/release race; leftovers after `MAX_ROUNDS` (or after the kill switch flips off mid-burst) wait for the next inbound message, which then answers them.
7. Follow-up rounds re-send the typing indicator with the leader's original inbound `message_id` (later messages' wamids are not stored).
8. `load_history` is kept (composition of `open_conversation` + `history_for`) because four test modules use it; the app itself no longer calls it.
