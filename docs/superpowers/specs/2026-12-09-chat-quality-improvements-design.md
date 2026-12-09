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
