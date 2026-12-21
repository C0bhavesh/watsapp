# Pincode Verification (Plan 4) Design

Date: 2026-12-21. Status: approved by the owner in brainstorming, awaiting spec review.
Parent spec: `docs/superpowers/specs/2026-12-15-lifecycle-templates-redesign-design.md` section 8
(this document narrows and adjusts it; where they differ, this document governs).
Builds on Plan 3 (`2026-12-20-address-confirmation-change-design.md`), which shipped
`core/address_gate.pincode_gate` as a no-op attachment point.

## 1. Owner decisions (2026-12-21)

1. **No automatic cancel and no template 10 in this plan.** A flagged order is tagged and the owner
   is alerted on WhatsApp at once so the owner can check it. Auto-cancel stays deferred (it would
   cancel real orders on a noisy city match).
2. **Template 9 is sent**, COD hard flags only, 2 hours after template 8, as in the parent spec.
3. **Flag levels:** pincode and state are HARD; the typed city versus the pincode's place names is
   SOFT. Soft flags tag and alert the owner but never message the customer.
4. **Included:** admin alias editor, courier address-failure signal, one-time re-check of existing
   open orders.
5. Prepaid orders never get a customer warning and no `cancel-review` tag (the owner alert replaces it).

## 2. Data

Both tables and the new `order_mappings` columns are an OWNER-RUN migration (CRITICAL RULE 5: the
owner confirms the SQL and the target project; no agent applies it). The directory load is an
owner-run script.

- `pincode_directory(pincode text, office_name text, district text, state_code text, state_name text)`
  loaded once from India Post's open "All India Pincode Directory" (data.gov.in) CSV by
  `backend/scripts/load_pincode_directory.py` (idempotent: truncate-and-reload inside one
  transaction, batched inserts). Index on `pincode`. About 155k rows. `state_code` is the Shopify
  province code via `INDIA_STATE_CODES`; rows whose state cannot be mapped are skipped and counted
  in the script output.
- `pincode_aliases(id, scope text 'pincode'|'district', key text, accepted_name text, created_at)`
  with a unique `(scope, key, accepted_name)`. Admin-edited.
- `order_mappings` gains: `pincode_status text` (`ok|invalid|state_mismatch|city_mismatch`),
  `pincode_checked_at timestamptz`, `pincode_alerted_at timestamptz`,
  `pincode_warn_due_at timestamptz`, `pincode_warn_sent_at timestamptz`,
  `pincode_review_at timestamptz`, `pincode_warn_skip_reason text`, plus a partial index on
  `pincode_warn_due_at` for unsent warnings and one on `pincode_checked_at IS NULL`.
- No precomputed accepted-names table: names for one pincode are derived at check time from its few
  directory rows plus aliases (YAGNI).
- Retention/erasure: `pincode_*` columns hold no personal data beyond status and timestamps; the
  existing order-mapping erasure path is unchanged.

## 3. Checker (pure functions, `core/pincode_check.py`)

`check_pincode(address, rows, aliases) -> PincodeResult(status, expected_state, expected_place)`:

- `invalid`: pincode is not exactly 6 ASCII digits starting 1-9, or no directory rows exist.
- `state_mismatch`: the address state (via `province_code_for`) differs from every row's `state_code`.
- `city_mismatch`: the normalised address city is not in the accepted-names set. The set is: district,
  every office name (lowercased; strip "urban", "rural", "city", "h.o", "s.o", "b.o" and similar),
  the `city_match` alias table, and matching `pincode_aliases` (scope pincode or district).
- `ok` otherwise.
- First failing rule wins in the order invalid, state, city. `HARD = {invalid, state_mismatch}`,
  `SOFT = {city_mismatch}`.
- A directory port `PincodeDirectory` (Protocol: `rows_for(pincode)`, `aliases_for(pincode, district)`,
  admin `add_alias`/`list_aliases`/`delete_alias`) with Postgres and in-memory implementations behind
  the `IngestStore` pattern; `core` depends on the Protocol only.

## 4. Gate (`core/address_gate.pincode_gate`)

Replaces the Plan 3 no-op body. Returns `("pincode",)` for HARD results only (an
`AddressProblem` the existing flow already understands), and `()` for ok and SOFT. Both existing
call sites keep their signatures:

- Chat change (`address_flow.evaluate_address_change`/`commit_pending_address`): a HARD failure is
  refused with the existing problem reply; a SOFT mismatch is allowed (only the customer knows their city).
