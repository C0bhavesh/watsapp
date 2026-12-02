# Monitoring and Owner Alerts — Design

Date: 2026-12-01. Status: design approved by owner (Bhavesh), spec awaiting review.
Scope: sub-project E of the "bigger changes" list. Sub-projects A (reply-first webhook), B (Fluid
compute), C (cheap classifier), D (reply cache) and F (proactive messages) are separate cycles.

## Problem

Production failures are found by accident. On 2026-12-01 a Supabase connection-cap burst
(`EMAXCONNSESSION`, 264 events in 30 minutes) failed Shopify/WhatsApp webhooks, and 157 outbound
messages have sat in `processing` since August, with nobody told. Vercel keeps logs only briefly, and
the existing handoff alert has never fired because `owner_alert_number` is empty.

## Goals

- The owner gets a WhatsApp message on their phone within about 10 minutes of any of four problem
  classes (below), without checking logs.
- No new paid service and no new secret outside the existing config store.
- Alerts never spam: one per problem type per hour, plus an all-clear.

## Non-goals (YAGNI)

Health dashboard page, Sentry or any third-party APM, email alerts, auto-remediation, cleaning up
the 157 legacy stuck rows (separate decision).

## Alert triggers (owner-selected: all four)

| Rule key | Fires when | Source |
|---|---|---|
| `webhook_db_errors` | 3 or more `webhook_5xx` or `db_error` events in 10 min | `health_events` |
| `outbound_stuck` | any `outbound_messages` row in `queued`/`processing` for over 15 min, created after monitoring go-live; or 5 or more delivery failures in 30 min | `outbound_messages` |
| `turn_degraded` | 3 or more `turn_timeout`, `turn_fallback` or `slow_turn` (over 20 s) events in 15 min | `health_events` |

Deviation from the first draft: `llm_error` is NOT recorded in v1. Provider errors are caught inside
seven separate agent modules that have no container handle, and the only central hook (the
provider adapter) cannot import `app.deps` without breaking layering. An LLM outage still surfaces
as `slow_turn` / `turn_timeout` / `turn_fallback`. A precise `llm_error` can be added later by
threading the container into `AgentContext`.
| `job_not_running` | no `succeeded` run of `delivery-confirm-sweep` in 30 min | `cron.job_run_details` |

Thresholds are named constants in one module, not config-store keys (no admin UI in v1).

"Monitoring go-live" is the `created_at` of an `alert_state` row with `rule_key = '_golive'`, which
the checker inserts on its very first run (idempotent). `outbound_stuck` ignores rows created before it.

## Architecture

The app records problems; a checker job reads them and alerts. Ports and adapters, per
`fastapi-layering.md`.

1. **`health_events` table** (`id`, `kind`, `severity`, `detail` short text, no PII/message
   bodies/phone numbers, `created_at`; index on `(kind, created_at)`). A small
   `HealthEventStore` port in `app/store/` with Postgres and in-memory implementations.
2. **Event recording** (`app/core/health.py`): `record_event(c, kind, detail)` is best-effort and
   never raises. If the DB write fails (the DB being the problem), the event is held in a bounded
   in-process buffer and flushed on the next successful write in that instance. Called from:
   webhook failure paths (`channels/whatsapp.py`, `channels/shopify_webhook.py`), DB-acquire errors
   (classified from the exception type in one webhook middleware), `run_turn` (timeout, fallback,
   slow turn).
3. **Checker job** `health_check`, registered in the existing `/internal/jobs/{name}` router
   (`app/jobs/router.py`, protected by `CRON_SECRET`, constant-time compare). Scheduled every 5
   minutes by Supabase `pg_cron` + `pg_net`, same pattern as the live `delivery-confirm-sweep`
   (jobid 1). It evaluates the four rules and returns a JSON summary.
4. **`alert_state` table** (`rule_key` PK, `state` ok|firing, `last_alerted_at`,
   `last_changed_at`). Alert when a rule goes ok to firing; remind at most hourly while firing.
   `last_alerted_at` is never cleared on re-entering firing, so a rule that flaps cannot bypass the
   1-hour cooldown (at most 2 messages per rule per hour). The all-clear is held until the cooldown
   since the last alert has passed; if the owner was never alerted (every send failed) a resolve is
   silent. State transitions use conditional UPDATEs so two overlapping checker runs cannot
   double-alert. The cooldown cutoff is computed in Python and passed as a timestamp parameter
   (an `$2 - $3::interval` expression fails to prepare on Postgres).
