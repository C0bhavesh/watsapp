# Tracking status sweep: In Your City + RTO messages (Plan 2 of 4)

Date: 2026-12-18. Owner-directed (Bhavesh, sole decision-maker). Parent spec:
`2026-12-15-lifecycle-templates-redesign-design.md` (sections 5 and 6). Plan 1 (v2 templates, language
switch, typed cancel) is merged to `main`.

## 1. Goal

Send the customer **In Your City** and **RTO** messages, and make every proactive shipping message
(out for delivery, delayed, in city, RTO) fire from one **current status** per fulfillment, kept fresh
by two writers: an hourly ad2ship sweep and the Shopify `fulfillments/update` webhook.

Neither ad2ship nor Shopify signals a tracking change, so polling is unavoidable for in-city and RTO.

## 2. Decisions (owner, 2026-12-18)

- No new on/off switch. The `proactive_shipping` control is **removed**; out for delivery and delayed
  go live with in-city and RTO. `send_mode` (kill switch), the allowlist, the stale guard and
  `delayed_transit_days` stay.
- One merged hourly sweep (replaces `run_proactive_shipping`), not a second job.
- Current status is shown in the admin chat panel.
- Expected volume: 100 to 500 parcels in flight.

## 3. Status model

- The attribute is the existing `fulfillments.shipment_status` (text). **No schema change, no
  migration.** One new value: `in_city`.
- Forward-only ladder: `in_transit` < `in_city` < `out_for_delivery` (`attempted_delivery` ranks equal)
  < terminal (`delivered`, `rto`, `failure`, `cancelled`). `set_fulfillment_shipment_status` rejects a
  move to a lower rank (today only terminal states are protected). Tracking snapshot columns
  (`tracking_city`, `tracking_last_scan`, `tracking_checked_at`, ...) keep their COALESCE behaviour.
- `in_city` is derived, not an ad2ship value: status is in transit AND the scan city matches the order's
  shipping-address city (section 6).
- "Delayed" stays a condition (in transit, no courier scan for N days), not a status.

## 4. Transition to message

A single function, `apply_tracking_status(c, fulfillment, new_status, scan_on)` in `core/`:

1. Records the status (forward-only) and tracking snapshot.
2. If the fulfillment **first reached** `in_city`, `out_for_delivery` or `rto`, and the trigger is
   **fresh** (section 5), enqueues that message through the existing outbox
   (`_enqueue_and_send_fulfillment_notification`), dedupe key `{kind}:{fulfillment_gid}`. The outbox
   UNIQUE(dedupe_key) makes concurrent writers safe: a race can never double-send.

New notify-guard kinds: `KIND_IN_CITY`, `KIND_RTO`. The `PROACTIVE_KINDS` suppression on the removed
switch (`PROACTIVE_OFF_SUPPRESS_CODE`, drain check) is deleted. The stale guard keeps running for all
four kinds: in-city is stale once the status is at or beyond `out_for_delivery`; every proactive kind is
stale for a cancelled order.

## 5. Freshness guard (today or yesterday, IST)

A message is sent only if the courier scan that triggered it is dated today or yesterday in IST (ad2ship
gives a date, not a time, so this is "within about 48 hours"). Otherwise the status
is recorded silently. This stops a first-run flood (parcels already in-city/out for delivery/returned
for days or weeks) and stops a stale burst after any sweep outage.

- Sweep path: age of `last_scan_on` / last-scan date from ad2ship. A missing date counts as not fresh
  for in-city and RTO, fresh for out for delivery from a webhook.
- Webhook path: the event is live, treated as fresh.

## 6. Writers

### 6.1 Hourly sweep (`jobs/tracking_sweep.py`, replaces `jobs/proactive_shipping.py`)

- Candidates: shipped, tracking number present, order not cancelled, shipped within 15 days, status not
  terminal, no pending delivery confirmation, last checked more than 50 minutes ago; oldest-checked
  first. The old `out_for_delivery` / `attempted_delivery` exclusion is removed so an
  out-for-delivery parcel is still watched for delivered/RTO.
- Fetch via `shopify/ad2ship.fetch_tracking` with bounded concurrency (8) and a 120 s run budget; rows
  not reached roll into the next hour. One row failing never aborts the run; logs carry gids and
  exception type names only.
- Derive status: ad2ship `rto*` to `rto`; `delivered` is left to the delivery-confirm flow (unchanged);
  `out_for_delivery`; in transit with city match to `in_city`; else `in_transit`. Delayed check
  (`is_delayed_in_transit`) sends `KIND_DELAYED` as today.
