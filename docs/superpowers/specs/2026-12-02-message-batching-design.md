# Message Arrival Storage and Burst Batching — Design

Date: 2026-12-02. Status: design approved by owner (Bhavesh); spec awaiting review.
Scope: pieces 1 and 2 of the owner's chat-quality request. Piece 3 (admin panel template bubble
fidelity) is a separate cycle and needs a screenshot from the owner first.

## Problem

1. `persist_turn` writes the customer message and the bot reply together AFTER the LLM finishes, so
   the customer message is stamped with the reply's time. The admin panel sorts by `created_at`, so
   when a customer sends two messages quickly the owner sees: customer 1, bot reply, bot reply 2.
2. Each inbound message runs its own independent turn. When a customer sends 2-3 messages together
   the bot answers each in isolation (each turn is unaware of the others), instead of answering all
   of them once.

## Goals

- Every customer message is stored the moment it arrives, with the time the customer sent it.
- A burst of messages is answered by ONE reply that considers all of them.
- No customer message is ever left unanswered because another turn was in flight.
- Kill switch, pause/handoff, ownership checks, button taps and the monitoring events are unchanged.

## Non-goals

Reply-first (queue) webhook, cheaper classifier, template bubble rendering in the admin panel,
changing how images are described. No new admin UI. No per-feature flag (rollback = redeploy the
previous commit; old code tolerates the new columns).

## Owner decisions

- Debounce window: 3 seconds (restarts when more messages arrive, capped at 8 seconds total).
- Single-message customers accept about 3 s extra latency.

## Architecture

### Data model (owner-run migration; apply BEFORE deploying the code)

- `messages.answered boolean NOT NULL DEFAULT true` (decided 2026-12-02 while planning: adding the column
  with a constant default fills every existing row with true, so nothing old can be re-answered and no
  backfill UPDATE is needed; rows written by pre-batching code between migration and deploy, or after a
  rollback, are also correctly "answered"). Only `append_inbound` writes `answered = false`, explicitly.
- Partial index `idx_messages_unanswered ON messages (conversation_id) WHERE role = 'user' AND
  NOT answered`.
- `conversations.turn_owner text NULL`, `conversations.turn_lease_until timestamptz NULL`.

(An "answered up to id N" cursor was rejected: bigserial ids are assigned at insert, not commit, so a
slow commit could be skipped. A per-row flag cannot skip.)

### ConversationStore additions (Protocol + Postgres + InMemory parity)

- `append_inbound(conversation_id, content, created_at: datetime | None) -> int` — inserts a
  `role='user'` row with `answered = false`; `created_at` defaults to now when None.
- `unanswered_user_messages(conversation_id) -> list[StoredMessage]` — `role='user' AND NOT answered`,
  ordered by id (arrival order).
- `mark_answered(message_ids: Sequence[int]) -> None` — `answered = true WHERE id = ANY($1)`.
- `claim_turn(conversation_id, owner: str, now: datetime, lease_until: datetime) -> bool` — one atomic
  `UPDATE ... WHERE id = $1 AND (turn_owner IS NULL OR turn_lease_until <= $3) RETURNING id`.
  Timestamps are computed in Python and passed as plain parameters (an `$2 - $3::interval` style
  expression fails to PREPARE on Postgres; see error_learnings 2026-12-02).
- `release_turn(conversation_id, owner) -> None` — clears only if `turn_owner = $2`.
- `recent_messages(conversation_id, limit, exclude_ids: Sequence[int] = ())` — history for the LLM
  must not include the batch being answered.

### Flow (core/conversation.py, new coordinator module `app/core/turn_batching.py`)

Constants: `DEBOUNCE_SECONDS = 3.0`, `DEBOUNCE_CAP_SECONDS = 8.0`, `MAX_ROUNDS = 3`,
`LEASE_SECONDS = 90`, `MAX_BATCH_CHARS = 4000`.

1. Existing gates run first and are unchanged: `send_mode == "off"` returns without storing; missing
   WhatsApp config returns.