- "Address is Correct" tap (`order_actions._handle_address_ok`): on a HARD result on the live address,
  the bot replies the parent spec 8.3 step 2 text ("Pincode X belongs to Y, but your address says Z,
  please send the correct address") with a **My address is correct** button instead of the generic
  problem line; no tag `address-confirmed` is added. A SOFT result still confirms (tag added) because
  the owner is already alerted.

After a successful `orderUpdate` the flow re-runs the check, re-syncs the order's pincode tags
(section 5) and the stored status, and clears a pending warning if the result is `ok`.

## 5. Flagging, tags and the owner alert (`jobs/pincode_check.py`)

- **Triggers:** (a) best-effort inline right after the order push is sent (same place Plan 3 schedules
  the address prompt); (b) a sweep step in the 5-minute `outbox_drain`, run in its own try/except like
  the address-prompt sweep, over `order_mappings` with `pincode_checked_at IS NULL`; (c) the one-time
  backfill (section 9). The sweep re-fetches the order from Shopify; skip if cancelled or dispatched.
  Per-row catch-all so one bad row cannot block the sweep.
- **Tags:** HARD `invalid` -> `pincode-invalid`; `state_mismatch` -> `pincode-mismatch`; SOFT
  `city_mismatch` -> `pincode-mismatch`. A later `ok` removes both (needs `tagsRemove` on the Shopify
  client; the existing client has `tagsAdd` only).
- **Owner alert:** once per order (claimed by `pincode_alerted_at`), via `send_owner_text` to the
  configured `owner_alert_number` (an unset number degrades silently, like case alerts). Text: order
  name, reason (invalid / state / city), the pincode and the expected state or place. It never contains
  the customer's street, name or phone.
- **Warning schedule:** a HARD flag on a COD order sets `pincode_warn_due_at = template 8 sent time + 2h`
  (a missing template 8 time falls back to checked_at + 2h). SOFT flags and prepaid orders set nothing.

## 6. Template 9 (`v2_pincode_warning`)

- Params: `customer_name, order_id, pincode, city_name` (`pincode_warning_params` in
  `channels/v2_templates.py`); Meta status: approved in English and Hindi per the owner's screenshot.
- A due-warning sweep in the same drain (after the check sweep) enqueues the template through the
  outbox with dedupe key `pincode_warning:{gid}` (kind prefix added to the drain's dedupe-prefix list;
  the Plan 3 `_gid_from_dedupe_key` gap is the precedent). Exactly once per order.
- Before enqueueing, re-fetch the order and skip with a recorded reason if: cancelled, dispatched, the
  order is no longer COD, the address now passes, or `pincode_review_at` is set. The language is the
  customer's stored choice, English if none. Every send honours send_mode / allowlist like all outbox rows.
- Quick-reply tap **My Address is Correct** and the section 4 button share one payload
  `order:pincode:review:{gid}`: after the usual ownership check (`resolve_by_gid`) and a cancelled
  refusal, it adds tag `pincode-review`, sets `pincode_review_at` (stops the warning), keeps
  `pincode-mismatch`/`pincode-invalid`, audits `pincode_review`, and replies a thank-you. Idempotent on
  a re-tap (tag check). The tap itself changes nothing else about the order.

## 7. Courier address-failure signal

In `jobs/tracking_sweep.py`, when a fulfillment moves to a failed/RTO state and
`rto_reason(last_scan_text)` is the address reason, tag the order `address-failed` and send the owner
one alert (claimed once per order via a new `address_failed_alerted_at` column on `order_mappings`).
No customer message and no other action; the existing `v2_rto` template flow is untouched.

## 8. Admin alias editor

An admin screen (reusing admin auth, `admin/router.py` and the static panel) to list, add and delete
rows of `pincode_aliases` (scope pincode or district, key, accepted name), with input validation
(6-digit pincode for scope pincode; length caps; no control characters). A false city flag is fixed once
by adding the alias; the next check passes. No other admin change.

## 9. One-time re-check of existing open orders

`backend/scripts/backfill_pincode_check.py` (owner-run, read-only toward Shopify except tags): selects
open, undispatched, non-cancelled `order_mappings` with `pincode_checked_at IS NULL`, applies the
section 5 logic with a rate limit, and prints counts per status. Alerts for backfilled orders are
batched into one owner summary message, not one per order.

## 10. Safety

- The LLM is not involved anywhere in this plan. No mutation without a deterministic path: tags
  (`pincode-*`, `address-failed`) are system jobs; the customer tap only adds `pincode-review`.
- Nothing is cancelled. Every step re-fetches the order from Shopify and stops if it is cancelled,
  dispatched, or now passes. Ownership check before any customer-visible reply.
- No customer address, phone or message text in logs or in the owner alert (pincode and order name only).
- Migrations and the directory load are owner-run, never applied by an agent without explicit confirmation.

## 11. Testing

- Unit: checker (pass; invalid length/leading zero/unknown; wrong state; wrong city; alias by pincode and
  by district; post-office name pass; suffix stripping), tag sync, warning-due rules per payment type.
- Store: both implementations of the directory/alias port; Postgres tests skip without `TEST_DATABASE_URL`.
- Jobs: check sweep (catch-all per row, cancelled/dispatched skip, alert once, soft vs hard), warning sweep
  (due, not due, skip reasons, exactly-once, outbox dedupe prefix), backfill script summary.
- Core: gate integration at both call sites (HARD refused, SOFT allowed, tap with button, review tap
  idempotent and ownership-checked).
- End-to-end: new COD order with wrong state -> tag + owner alert + template 9 at +2h; customer fixes via
  chat -> tags clear, no template; prepaid wrong state -> tag + alert only; soft city -> tag + alert, no
  customer message; review tap stops the warning; courier address failure -> `address-failed` + alert once.

## 12. Go-live checklist (owner actions, not automated)

1. Download the India Post pincode CSV; confirm and apply the migration (tables + `order_mappings`
   columns) to the production project; run `load_pincode_directory.py`.
2. Confirm `owner_alert_number` is set in the admin controls so alerts reach WhatsApp.
3. Deploy; watch the first `outbox_drain` runs for the new result keys.
4. Run the backfill once; review the flagged orders and add aliases for false city flags.
5. No `git push` until the owner approves.

## 13. Out of scope (deferred)

COD auto-cancel and template 10 (`v2_cancelled`); `cancel-review` for prepaid; an admin manual-resend
entry for `v2_pincode_warning`; promoting the soft city rule to customer-facing; Gujarati.
