# Lifecycle Templates Redesign — Design

**Date:** 2026-12-15
**Status:** Design approved by owner (brainstorming). Do NOT implement until the owner says so.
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
| 9 | Pincode Warning | Flagged **COD** orders not fixed | 2 h after template 8 (§8) | No | Pincode + city | **My Address is Correct** (quick reply) |
| 10 | Order Cancelled (incomplete address) | Flagged COD orders not fixed | 12 h after template 9 (§8) | No | Order ID | none |

11 templates x 2 languages = 22 Meta templates. Templates 9 and 10 must be templates (not session
messages) because they can fall outside the 24 h customer-service window.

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
if never tapped; the order ships normally. Exception: an order flagged by the pincode check follows §8.3
(the tap does not clear the flag).

### 4.3 Customer sends a new address (free text)

1. Intent classified as address change; order re-fetched; ownership check.
2. **If not yet dispatched:** the LLM extracts a structured address; we validate it deterministically
   (6-digit pincode, valid 10-digit Indian mobile, required fields present, and the pincode check of §8). The bot reads it back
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

## 8. Pincode verification

### 8.1 Data

- New table loaded from India Post's all-India pincode directory (data.gov.in, open data):
  pincode, post office names, sub-district/taluk, district, state.
- Each pincode gets an **accepted-names set**, built automatically: district, sub-district, every post
  office name, normalised variants (lowercase; strip "urban", "rural", "city", "h.o", "s.o", "b.o" and
  similar), plus the city alias table of §5 (e.g. 560001 accepts "Bangalore Urban", "Bangalore", "Bengaluru").
- **Admin-editable extra aliases** (pincode or district → extra accepted name), so a false mismatch
  is fixed once by the team and passes from then on.
- DB migration required — confirm with owner before applying (CRITICAL RULE 5).

### 8.2 Check

Runs on every new order (prepaid and COD) and again whenever the address is updated via chat (§4.3).

- **Pass:** pincode is 6 digits, exists in the directory, the address city is in the pincode's
  accepted-names set, AND the address state matches the pincode's state. → nothing happens.
- **Fail:** Shopify tag `pincode-invalid` (not 6 digits / unknown pincode) or `pincode-mismatch`
  (pincode belongs to another city or state).
- A later passing address (chat update) removes the tag and ends the flow below.

### 8.3 Flow for a flagged order

1. Template 8 (address confirmation) is sent as normal (§4.1).
2. **Customer taps "Address is Correct" on a flagged order:** bot replies (session message)
   "Pincode X belongs to Y, but your address says Z. Please send the correct address." with a
   **My address is correct** button. Tapping it stops the auto-cancel countdown and adds tag
   `pincode-review` for the team; the mismatch tag stays.
3. **No passing fix 2 h after template 8:**
   - **COD:** send template 9 (Pincode Warning: pincode does not match, send correct full address, or
     the order is cancelled in 12 hours). Its **My Address is Correct** tap behaves like step 2's
     button: stops the countdown, adds `pincode-review`.
   - **Prepaid:** no warning is sent (it would promise a cancellation that never happens); add tag
     `cancel-review` for the team.
4. **COD, no passing fix 12 h after template 9:** `orderCancel` in Shopify (deterministic system job,
   not LLM) and send template 10 (Order Cancelled — incomplete address).
5. Before every step, re-fetch the order from Shopify; if cancelled or dispatched, or the address now
   passes, stop without sending.

## 8a. Meta template registry (as submitted by owner)

Brand name in all templates: **TAVAS**. Each template exists in Meta under ONE name with two
languages: English `en` and Hindi `hi` (same name, language code differs). Category: Utility.
Body variables are NAMED; URL-button suffix is positional `{{1}}` = AWB
(`https://ad2ship.com/track-order/{{1}}`).

| # | Name | Header | Body variables | Button |
|---|---|---|---|---|
| 1a | `v2_prepaid` | Image (product) | customer_name, order_id, product_name, product_color, product_size, total_quantity, order_amount | — |
| 1b | `v2_cod` | Image (product) | same as 1a | Quick reply "Confirm Order" / "ऑर्डर कन्फर्म करें" |
| 2 | `v2_dispatched` | — | customer_name, order_id, courier_name | URL "Track Your Order" / "ऑर्डर ट्रैक करें" |
| 3 | `v2_in_city` | — | customer_name, order_id, city_name, delivery_date | URL (track) |
| 4 | `v2_out_for_delivery` | Image (product) | customer_name, order_id, payment_line | URL (track) |
| 5 | `v2_delivered` | Image (product) | customer_name, order_id, product_name, product_color, product_size, total_quantity | — |
| 6 | `v2_rto` | — | customer_name, order_id, rto_reason | — |
| 7 | `v2_delayed` | — | customer_name, order_id, courier_name | URL (track) |
| 8 | `v2_address` | — | customer_name, order_id, address_line, city_name, state_name, pincode, phone_number | Quick reply "Address is Correct" / "पता सही है" |
| 9 | `v2_pincode_warning` | — | customer_name, order_id, pincode, city_name | Quick reply "My Address is Correct" / "मेरा पता सही है" |
| 10 | `v2_cancelled` | — | customer_name, order_id | — |