- City match (`core/city_match.py`, pure): lowercase, trim, collapse spaces, strip hub words ("hub",
  "gateway", "dc", ...), alias table (Bengaluru/Bangalore, Gurugram/Gurgaon, Mumbai/Bombay,
  Vadodara/Baroda, Kolkata/Calcutta, Chennai/Madras, Puducherry/Pondicherry,
  Thiruvananthapuram/Trivandrum, Mysuru/Mysore, Prayagraj/Allahabad). No match: no in-city message
  (never sent wrongly).
- Scheduled by a GitHub Actions hourly cron (same pattern as `cron-reminders.yml`), calling the existing
  `/internal/jobs/` endpoint with the job secret. Job key `tracking_sweep` registered in
  `jobs/router.py`; `proactive_shipping` key removed.

### 6.2 Shopify webhook (instant)

`channels/shopify_webhook.py` `fulfillments/update`: raw `shipment_status == out_for_delivery` calls
`apply_tracking_status` (no switch check). Shopify `delivered` keeps the existing 2-hour parked ad2ship
confirmation (Shopify reports some RTOs as delivered). Shopify cannot signal in-city or RTO.

### 6.3 Delivery-confirm sweep

When it resolves a parked row as RTO it also calls `apply_tracking_status(..., "rto", ...)`, so a parcel
Shopify called delivered still produces the RTO message, once (shared dedupe key).

## 7. Messages

- `v2_in_city`: params `customer_name, order_id, city_name, delivery_date`; button "Track Your Order"
  (URL, AWB suffix). `delivery_date` from ad2ship expected date, else "very soon" (Hindi equivalent).
- `v2_rto`: params `customer_name, order_id, rto_reason`; no button. `core/rto_reason.py` (pure) maps the
  last-scan text to: not available / refused / address not found / could not reach you; anything else
  "the courier could not complete the delivery". English and Hindi.
- Builders `in_city_params`, `rto_params` added to `channels/v2_templates.py`; language from the stored
  customer language (Plan 1). In-city needs an AWB for its button; with no AWB it is skipped and logged
  (no v1 template exists to fall back to). RTO has no button, so it never needs an AWB.
- All 22 Meta templates are reported Active by the owner; verify `v2_in_city` and `v2_rto` structure
  against the parent spec section 8a after deploy.

## 8. Admin chat panel

`order-detail` card (`admin/static/chats.js`, "Fulfillment Details"): rename the existing "Status" row
(it is `financial_status`) to **Payment status**; add **Tracking status** (Dispatched, In transit, In
your city, Out for delivery, Delivered, Returned (RTO)) and **Last checked** (relative time) per
fulfillment. The order payload in `admin/router.py` gains the fulfillment `shipment_status` and
`tracking_checked_at`. Read-only.

## 9. Safety and rules

- Nothing here mutates Shopify; the LLM triggers nothing (CRITICAL RULE 2).
- Ownership: messages go only to the order's mapped phone (as `_notify` does today).
- No secrets added; no schema or migration; no Vercel config change. The GitHub Actions cron file is a
  repo change, confirmed with the owner before push.
- Forward compatibility: address change and pincode flows (Plans 3 and 4) attach as separate jobs.

## 10. Testing

- Unit: status ladder (forward-only, equal ranks), city normaliser and aliases (including non-matches),
  RTO reason mapper (en/hi, unknown), freshness guard (47 h, 49 h, missing date), derive-status table.
- Integration (in-memory store, fake ad2ship): first reach of each status sends once; repeat sweeps send
  nothing; webhook and sweep racing send once; stale guard (in-city after OFD) drops; cancelled order
  drops; `send_mode` off keeps the row queued; first-run old parcels record silently; concurrency and
  budget leave the remainder for the next run; one failing row does not stop the run.
- Delivery-confirm RTO enqueues the RTO message once.
- Admin payload and `chats.js` render test for the new rows.
- Regression: removing `proactive_shipping` leaves no references (`controls.py`, drain, webhook,
  router, tests, admin UI).

## 11. Owner gates after merge

1. Approve `git push` (Vercel auto-deploys from `main`) and the new GitHub Actions workflow.
2. Add the workflow's secret/URL variables as `cron-reminders.yml` does.
3. Live check on an allowlisted number: in-city, RTO, out for delivery.
4. Remove the stale pg_cron `proactive-shipping` job if one was ever created.

## 12. Out of scope

Address confirmation/change (Plan 3), pincode checks with 2-hour warning and 12-hour auto-cancel
(Plan 4), a server-side signal from ad2ship (none exists), any new admin control.
