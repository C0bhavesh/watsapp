# Lifecycle Templates Redesign — Design

**Date:** 2026-12-15
**Status:** Design approved by owner (brainstorming), awaiting spec review
**Owner decisions:** all choices below were made by the owner during brainstorming on 2026-12-15.

## 1. Goal

Replace the current WhatsApp template set (`cod_confirmation`, `prepaid_order`, `order_shipped`,
`order_delivered`, `order_out_for_delivery`, `order_delayed_in_transit`) with a redesigned, warmer,
short-and-informative lifecycle covering the whole order journey, in **English and Hindi**, plus a
**delivery-address confirmation / change** flow.

Template wording is NOT final in this spec. The owner will request each template one at a time,
then submit both language versions to Meta by hand. Template names, variable order and button
types fixed at that point are recorded in the implementation plan.

## 2. Message lifecycle

| # | Template | Sent to | Trigger | Product photo (image header) | Order details | Button |
|---|---|---|---|---|---|---|
| 1a | New Order (Prepaid) | Prepaid orders | Shopify `orders/create` | Yes | Yes | none |
| 1b | New Order (COD) | COD orders | Shopify `orders/create` | Yes | Yes | **Confirm Order** (quick reply) |
| 8 | Confirm Delivery Address | All orders | See §4.1 | No | Address block | **Address is Correct** (quick reply) |
| 2 | Dispatched | All | Shopify fulfillment created | No | No | **Track Your Order** (URL) |
| 3 | In Your City | All | ad2ship scan city matches delivery city (§5) | No | No | **Track Your Order** (URL) |
| 4 | Out for Delivery | All | ad2ship status out-for-delivery (existing job) | Yes | No | **Track Your Order** (URL) |
| 5 | Delivered | All | Delivered (existing delivery detection) | Yes | Yes | none |
| 6 | RTO | Returned orders only | ad2ship status `rto*` | No | No | none |
| 7 | Delayed in Transit | Stuck parcels | Existing delay check | No | No | **Track Your Order** (URL) |
| — | COD reminder | COD, no tap within 1 h | Existing reminder job | re-sends 1b once, unchanged logic |

9 templates x 2 languages = 18 Meta templates.

### 2.1 Content rules (all templates)

- Short and informative. Bold header line with one emoji, warm "what happens next" line, short sign-off.
- No "automated notification / bot-managed number / do not reply" line: the bot answers replies.
- **Footer** (Meta footer field, all templates): `हिंदी में संदेश पाने के लिए "hindi" लिखें`.
  The Hindi versions carry an equivalent footer pointing back to English (`"english"`); exact text decided when drafting.
- **Order details** (1a, 1b, 5 only): Order ID, product, color, size, quantity, amount (paid / pay on delivery).
- **Multi-item orders:** photo, product, color, size taken from the first line item; the product
  variable becomes e.g. `Kurta Set (+2 more items)`; amount is the full order total.
  Meta variables cannot contain newlines and cannot be empty, so no separate "more items" line.
- **Track Your Order** is a URL button: `https://ad2ship.com/track-order/{{awb}}` (dynamic suffix).
  A link works on every tap for the life of the message.
- **In Your City** includes "Expected by {{date}}" from ad2ship; when ad2ship has no date the variable
  reads "very soon". It also tells the customer the courier may call from a number flagged as spam.
- **Out for Delivery** checklist: answer the courier's call or keep someone at the address;
  `{{payment_line}}` ("Keep ₹X cash ready" for COD / "Already paid, nothing to pay" for prepaid);
  record an unboxing video; do not accept a tampered parcel.
- **COD (1b)** has only a **Confirm Order** button (no Cancel button) and the line
  "Changed your mind? Simply type *cancel* in this chat."

## 3. Cancel flow (typed "cancel")

Per CRITICAL RULE 2, free text never mutates. Typed cancel (any wording) → intent classified →
order re-fetched from Shopify → ownership check → bot replies "Do you want to cancel order #X?"
with a **Yes, cancel** button → only that tap runs `orderCancel`. This reuses the existing cancel path;
only the COD template's buttons change.

## 4. Address confirmation and change

### 4.1 When template 8 is sent

- **Prepaid:** 10 minutes after template 1a is sent.
- **COD:** immediately when the customer taps **Confirm Order**; if no tap within 10 minutes of 1b
  being sent, send it anyway.
- **Skip** if, at send time (re-fetched from Shopify), the order is cancelled or already fulfilled/dispatched.
- Sent at most once per order.

Template variables: name, order no, address lines, city, state, pincode, phone (from the Shopify
shipping address). Split into separate variables because variables cannot contain newlines.

### 4.2 "Address is Correct" tap

