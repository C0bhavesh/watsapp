# Chat quality improvements from the production chat review — Design

Date: 2026-12-09. Owner-directed (Bhavesh, sole decision-maker; no client gate). Source: a read-only review of the production database (531 real conversations, ~2,200 customer messages, 2026-08-10 to 2026-12-09). Four independent improvements; each can ship on its own. Complaint intake is a separate spec (`2026-12-09-complaint-intake-design.md`).

## Evidence (production, read-only)

- 63 of 531 conversations (12%) produce 1,113 of 2,223 customer messages (50%), mostly repeated "where is my order / kab milega".
- The bot sends only order-confirmation, shipped and delivered notifications. Nothing for "out for delivery" or "stuck in transit".
- 201 chats start with the pre-filled "Hi, I'd like some help with my order." Of 189 matched, 165 (87%) have NO order under the sender's phone; 125 of those never wrote again after the bot asked for an order ID or email. The rest are mostly pre-sale (COD, PIN code, size, price).
- "Something went wrong on our end" was shown to customers 25 times (LLM provider `InternalServerError`, 28 `db_error` health events, last 2026-12-06). The bot gives up without retrying, and on a provider error `customer_support` returns `handoff=True`, so each outage opens a case and pages the owner.
- 191 notifications ended `failed` / `inline_timeout` (106 on 2026-12-06; still 1-8 a day). `inline_timeout` means the 3-second inline send budget expired: the outcome is UNKNOWN (Meta may have accepted it), not "never delivered". It is terminal by the 2026-12-01 owner decision, to avoid duplicates.

## Decisions (owner, 2026-12-09)

1. **Timed-out notifications:** resend ONCE for `fulfillment_shipped` and `fulfillment_delivered`, accepting rare duplicates (this deliberately relaxes the 2026-12-01 "never requeue" rule for these two kinds only). NEVER for `order_confirmation`. Do not backfill the 2026-12-06 batch.
2. **LLM errors:** retry once, then a backup model if one is configured, before the fixed fallback text. A transient provider error never opens a case and never pages the owner.
3. **Greeting:** the pre-filled opener and bare greetings get a menu, not a request for an order ID.
4. **Proactive messages:** send both "out for delivery" and "delayed in transit" messages (two new Meta templates).

## 1. Resend a timed-out shipped/delivered notification once

- In `send_inline_outbound` (jobs/outbox_drain.py), when the failure code is `inline_timeout` and the row kind is `fulfillment_shipped` or `fulfillment_delivered` and the row has not been resent before (`retry_count == 0`), requeue the row once instead of writing terminal `failed`. Every other kind, every other failure code and a second timeout stay terminal.
- The resend is picked up by the existing 1-minute `outbox_drain` job.
- Stale guard: at resend time, skip (mark `suppressed`, reason `stale`) if the order has since moved past the notification: do not send "shipped" once the order is delivered, RTO or cancelled; do not send "delivered" if it is no longer delivered.
- The inline wait for these two kinds is raised from 3 s to a value that still fits the Shopify 2xx < 5 s webhook ack, chosen in the plan from the measured handler time.
- A second `inline_timeout` stays terminal and raises one owner alert (existing alert path), so a persistent Meta problem is visible.
- Safety: `send_mode` kill switch and allowlist apply unchanged. No change to order confirmations.

## 2. LLM retry and backup model

- On a provider error, `core/conversation.py` retries the agent call once. If a backup model is configured (`app_config`, a new optional key, same encrypted vault as other LLM settings), a second failure falls over to it. The 20 s agent timeout and the webhook budget bound the total.
- `customer_support` no longer returns `handoff=True` on `ProviderError`. The customer gets the existing fixed fallback ("Something went wrong on our end. Please try again shortly."), without the "connecting you with our team" tail, no case is opened and no owner page is sent. The `turn_fallback` health event stays.
- Missing backup-model config simply skips the backup step.

## 3. Greeting menu

- A message that is the pre-filled opener ("Hi, I'd like some help with my order.", normalised) or a bare greeting ("hi", "hello", "hii", "hlo") with no open intake or case is answered with ONE fixed WhatsApp interactive LIST message (reply buttons are capped at 3, the owner chose 4 options): Track my order / Return or exchange / Help choosing or buying / Talk to the team.
- Fixed copy in en/hi/hinglish/gu via `copy_for`. No LLM call for the menu.
- A row tap is handled deterministically (like existing button taps), no LLM intent guess:
  - Track my order: if the sender's phone has orders (existing ownership check), show them using the normal order-tracking path; if none, ask for the order number and say the answer is sent only to the phone that placed the order.
  - Return or exchange: route to the existing policy/exchange agent.
  - Help choosing or buying: route to the product agent and share the store link (no "which order" question).
  - Talk to the team: the existing immediate handoff (case, 48-hour ack, owner alert).
- Free text after the menu works as today.

## 4. Proactive "out for delivery" and "delayed" messages

- Two new WhatsApp templates (UTILITY): `order_out_for_delivery` and `order_delayed_in_transit`, wording and four-language variants written in the plan, submitted to Meta by the owner (OWNER GATE; approval takes days).
- Trigger, out for delivery: the fulfillment's shipment status becomes out-for-delivery (from the existing fulfillment/delivery-confirm data); one message per fulfillment.
- Trigger, delayed: a fulfillment is in transit and has had no status movement for N days. N is an owner-editable control with a default chosen in the plan; one message per fulfillment.
- Sent through the existing outbox (`outbound_messages`) with a dedupe key per fulfillment and kind, so a customer gets each message at most once. `send_mode` and allowlist apply unchanged; suppressed counts as today.
- Never sent for delivered, RTO or cancelled orders.

