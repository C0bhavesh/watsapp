# Address Confirmation and Change (Plan 3) — Design

**Date:** 2026-12-20
**Status:** Design approved by owner (brainstorming, 2026-12-20). Not implemented.
**Parent spec:** `2026-12-15-lifecycle-templates-redesign-design.md` section 4 (this doc narrows and
settles it). Plan 4 (pincode verification, parent section 8) is OUT of scope here.

## 1. Owner decisions (2026-12-20)

- Plan 3 is built alone first; Plan 4 follows later.
- Meta template `v2_address` (template 8) is approved in English and Hindi (confirmed in Meta).
  `v2_pincode_warning` is also Active but belongs to Plan 4.
- Template 8 delay of "10 minutes" may be 10 to 15 minutes in practice (existing 5-minute outbox drain).
  No new cron, no deploy-config change.
- A chat address change replaces the **full address, merged**: the LLM extracts only the fields the
  customer changed, we merge them over the current Shopify shipping address, read the complete result
  back, and the confirm tap writes it. Name and phone stay unless the customer supplies new ones.

## 2. Safety rules (unchanged, non-negotiable)

- The LLM never mutates. It classifies intent and extracts fields only. Only the deterministic button
  tap runs `orderUpdate` or `tagsAdd`.
- Re-fetch the order from Shopify before every step; ownership check (sender phone matches the order)
  before revealing any address.
- Every customer-facing send goes through the outbox (send_mode, allowlist, stale guard).
- No secrets in code or logs. Migrations are confirmed with the owner before being applied.

## 3. Template 8 send (`v2_address`)

- **Due time:** when template 1a (prepaid) or 1b (COD) is sent, record `address_due_at = sent + 10 min`.
  A COD **Confirm Order** tap sets `address_due_at = now` (if template 8 not yet sent).
- **Sweep:** the existing 5-minute outbox drain job also picks up orders whose `address_due_at` has
  passed and `address_sent_at` is null, and enqueues template 8.
- **At send time:** re-fetch the order; skip (record a skip reason) if cancelled or fulfilled/dispatched.
  Sent at most once per order.
- **Variables** (spec 8a): customer_name, order_id, address_line, city_name, state_name, pincode,
  phone_number, from the Shopify shipping address; language is the customer's stored preference (en/hi).
  Variables never contain newlines.

## 4. "Address is Correct" tap

Ownership check, re-fetch, `tagsAdd` `address-confirmed`, reply "Thank you! Your address is confirmed."
in the customer's language. No reminder if never tapped. A single no-op hook (`pincode_gate`) sits
before the tag so Plan 4 can later intercept flagged orders without restructuring.

## 5. Free-text address change

1. Intent classified as address change; order re-fetched; ownership check.
2. **Dispatched/fulfilled:** polite refusal (parcel is with the courier, address can no longer change)
   and the existing case/handoff alert for the team.
3. **Not dispatched:** LLM extracts only the changed fields into a typed model. They are merged over
   the current Shopify address.
4. **Deterministic validator** on the merged address: 6-digit pincode, valid 10-digit Indian mobile,
   required fields present. A second `pincode_gate` hook is reserved here for Plan 4.
5. Invalid or incomplete: the bot asks for the missing part (nothing stored as confirmed).
6. Valid: the bot reads the full merged address back with a **Yes, update address** button. The button
   payload carries a short-lived id of the stored pending address, never the address itself.
7. On tap: ownership check, re-fetch, refuse if now dispatched/cancelled or if the pending address is
   expired or superseded; otherwise `orderUpdate` (shipping address), `tagsAdd` `address-updated`,
   confirm to the customer. A newer proposal replaces the older pending one.

## 6. Units

| Unit | Responsibility | Depends on |
|---|---|---|
| `core/address_model` + `address_merge` | typed address, merge of changed fields (pure) | none |
| `core/address_validation` | deterministic validator (pure) | address_model |
| `core/address_flow` | intents, read-back, tap handling, dispatched refusal | store, shopify port, sender port, LLM provider port |
| LLM extractor (via `providers/`) | extract changed fields, no mutation | LLMProvider |
| `shopify/` client | add `orderUpdate` (shipping address); `tagsAdd` exists | GraphQL client |
| `jobs/outbox_drain` extension | send due template 8 | store, catalog |
| `channels/` + template catalog | wire `v2_address`, the two buttons, the new intent | existing v2_templates |

## 7. Storage (migration; owner confirms before applying)

- `order_mappings`: `address_due_at`, `address_sent_at`, `address_skip_reason`.
- Pending address: table (order id, phone, merged address JSON, created_at, expires_at, superseded flag),
  with a short expiry.
- Postgres and in-memory implementations behind the store interfaces.

## 8. Testing (TDD)

- Unit: merger (partial, full, name/phone retained), validator (pincode, mobile, required fields),
  payload id handling, expiry.
- Integration: template 8 timing (prepaid +10, COD tap now, COD no-tap +10); skipped when cancelled or
  dispatched; sent once; address-correct tag; change flow read-back; only a tap mutates (typed "yes"
  does not); dispatched refusal plus alert; stale or superseded pending tap refused; ownership failures;
  Hindi and English replies; send goes through the outbox.

## 9. Out of scope

Pincode directory, templates 9 and 10, COD auto-cancel, courier address-failure trigger (all Plan 4).
Gujarati. Changing name or phone unless the customer supplies them in the same message.