Adds Shopify tag `address-confirmed` and replies "Thank you! Your address is confirmed." No reminder
if never tapped; the order ships normally.

### 4.3 Customer sends a new address (free text)

1. Intent classified as address change; order re-fetched; ownership check.
2. **If not yet dispatched:** the LLM extracts a structured address; we validate it deterministically
   (6-digit pincode, valid 10-digit Indian mobile, required fields present). The bot reads it back
   with a **Yes, update address** button. Only that tap runs `orderUpdate` (shipping address) and adds
   tag `address-updated`; the bot confirms. Invalid / incomplete → bot asks for the missing part.
3. **If already dispatched:** bot replies politely that the parcel is with the courier and the address
   can no longer be changed, and flags the chat for the team (existing case/handoff alert).

This moves the address-change flow from "deferred" into scope. It is added as a new module/adapter,
without restructuring existing modules (CRITICAL RULE 4).

## 5. "In Your City" detection

- Compare ad2ship's latest-scan `current_city` with the order's shipping-address city.
- Normalise both: lowercase, trim, collapse spaces, strip hub words (e.g. "hub", "gateway", "dc").
- Built-in alias table mapping alternate names to one canonical city
  (e.g. Bengaluru/Bangalore, Gurugram/Gurgaon, Mumbai/Bombay, Vadodara/Baroda, Kolkata/Calcutta,
  Chennai/Madras, Puducherry/Pondicherry, Thiruvananthapuram/Trivandrum, Mysuru/Mysore, Prayagraj/Allahabad).
- No match → message skipped (never sent wrongly). Out for Delivery still sends as today.
- Sent at most once per fulfillment (notify-guard kind, like out-for-delivery).

## 6. RTO message

- Triggered when ad2ship status starts with `rto`; at most once per fulfillment.
- Reason: courier last-scan text mapped to one of:
  "you were not available", "the delivery was refused", "the address could not be found",
  "we could not reach you on phone"; anything unrecognised → "the courier could not complete the delivery".
  Mapping table exists in both English and Hindi.

## 7. Language preference

- Stored per customer phone number (default English).
- **Switch to Hindi** when an inbound message is the keyword `hindi` / `हिंदी` (case-insensitive,
  trimmed) OR is written predominantly in Devanagari script. On switching: re-send the **last template**
  this customer received, in Hindi; all later templates and bot replies are in Hindi.
- **Switch to English** on keyword `english` (or `इंग्लिश`): later messages in English; nothing re-sent.
- Hinglish (Roman-script Hindi) does not switch; stays English.
- Hindi style: simple everyday Hindi in Devanagari, keeping common English loanwords
  (ऑर्डर, डिलीवरी, कूरियर, ट्रैक).
- Re-sending the last template happens inside the 24 h window opened by the customer's message.
  If its Hindi version is missing/unapproved, fall back to English and log.

## 8. Architecture impact (ports & adapters)

- **Template catalog** (`admin/template_catalog.py`, `channels/whatsapp_templates.py`, webhook
  constants): becomes language-aware — each logical template maps to an `{en, hi}` Meta name; support
  image header param, URL-button suffix param, and quick-reply buttons.
- **Store** — two additions (DB migrations; confirm with owner before applying, CRITICAL RULE 5):
  - customer language preference (phone → `en` | `hi`, updated_at);
  - address-message schedule per order (due_at, sent_at / skipped reason) — or columns on `order_mappings`; decided in the plan.
- **Jobs:** `proactive_shipping` gains in-city and RTO detection (new notify-guard kinds);
  a new/extended sweep sends due address messages (prepaid +10 min, COD no-tap +10 min).
- **core:** language detection (keyword + script) and address-change intent/flow as new modules;
  city normaliser + alias table; RTO reason mapper (pure functions, unit-tested).
- **shopify client:** `orderUpdate` shipping address, `tagsAdd` (exists), product image URL in the order query.
- Admin manual-resend dialog keeps working off the catalog.

## 9. Out of scope / later

- Rollout / switch-over method from old to new templates — decided when templates are approved.
- Final template wording — drafted one at a time on request.
- Dropped: Fraud Payment Alert, Order Booked, Return Order Booked, "bot-managed number" line.
- Gujarati.

## 10. Testing

- Unit: city normaliser/aliases, RTO reason mapper, language detector (keyword, Devanagari, Hinglish),
  address validator, multi-item product-line builder, payment_line builder, expected-date fallback.
- Integration: each trigger sends the right template in the right language with correct params;
  address-message timing (prepaid +10, COD on tap, COD no-tap +10, skip when cancelled/dispatched);
  cancel and address-change only mutate on button tap; language switch re-sends last template once.