Language-dependent variable values (filled by our code per language):
- `delivery_date` fallback: "very soon" / "जल्द ही".
- `payment_line`: COD "Please keep ₹X cash ready (Cash on Delivery)" / "कृपया ₹X कैश तैयार रखें (कैश ऑन डिलीवरी)";
  prepaid "Already paid, nothing to pay at delivery" / "पेमेंट हो चुका है, डिलीवरी पर कुछ नहीं देना है".
- `rto_reason` (§6): not available → "you were not available at the address" / "आप पते पर उपलब्ध नहीं थे";
  refused → "the delivery was refused" / "डिलीवरी लेने से मना कर दिया गया";
  address → "the address could not be found" / "पता नहीं मिल पाया";
  unreachable → "we could not reach you on phone" / "फ़ोन पर आपसे संपर्क नहीं हो पाया";
  other → "the courier could not complete the delivery" / "कूरियर डिलीवरी पूरी नहीं कर सका".
- `product_name` for multi-item orders: "<first item> (+N more items)" (Hindi wording decided in the plan).
- Empty color/size → "-".

## 9. Rollout

Nothing switches from the old templates to the new ones until the owner confirms that **all** templates
(both languages) are approved in Meta. Then all switch together. There is no admin switch or
rollback flag (owner decision 2026-12-16): v2 templates and the Hindi/English language switch are
always active once deployed.

## 10. Architecture impact (ports & adapters)

- **Template catalog** (`admin/template_catalog.py`, `channels/whatsapp_templates.py`, webhook
  constants): becomes language-aware — each logical template maps to an `{en, hi}` Meta name; support
  image header param, URL-button suffix param, and quick-reply buttons.
- **Store** — two additions (DB migrations; confirm with owner before applying, CRITICAL RULE 5):
  - customer language preference (phone → `en` | `hi`, updated_at);
  - address-message schedule per order (due_at, sent_at / skipped reason) — or columns on `order_mappings`; decided in the plan;
  - pincode directory + accepted-names + admin extra aliases (§8.1);
  - pincode-flow state per order (flag, warning sent_at, review/cancel outcome).
- **Jobs:** `proactive_shipping` gains in-city and RTO detection (new notify-guard kinds);
  a new/extended sweep sends due address messages (prepaid +10 min, COD no-tap +10 min) and runs the
  pincode flow (warning at +2 h, COD cancel / prepaid review at +12 h).
- **core:** language detection (keyword + script) and address-change intent/flow as new modules;
  city normaliser + alias table; RTO reason mapper; pincode checker (pure functions, unit-tested).
- **admin:** screen to add extra accepted names for a pincode/district.
- **One-off data load:** script to import the India Post directory into the pincode table.
- **shopify client:** `orderUpdate` shipping address, `tagsAdd` (exists), product image URL in the order query.
- Admin manual-resend dialog keeps working off the catalog.

## 11. Out of scope / later

- Final template wording — drafted one at a time on request.
- Dropped: Fraud Payment Alert, Order Booked, Return Order Booked, "bot-managed number" line.
- Gujarati.

## 12. Testing

- Unit: city normaliser/aliases, RTO reason mapper, language detector (keyword, Devanagari, Hinglish),
  address validator, multi-item product-line builder, payment_line builder, expected-date fallback,
  pincode checker (pass, unknown pincode, wrong city same state, wrong state, alias/post-office/admin-alias pass).
- Integration (pincode flow): flagged order tagged; fix via chat clears tag; "Address is Correct" on a
  flagged order → prompt, then "My address is correct" → `pincode-review`, no cancel; warning at +2 h;
  COD cancel + template 10 at +12 h; prepaid → `cancel-review`, no cancel; every step stops if the
  order is cancelled/dispatched/fixed.
- Integration: each trigger sends the right template in the right language with correct params;
  address-message timing (prepaid +10, COD on tap, COD no-tap +10, skip when cancelled/dispatched);
  cancel and address-change only mutate on button tap; language switch re-sends last template once.
