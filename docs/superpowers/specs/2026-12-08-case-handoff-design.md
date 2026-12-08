# Case-based handoff, ack-suppression and cancel-reason lookup — Design

Date: 2026-12-08. Owner-directed (Bhavesh, sole decision-maker; no client gate). UI changes are out of scope and brainstormed separately later.

## Problem (from live chats, 2026-12-07/08)

1. A handoff pauses the AI for a blanket 24h (`HANDOFF_PAUSE_WINDOW`). While paused, every customer message is stored, marked answered and gets no reply (`core/conversation.py`, paused branch). A customer sent 4 complaint messages, then 3 more the next day, and heard nothing for hours.
2. The owner handoff alert is free-text `send_text` to `owner_alert_number`. Meta delivers free text only inside the 24h customer-service window, so the alert may be silently failing. Must be verified first.
3. "Reason for cancellation" on an order the customer cancelled via the Cancel button triggered a human handoff, although our own records hold the reason.
4. Pure acknowledgements ("Ok didi", "Hm", thumbs-up) each got a full reply.
5. After a human replied, the AI stayed paused, so follow-up factual questions (tracking) went unanswered.

## Operating policy (owner decisions)

- No phone support. Humans reply in the same WhatsApp chat.
- The AI solves everything it can. Always-human categories: damaged/wrong item, refund or payment dispute, angry/threat language (social media, legal, abuse, repeated no-response complaints), courier failure after reship (RTO, lost parcel, stuck reship), and an explicit request for a person.
- Customer promise: a reply within 48 hours.
- After a human replies in a case: the AI answers facts (tracking, policy, products, cancel reason) and stays out of the complaint itself.

## Phase 0 — verify the owner alert (before building)

Check `health_events`/logs and Meta delivery for the existing handoff alert. If free text is undelivered, Phase B switches it to the approved `ops_alert_v2` template (UTILITY, one body variable, already live and drilled 2026-12-05).

## Phase A — no schema change

### A1. Ack-suppression
A pure function `is_pure_acknowledgement(text, last_assistant_text)` in `app/core/`, run before the classifier/LLM.
- Suppress (store, mark answered, no reply, no LLM call) when the normalised message consists only of ack tokens (ok, okay, k, hm, hmm, thanks, thank you, thx, didi/bhaiya address words, yes-like closers in en/hi/hinglish/gu) and ack emojis.
- Never suppress when: the message contains `?`; the bot's last message ended with a question or offered options; the event is a button tap; the message carries an image.
- Table-driven tests; token list lives in one constant.

### A2. Cancel-reason lookup
`order_tracking` context gains a `cancel_source` fact built only from our own records:
- our stored `cancel_requested` button tap (with date), else
- Shopify `cancelReason` (CUSTOMER / STAFF / DECLINED / FRAUD / INVENTORY / OTHER) re-fetched live, else
- the RTO record.
The agent states the fact. No guessing, no invention. If no source is known it says so and does NOT escalate (not a major issue). Ownership check unchanged (Critical Rule 3).

## Phase B — cases (migration; confirm with owner before applying)

### B1. `support_cases` table
Columns: id, conversation_id, phone_e164, category (damaged | refund | angry | courier | person_requested), urgency (normal | urgent), status (open | resolved), opened_at, last_customer_msg_at, last_human_reply_at, last_ack_at, alert_sent_at, reminder_1h_at, reminder_4h_at, reminder_36h_at, resolved_at, resolved_by. One open case per conversation. Repository behind a Protocol in `app/store/` (Postgres + in-memory), mirroring existing stores.

### B2. Conversation flow
- The agents' existing `handoff` flag opens a case (category from the classifier/agent) instead of setting a 24h pause. `paused_until` remains only for the manual admin "pause AI" control.
- Case open + customer message:
  - fact question: normal AI reply, with a prompt line "a case is open; do not discuss resolution; the team is handling the complaint";
  - complaint message: ack rule below.
