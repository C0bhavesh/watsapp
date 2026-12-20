# Plans 3 and 4 Handoff (address confirmation + pincode verification)

Written 2026-12-20 at the owner's request so these can start in a fresh chat. NOT STARTED. Nothing
has been built, branched, or decided beyond what is listed under "Already decided".

## Start here
1. Read `docs/FR/_pipeline_status.md` (Tier 1) and `docs/memory/error_learnings.md`.
2. Read the parent spec `docs/superpowers/specs/2026-12-15-lifecycle-templates-redesign-design.md`.
   It ALREADY designs both plans; do not redesign from scratch:
   - **Plan 3 = section 4** Address confirmation and change: template 8 "Confirm Delivery Address"
     (4.1), "Address is Correct" tap adds tag `address-confirmed` (4.2), free-text new address ->
     LLM extracts, deterministic validation, read-back with a "Yes, update address" button, only that
     tap runs `orderUpdate` and adds tag `address-updated` (4.3).
   - **Plan 4 = section 8** Pincode verification: India Post pincode directory table, per-pincode
     accepted-names set, admin-editable aliases (8.1); check on every new order and on every chat
     address update (8.2); tags `pincode-invalid` / `pincode-mismatch`; flow with template 9 after
     2 h (COD) and COD auto-cancel with template 10 after a further 12 h (8.3).
   - Meta templates 8, 9, 10 are in section 8a ("as submitted by owner"); their approval status was
     not checked.
3. Per CLAUDE.md run `superpowers:brainstorming` first, then writing-plans. Build only through the
   `developer` agent.

## Where the code stands (end of Plan 2, 2026-12-20)
- Plan 2 (tracking status sweep) is LIVE on `main` (`6e8e6bf`): hourly `tracking_sweep` GitHub cron
  at `:20`, v2_in_city / v2_rto approved in Meta, Vercel function timeout 300 s set in the dashboard.
  Check the first scheduled run is green in GitHub Actions if it was not already.
- There is NO address or pincode validation in the code today. The only pincode data stored is the
  customer's own `customers.postal_code`, copied from Shopify. No pincode directory table exists.
- `city_match.py` is a 10-entry alias table plus exact match (used only for "In Your City"). It is not
  a pincode check and should not be stretched into one.
- `rto_reason.py` already maps courier text like "incorrect/incomplete address" to an RTO reason.
- Production `send_mode` is `live`, allowlist empty. Any new customer-facing send goes through the
  outbox (send_mode / allowlist / stale guard).

## Already decided (owner, 2026-12-20)
- Every parcel ships from Surat, Gujarat (`ORIGIN_CITY` in `app/core/tracking_status.py`).
- A full pincode directory was NOT added for the "In Your City" check because ad2ship returns no
  pincode or state. That reasoning does not apply to Plan 4: the spec's pincode check compares the
  customer's own typed address (pincode vs city vs state), which needs no ad2ship data.
- The owner asked how to decide a customer's address is wrong and whether to send a "wrong address"
  template. The answer lives in the spec: section 8.2 is the check (valid 6 digits, exists in the
  directory, city in the accepted-names set, state matches). A second, complementary signal worth
  weighing in brainstorming: a courier failure/RTO with an address reason (ad2ship text), which is
  the most reliable but only fires after a delivery attempt.

## Open questions to settle in brainstorming (route per CLAUDE.md rule 8)
- Should Plan 3 and Plan 4 be built together or Plan 3 first? (The spec flows chain them: a flagged
  order still gets template 8, then 9, then 10.)
- Data source and freshness for the pincode directory (data.gov.in file), and who maintains the
  admin alias list. The directory load needs a DB migration, which needs the owner's explicit
  confirmation before applying (CRITICAL RULE 5).
- Whether to add the courier address-failure signal as an extra trigger, and what the customer
  reply does (the spec's answer is the section 4.3 flow: read-back + button, `orderUpdate` only on tap).
- Prepaid vs COD handling follows spec 8.3 (no warning and no auto-cancel for prepaid, tag
  `cancel-review` instead); confirm still correct.
- Limit to remember: matching city names to pincode areas is noisy (postal area names differ from
  the city people type), so the accepted-names set and the admin alias editor are what keep false
  alarms down; plan test data from real orders.

## Safety rules that apply (do not relax)
- The LLM never triggers a mutation: only the deterministic button tap runs `orderUpdate` or
  `orderCancel`; re-fetch the order from Shopify before every step; ownership check before revealing
  anything.
- No push without the owner's explicit approval; no deploy-config or migration changes without
  confirmation; no secrets in code or logs.