## Safety rules (unchanged)
- The LLM never triggers a mutation. None of these changes touches Shopify state.
- No secret is logged; logs carry ids and exception type names only.
- Missing new config or tables degrades to today's behaviour; no customer message is dropped.
- Meta templates are customer-visible: wording is shown to the owner for approval before submission.

## Build order
1. LLM retry and backup model (smallest, no schema).
2. Greeting menu (no schema, no Meta template).
3. Timed-out notification resend.
4. Proactive messages (needs Meta template approval; build and test while waiting, ship after approval).

## Out of scope
Complaint intake and video evidence (separate spec); address-change flow; courier-failure collect-first; SMS fallback for numbers not on WhatsApp (error 131026); a catalog-aware product-answer agent beyond routing to the existing product agent.

## Open points for the plan
- Exact inline wait for shipped/delivered, from measured webhook time.
- Default N for the delayed message.
- Backup model identifier and where the owner sets it.
- Template wording per language.

## Plan decisions
Decisions taken while writing and building the plan (answers to the open points above, and deviations from this spec found by reading the code). All four phases are merged (PRs #4-#7, 2026-12-12).

**Answers to the open points**
- **Inline wait:** 2.5 s in the webhook (httpx 2.0 s), 4.0 s in the delivery/proactive sweeps (no Shopify ack). The code used 2.0 s, not the 3 s assumed. Real handler duration was not measured.
- **Default N:** 3 days without a courier scan (range 2-10, control `delayed_transit_days`), only for shipments 3-15 days old. Production transit p50 3.4 d, p90 6.3 d.
- **Backup model:** plain `app_config` key `llm_backup_model` set in Controls; recommended `vertex_ai/gemini-2.5-flash`. Enabling it for the Vertex project is an owner gate.
- **Template wording:** `en` only, like `order_shipped`/`order_delivered`; hi/gu wording supplied for later submission; Hinglish has no Meta language code.

**Deviations**
1. **Where the retry lives.** Every agent and `classify_intent` catch `ProviderError` themselves, so `core/conversation.py` never sees it. The retry and backup step live in `providers/resilient.py` (`ResilientProvider`), which the turn hands to the agents; conversation.py only creates it and records the event.
2. **Backup model storage.** A model id is not a secret (the only encrypted LLM value is the api key), so it is the plain `app_config` key `llm_backup_model`, and must share the active provider's prefix so it reuses the same credentials.
3. **Fallback wording.** `error_fallback` no longer promises a team connection (no case opens): "Something went wrong on our end. Please try again shortly." in all four languages.
4. **`turn_fallback` event.** None was recorded for provider errors before. `turn_fallback`/`llm_unavailable` is now recorded once per failed batch and feeds the existing `turn_degraded` health rule (3 in 15 minutes), so a sustained outage can page the owner; a single transient error never does and never opens a case.
5. **"No open intake" (corrected).** Complaint intake has since been built and merged (PR #2, `df1dd2a`). `greeting_allowed` in `core/conversation.py` is still only `existing_case is None`; no separate intake term was needed because a collecting intake is handled earlier in `_answer_batch` (it owns the conversation and returns before the greeting gate is reached).
6. **Greeting variants.** Beyond "hi", "hello", "hii", "hlo": repeated letters, "hey", and one filler word ("hi there", "hello ji"). Any digit, "?" or non-Latin word is real content.
7. **"Help choosing or buying".** Fixed copy with the store link (no LLM); the next message reaches the product agent through normal routing.
8. **"Return or exchange"** routes to the `policy` agent; an actual exchange request next routes to the `exchange` agent as today.
9. **Inline wait.** See the first answer above; Task 13's live check was meant to measure it.
10. **Outbox drain schedule (corrected).** At plan time no outbox drain cron existed (`cron.job` held only `delivery-confirm-sweep`, `warmup-ping`, `health-check`, `case-reminders-sweep`). The scheduled outbox retry sweep (2026-12-10) then added the `outbox-retry-sweep` pg_cron job, every 5 minutes, driving `/internal/jobs/outbox_drain`. A requeued resend is therefore picked up within about 5 minutes (the 1-minute cadence assumed here is not needed for the 60-minute expiry). Whether the plan's Task 13 (a separate 1-minute `outbox-drain` job) is still wanted is an open owner question.
11. **Resend marker and second timeout.** "Not resent before" uses the existing `outbound_messages.retry_count` (shared with the delivery-failure auto-retry). The resend goes through the drain, so its second `inline_timeout` is detected there as `resend_timeout` (terminal, one owner alert). A resend whose connection never opened is retried normally, no alert. The resend branch is layered on top of the retry sweep's connect-phase(retry)/ambiguous(terminal) split, not replacing it.
12. **Out-for-delivery trigger.** Shopify fulfillment data is too sparse (1,471 fulfillments have no status), so two triggers: the webhook's `shipment_status = out_for_delivery` (queued, sent by the drain) and the sweep's ad2ship check. Whether Shopify sends that value for this store is unverified.
13. **Delayed definition.** Measured from ad2ship's last scan date (`Ad2shipTracking.last_scan_on`); no scan date, no message.
14. **Template languages.** `en` only (see above).
15. **Owner switch.** New control `proactive_shipping` (default off) keeps Phase 4 dark until Meta approves the templates.