- Ack rule: first complaint message gets the full ack; the rest of a burst gets nothing extra; a new message 6h+ after `last_ack_at` gets one short "still with our team" line.
- Ack text is fixed copy in `channels/copy.py` (en/hi/hinglish/gu), states "within 48 hours". Not LLM-written.
- Admin manual reply stamps `last_human_reply_at`. The case stays open until resolved.
- Close: admin endpoint (Resolve button comes with the later UI work) or auto-close after 7 days with no customer message.
- Opening a case must never block the customer reply (same ordering guarantee as today's persist-before-pause).

### B3. Owner alerts
- Instant alert when a case opens: category, phone, URGENT prefix for angry/threat. Sent via `ops_alert_v2` with the summary in `{{1}}`.
- Reminders at 4h and 36h without a human reply; urgent cases also at 1h. Never after `last_human_reply_at` is set or the case is resolved.
- `case_reminders` job (`/internal/jobs/case_reminders`, registered in `jobs.router.JOBS`), scheduled by Supabase pg_cron every 15 min. Sent-at columns make it idempotent. One case's failure never aborts the batch.
- Alert send failures only warn and record a health event; never re-send the customer reply.

## Constraints honoured
- LLM never triggers a mutation (cases are not order mutations; ack copy is deterministic).
- No secrets or tokens logged. Migration and pg_cron scheduling confirmed with owner before applying.
- Forward-compatible: categories and alert channels are data/config, so a human-handoff dashboard or extra channels attach additively.

## Out of scope
Admin UI (case list, Resolve button, filters) — separate brainstorm. Outbound proactive messages. Call/phone support.

## Testing
TDD per unit. Pure functions (ack detector, cancel-source resolver, reminder-due calculator) table-driven. Case transitions, reminder timing and dedupe against the in-memory store; Postgres variants skip without `TEST_DATABASE_URL`. Regression tests replay the five screenshot conversations.

## Delivery order
Phase 0 verify, Phase A (A1, A2), Phase B (B1 to B3). Each phase independently deployable.

## As built: deviations from this spec (folded in 2026-12-08)
These supersede the text above where they differ.
1. **Shopify `cancelReason` is deferred.** The `Order` model, GraphQL fields and mirror schema carry only `cancelled_at`; adding the reason touches the model, the query and a mirror column (another migration). A2 uses only the customer's own Cancel-button record (`order_actions`, `action == "cancel_requested"`, `result == "ok"`) and says "not recorded" otherwise. Follow-up candidate.
2. **Reminder clock is `awaiting_human_since`, not `opened_at`.** The spec said "no reminders after a human replied". The 2026-12-08 chat (human replied, customer followed up, nobody answered for hours) shows that would miss exactly that case. A new complaint message after a human reply restarts the wait and resets the reminder flags.
3. **Two extra categories:** `other` (LLM handoff with no keyword match) and `manual` (the admin replied in a chat that had no case).
4. **Urgency upgrade of an existing case is not implemented** (a normal case does not become urgent if the customer later threatens). YAGNI for v1; its reminder schedule stays normal.
5. **Manual admin replies no longer pause the AI** (they stamp the case). The existing "Resume AI" button and "Human" filter keep working through a small `chats.js` change driven by `case_open`; the real UI redesign remains a later brainstorm.
6. **`HANDOFF_JSON_CONTRACT` wording changes** to list the always-human situations, so damaged/refund/courier/threat cases reach the case flow. `customer_support` and `exchange` keep their own handoff wording.
7. **Fixed ack copy replaces the LLM's reply on a handoff turn** (the LLM text is discarded), which also removes the duplicated "handing over / connecting you" wording seen in the Anita chat.
8. **Threat detection is two-tier (review outcome).** Only the strict `is_strong_threat_language` may force a case; the broad `is_threat_language` only sets urgency on top of an LLM-decided handoff.
9. **Case recording is gated on `will_send`** (no cases in shadow mode or for non-allowlisted phones).

Rollback: `git revert` the Phase B commits; the `support_cases` table is additive and can stay. Phase A has no schema. If the cases table is missing or failing in production, the guarded code paths fall back to the legacy 24h pause automatically.