2. Store the message now: `append_inbound(conversation_id, text, created_at=<Meta timestamp or now>)`.
   Meta's `timestamp` (unix seconds) is used when parseable, else the receipt time.
3. Paused conversation: the message is stored and immediately marked answered (so it is never
   answered after the pause ends); no reply — same behavior as today.
4. `claim_turn` with a random owner id. If NOT claimed, the webhook returns 200 immediately: the
   current leader will pick this message up (it is stored and unanswered).
5. Leader: fire the typing indicator (existing `will_send` gating), then debounce: sleep 3 s; if the
   set of unanswered ids changed and total wait < 8 s, sleep again; then take the batch =
   `unanswered_user_messages`.
6. Run the existing reply pipeline ONCE with `user_text` = the batch texts joined by newlines
   (truncated to `MAX_BATCH_CHARS`), history excluding the batch ids. Persist only the assistant
   message; `mark_answered(batch ids)`; send. Handoff, ownership, kill switch, send gates, wamid
   tracking and owner alert behave exactly as today.
7. After sending, re-read unanswered; if any arrived meanwhile and rounds < `MAX_ROUNDS`, repeat from
   step 5 (no extra initial wait needed beyond the debounce). Always `release_turn` in `finally`.
8. A leader that dies or hits the 55 s turn timeout leaves its messages unanswered; the lease expires
   after 90 s and the NEXT inbound message claims the turn and answers everything left over.

`persist_turn` becomes assistant-only (the user message is stored at arrival). Every other code path
that stores a `role='user'` message must either use `append_inbound` or mark it answered; the
implementation greps `append_message(` for `"user"` and handles each call site.

### Admin panel

No panel change is required: messages are now stored at arrival with the customer's send time, so
the existing `created_at` sort shows customer 1, customer 2, bot reply.

## Error handling

- Any exception in the leader loop: log type only, record the existing health events, release the
  lease in `finally`; unanswered messages stay for the next trigger.
- `claim_turn`/`append_inbound` failure (DB error) follows the existing swallow-and-ack-200 posture of
  `run_turn`, with `record_event(turn_fallback)`.
- Webhook ack stays inside the existing per-delivery budget (debounce is at most 8 s of the 55 s).

## Security

- No new endpoint or secret. `turn_owner` is a random uuid4 hex, never logged with PII.
- All new SQL parameterized with typed Python values; RLS already enabled on both tables.
- Ownership check and the "LLM never mutates" rule are untouched: the combined text only feeds the
  same classifier/agents as before.
- Log lines carry ids/counts only, never message text.

## Testing

- Store parity (memory + gated PG): append_inbound ordering and timestamp, unanswered query,
  mark_answered by ids, claim_turn exclusivity under concurrency (two concurrent claims -> exactly
  one True), expired lease can be stolen, release only by owner, recent_messages exclude_ids.
- Coordinator/engine: two concurrent `run_turn` calls (3 messages total) -> exactly one reply whose
  prompt contains all texts; a message arriving mid-LLM-call is answered in a follow-up round;
  `MAX_ROUNDS` bound; non-leader returns without replying; leader timeout/exception releases the lease
  and leaves messages unanswered; a later message answers all leftovers; paused path stores + marks
  answered; `send_mode off` stores nothing; combined text truncation; history excludes the batch.
- Admin thread order test: two customer messages then the bot reply, with Meta timestamps.
- The gated Postgres tests must be run once against a scratch database (or verified via PREPARE on a
  temp table through the Supabase MCP) before merge.

## Rollout

1. Show the exact migration SQL to the owner; apply it; verify columns/index.
2. Deploy; send test bursts from a test number; confirm one combined reply and correct panel order.
3. Rollback: redeploy the previous commit (old code ignores the new columns).

## Ordering and dependencies

Independent of the cheaper-classifier work (the classifier will later run once per batch, which this
design makes cheaper). The admin template-bubble fidelity piece follows separately.