5. **Alert sender**: new `send_ops_alert(...)` in `app/channels/whatsapp_sender.py` using an
   approved utility template (below) with one variable, to `owner_alert_number` from AdminControls.
   Ops alerts are sent regardless of `send_mode` (owner-only, not a customer message). Empty
   `owner_alert_number` degrades to a WARNING log plus a persisted `alert_state` row (never crash).
6. **Total-outage cover (outside our code):** a free external uptime monitor (e.g. UptimeRobot,
   email) pings `GET /warmup`. `/warmup` returns 503 `{"ok": false, "db": "down"}` when its
   `SELECT 1` fails or exceeds 3 s, so a total database outage is detected too (set the monitor to
   alert on status code). Our checker cannot run if Vercel or the database is fully down; this
   covers that gap. Known limits: nothing alerts if the `health-check` pg_cron entry itself stops
   or `CRON_SECRET` rotates (403s), and `job_not_running` only proves pg_cron fired, not that the
   endpoint returned 2xx. Owner sets up the monitor; no code.
7. **Swallowed failures:** handlers that deliberately catch errors and still ack 200 (WhatsApp
   status/image/button paths, Shopify mirror/notify paths) record a `webhook_5xx`/`db_error` event
   with a FIXED site-name detail inside the except block.

## WhatsApp template (owner submits to Meta)

- Name `ops_alert`, category UTILITY, language `en`.
- Body: `Thetavas bot alert: {{1}}. Please check the system when you can.`
  (Meta rejects bodies that start or end with a variable, hence the surrounding text.)
- Sample for review: `Webhook errors: 5 failures in the last 10 minutes`.
- Alert text `{{1}}` is a short fixed-vocabulary string built from the rule key and a count; no
  customer data. Single line, no newlines or tabs (Meta variable rule).

## Data flow

event happens → `record_event` → `health_events` row. Every 5 min: pg_cron → `GET
/internal/jobs/health_check` → evaluate rules against `health_events`, `outbound_messages`,
`cron.job_run_details` → compare with `alert_state` → send template alert and/or all-clear → update
`alert_state`.

## Error handling

- `record_event` swallows all errors; buffer bounded (e.g. 50 events), oldest dropped.
- Checker wraps each rule independently: one failing rule logs and does not block the others.
- A failed alert send leaves the rule `firing` without advancing `last_alerted_at`, so the next run
  retries.
- Retention: the checker deletes `health_events` older than 14 days each run.
- `cron.job_run_details` read may be unavailable to the app role; `job_not_running` then
  reports `unknown` (logged, no alert) rather than false-alerting. Verify access during
  implementation; if blocked, expose via a SECURITY DEFINER function (owner approves the migration).

## Security

- Job endpoint reuses the existing `CRON_SECRET` check; no new secret.
- `health_events.detail` must never contain tokens, phone numbers, message text or order data; a
  test asserts the detail builder rejects/strips them.
- New tables get RLS enabled (deny-all; the server uses a privileged role), unlike
  `pending_delivery_confirmations` which is currently RLS-off.
- Schema changes are owner-run migrations; nothing is applied without explicit owner approval.

## Testing

- Unit: each rule's boundary (just below/at threshold, window edges); `alert_state` transitions
  incl. cooldown and all-clear; `record_event` never raises and buffers/flushes; detail sanitizer.
- Concurrency: two checker runs cannot double-alert (conditional UPDATE).
- Sender: template payload shape and redaction using a mocked HTTP client.
- Postgres integration tests follow the existing `TEST_DATABASE_URL`-gated pattern.

## Owner actions required (not code)

1. Set `owner_alert_number` to `+919925491610` in the admin panel.
2. Submit the `ops_alert` template to Meta and wait for approval.
3. Approve the schema migration (two tables, RLS) when presented.
4. Create the external uptime monitor on `/warmup` after that endpoint is deployed.

## Dependencies / ordering

- The timing-log and `/warmup` work (latency quick wins, in progress) lands first; `slow_turn`
  reuses its timing helper and the uptime monitor needs `/warmup`.
- The `pg_cron` schedule for `health_check` is created only after the endpoint is deployed.
