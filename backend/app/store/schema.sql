-- Level 4 data model (architecture-plan v1.1). Idempotent.
CREATE TABLE IF NOT EXISTS app_config (
    key         text PRIMARY KEY,
    value       text NOT NULL,
    updated_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS order_mappings (
    order_gid                  text PRIMARY KEY,
    order_name                 text NOT NULL,
    order_number_int           bigint,
    phone_e164                 text,
    customer_name              text,
    email                      text,
    language                   text NOT NULL DEFAULT 'en',
    financial_status_at_create text,          -- creation-time SNAPSHOT, never authoritative
    is_cod                     boolean NOT NULL DEFAULT false,
    status                     text NOT NULL DEFAULT 'pending',
    store_id                   text NOT NULL DEFAULT 'thetavas',
    template_sent_at           timestamptz,
    responded_at               timestamptz,
    created_at                 timestamptz NOT NULL DEFAULT now(),
    updated_at                 timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_order_mappings_phone ON order_mappings (phone_e164);
CREATE INDEX IF NOT EXISTS idx_order_mappings_name  ON order_mappings (order_name);
-- Supports the Q17 reminder sweep's WHERE status = 'template_sent' AND updated_at BETWEEN ...
-- filter (find_stale_template_sent). Additive + idempotent (CREATE INDEX IF NOT EXISTS), so it
-- needs no live ALTER — it is applied the same way every other index here is.
CREATE INDEX IF NOT EXISTS idx_order_mappings_status_updated ON order_mappings (status, updated_at);

CREATE TABLE IF NOT EXISTS outbound_messages (
    id              bigserial PRIMARY KEY,
    dedupe_key      text NOT NULL UNIQUE,
    state           text NOT NULL DEFAULT 'queued',  -- queued|processing|sent|suppressed|failed|undeliverable
    kind            text NOT NULL,
    phone_e164      text NOT NULL,
    payload_json    text NOT NULL,
    template_wamid  text,
    delivery_status text,
    attempts        int NOT NULL DEFAULT 0,
    last_error_code text,
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_outbound_state ON outbound_messages (state, created_at);
-- Partial index mirroring idx_messages_wamid: the delivery-status webhook lookup is
-- WHERE template_wamid = $1, and only sent template rows carry one (queued/unsent rows are NULL).
CREATE INDEX IF NOT EXISTS idx_outbound_template_wamid ON outbound_messages (template_wamid) WHERE template_wamid IS NOT NULL;
-- Count of delivery-failure retry attempts spent on a sent template row (delivery-failure
-- auto-retry). record_outbound_retry increments it; the resend cap is checked against it.
-- Additive + idempotent (mirrors the messages delivery_status/wamid ALTERs below), so it can be
-- applied to a live table without a rewrite. NOTE: this is an OWNER-RUN manual migration -- nothing
-- in the app executes schema.sql automatically; documented here as the source-of-truth DDL.
ALTER TABLE outbound_messages ADD COLUMN IF NOT EXISTS retry_count int NOT NULL DEFAULT 0;

CREATE TABLE IF NOT EXISTS processed_webhooks (
    webhook_id  text NOT NULL,
    topic       text NOT NULL,
    received_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (webhook_id, topic)
);
CREATE INDEX IF NOT EXISTS idx_processed_webhooks_received ON processed_webhooks (received_at);

CREATE TABLE IF NOT EXISTS processed_messages (
    message_id  text PRIMARY KEY,
    received_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS pending_actions (
    id          bigserial PRIMARY KEY,
    wa_id       text NOT NULL,
    order_gid   text NOT NULL,
    action      text NOT NULL,
    expires_at  timestamptz NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS order_actions (
    id               bigserial PRIMARY KEY,
    order_gid        text NOT NULL,
    action           text NOT NULL,
    actor_wa_id      text,
    source_wamid     text,
    result           text NOT NULL,
    user_errors_json text,
    created_at       timestamptz NOT NULL DEFAULT now()
);

-- Atomic single-edit claim for the pre-dispatch size change (double-tap race, security Medium #1;
-- owner-approved 2026-12-12). order_actions stores ONE row per step (a `started` row, then a
-- separate `ok`/`error` row), so this partial unique index covers ONLY result='started': it lets
-- exactly one `started` row exist per order_gid for the size-change action, so two concurrent
-- Confirm taps cannot both begin an edit (IngestStore.claim_size_edit relies on it via
-- INSERT ... ON CONFLICT DO NOTHING). That also means ONE automatic size-edit attempt per order,
-- ever -- a failed attempt hands the customer to the team by design, it is not retried.
-- NOTE: an OWNER-RUN manual migration (add_size_change_claim_index) -- nothing in the app executes
-- schema.sql automatically; it is applied to the scratch project and MUST be applied to production
-- BEFORE this code deploys. claim_size_edit fails closed (opens a case, no edit) if it is absent.
CREATE UNIQUE INDEX IF NOT EXISTS ux_order_actions_size_change_started
    ON order_actions (order_gid)
    WHERE action = 'size_change_requested' AND result = 'started';

CREATE TABLE IF NOT EXISTS conversations (
    id              bigserial PRIMARY KEY,
    user_id         text NOT NULL,
    running_summary text,
    paused_until    timestamptz,
    last_active_at  timestamptz NOT NULL DEFAULT now(),
    created_at      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_conversations_user ON conversations (user_id, last_active_at);

-- Tracks whether ONE AI handoff attempt has already been used in the current conversation
-- window (client decision, round 3 2026-08-06: one AI attempt, then immediate handoff on a
-- second request). Distinct from paused_until, which marks a human has already taken over.
ALTER TABLE conversations ADD COLUMN IF NOT EXISTS handoff_attempted_at timestamptz;

-- Admin "unread" tracking (2026-08-19): stamped to now() whenever the owner opens a thread in
-- the admin chat page (see ConversationStore.mark_read). DEFAULT now() is deliberate -- every
-- conversation that already exists at migration time starts "read as of now", so pre-existing
-- message history never floods the admin UI with unread badges the moment this ships. Only
-- customer messages arriving strictly after a thread's last_read_at ever count as unread
-- (see count_unread_messages).
ALTER TABLE conversations ADD COLUMN IF NOT EXISTS last_read_at timestamptz NOT NULL DEFAULT now();

-- Per-chat "No more AI" mute (owner decision 2026-12-13). While true, core/conversation.py's
-- inbound free-text path stays COMPLETELY SILENT to this customer -- no AI reply AND no case-open
-- holding ack. The inbound message is still stored and marks the thread unread. Deterministic /
-- system sends (order-confirmation push, proactive shipping updates, safe Confirm/Cancel &
-- size-change button taps) are unaffected -- none consult this flag. DELIBERATELY a dedicated
-- column, NOT paused_until: a normal manual reply resets paused_until and would silently
-- re-enable the AI, whereas this flag is cleared ONLY by the explicit "Resume AI" action.
-- NOTE: an OWNER-RUN manual migration (add_conversations_ai_muted) -- nothing in the app executes
-- this file (same convention as handoff_attempted_at / last_read_at above and the size-change
-- index below). Apply it to the DB BEFORE deploying this code: the thread-list and /activity
-- queries SELECT c.ai_muted and will error until the column exists. Additive + idempotent.
ALTER TABLE conversations ADD COLUMN IF NOT EXISTS ai_muted boolean NOT NULL DEFAULT false;

-- Enforces one conversation row per WhatsApp sender. Required so
-- PostgresConversationStore.get_or_create can use a single atomic
-- `INSERT ... ON CONFLICT (user_id) DO UPDATE` upsert instead of a SELECT-then-INSERT,
-- which would otherwise let two concurrent first-contact messages from the same sender
-- race and create two conversation rows. A unique index (not a named constraint) is used
-- because it is idempotent via IF NOT EXISTS, matching this file's existing index style,
-- and Postgres ON CONFLICT accepts any unique index on the target column(s).
CREATE UNIQUE INDEX IF NOT EXISTS ux_conversations_user_id ON conversations (user_id);

CREATE TABLE IF NOT EXISTS messages (
    id              bigserial PRIMARY KEY,
    conversation_id bigint NOT NULL REFERENCES conversations (id),
    role            text NOT NULL,
    content         text NOT NULL,
    created_at      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_messages_conv ON messages (conversation_id, created_at);

-- WhatsApp message id + per-message delivery/read state for AI-reply messages (delivery/read
-- receipts). wamid is captured after the outbound send returns (set_message_wamid);
-- delivery_status is advanced by Meta status webhooks, routed by wamid, through the ordering
-- guard in app.core.delivery_status. Additive + idempotent (mirrors the same pattern used for
-- conversations.handoff_attempted_at above), so no live migration is required.
ALTER TABLE messages ADD COLUMN IF NOT EXISTS wamid text;
ALTER TABLE messages ADD COLUMN IF NOT EXISTS delivery_status text;
-- Partial index: the status-webhook lookup is WHERE wamid = $1, and only AI-reply rows that were
-- actually sent carry a wamid (user-role and not-yet-sent rows are NULL), so index just those.
CREATE INDEX IF NOT EXISTS idx_messages_wamid ON messages (wamid) WHERE wamid IS NOT NULL;
-- Count of delivery-failure retry attempts spent on an AI-reply row (delivery-failure auto-retry;
-- the messages-table sibling of outbound_messages.retry_count above). record_message_retry
-- increments it; the resend cap is checked against it. Additive + idempotent (mirrors the wamid/
-- delivery_status ALTERs above), so it can be applied to a live table without a rewrite. NOTE: an
-- OWNER-RUN manual migration -- nothing in the app executes schema.sql automatically; documented
-- here as the source-of-truth DDL.
ALTER TABLE messages ADD COLUMN IF NOT EXISTS retry_count int NOT NULL DEFAULT 0;
-- Latest Meta delivery-failure error code captured from a 'failed' delivery status' errors[]
-- array (the messages-table sibling of outbound_messages.last_error_code, which already exists in
-- the CREATE TABLE above). apply_message_delivery_status writes it via COALESCE alongside the
-- guarded delivery_status update. Additive + idempotent (mirrors the wamid/delivery_status/
-- retry_count ALTERs above), so it can be applied to a live table without a rewrite. NOTE: an
-- OWNER-RUN manual migration -- nothing in the app executes schema.sql automatically; documented
-- here as the source-of-truth DDL.
ALTER TABLE messages ADD COLUMN IF NOT EXISTS last_error_code text;
-- Display-only marker distinguishing a manually-typed admin reply from an AI-generated one
-- (admin manual-reply feature). NULL means "AI" (every existing row, and every future
-- AI-generated row); 'admin' marks a row sent via the admin panel's message box. Deliberately
-- NOT part of `role` (which stays 'assistant' for both) -- `role` is load-bearing for
-- core/memory.py's AI context window and delivery_retry.py's role='assistant' filter, and this
-- column must never affect either. Additive + idempotent, so no live migration is required.
-- NOTE: an OWNER-RUN manual migration -- nothing in the app executes schema.sql automatically;
-- documented here as the source-of-truth DDL.
ALTER TABLE messages ADD COLUMN IF NOT EXISTS sender text;

-- Message arrival storage + burst batching (2026-12-02,
-- docs/superpowers/specs/2026-12-02-message-batching-design.md). A customer row stored at ARRIVAL
-- (ConversationStore.append_inbound) starts answered = false and is flipped to true by
-- mark_answered once a reply that considered it is persisted (or at once when the chat is paused).
-- Every other insert path (assistant replies, admin manual replies) writes answered = true
-- explicitly. The column DEFAULT is true ON PURPOSE (owner/controller decision 2026-12-02): every
-- existing row, and any customer row written by pre-batching code (between the migration and the
-- deploy, or after a rollback), counts as already answered and can never be answered twice; only
-- append_inbound writes answered = false, explicitly. Adding the column with a constant DEFAULT
-- fills existing rows with true, so NO backfill UPDATE is needed. NOTE: an OWNER-RUN manual
-- migration -- nothing in the app executes schema.sql automatically; documented here as the
-- source-of-truth DDL.
ALTER TABLE messages ADD COLUMN IF NOT EXISTS answered boolean NOT NULL DEFAULT true;
-- Partial index: the coordinator's unanswered_user_messages read is
-- WHERE conversation_id = $1 AND role = 'user' AND NOT answered, and almost every row is answered.
CREATE INDEX IF NOT EXISTS idx_messages_unanswered ON messages (conversation_id)
    WHERE role = 'user' AND NOT answered;
-- Per-conversation turn lease: exactly one webhook invocation (the "leader") answers a burst.
-- claim_turn is one atomic conditional UPDATE (free, or lease expired); release_turn clears it
-- only for the same owner. turn_owner is a random uuid4 hex, never PII.
ALTER TABLE conversations ADD COLUMN IF NOT EXISTS turn_owner text;
ALTER TABLE conversations ADD COLUMN IF NOT EXISTS turn_lease_until timestamptz;

CREATE TABLE IF NOT EXISTS knowledge_overrides (
    kind        text PRIMARY KEY,
    content     text NOT NULL,
    updated_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS customers (
    gid             text PRIMARY KEY,
    first_name      text,
    last_name       text,
    email           text,
    phone           text,
    address_line1   text,
    address_line2   text,
    city            text,
    state           text,
    postal_code     text,
    country         text,
    synced_at       timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_customers_phone ON customers (phone);
CREATE INDEX IF NOT EXISTS idx_customers_email ON customers (email);

CREATE TABLE IF NOT EXISTS orders (
    gid                    text PRIMARY KEY,
    name                   text NOT NULL,
    order_number           integer,
    customer_gid           text REFERENCES customers(gid) ON DELETE SET NULL,
    email                  text,
    phone                  text,
    shipping_phone         text,
    billing_phone          text,
    financial_status       text,
    fulfillment_status     text,
    cancelled_at           timestamptz,
    tags                   text[] NOT NULL DEFAULT '{}',
    payment_gateway_names  text[] NOT NULL DEFAULT '{}',
    total_amount           text,
    total_currency         text,
    total_outstanding      text,
    customer_locale        text,
    order_created_at       timestamptz,
    synced_at              timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_orders_phone ON orders (phone);
CREATE INDEX IF NOT EXISTS idx_orders_shipping_phone ON orders (shipping_phone);
CREATE INDEX IF NOT EXISTS idx_orders_billing_phone ON orders (billing_phone);
CREATE INDEX IF NOT EXISTS idx_orders_name ON orders (name);
CREATE INDEX IF NOT EXISTS idx_orders_customer_gid ON orders (customer_gid);

CREATE TABLE IF NOT EXISTS order_items (
    id              bigserial PRIMARY KEY,
    order_gid       text NOT NULL REFERENCES orders(gid) ON DELETE CASCADE,
    title           text NOT NULL,
    sku             text,
    quantity        integer NOT NULL,
    variant_title   text,
    price_amount    text,
    price_currency  text
);
CREATE INDEX IF NOT EXISTS idx_order_items_order_gid ON order_items (order_gid);
CREATE INDEX IF NOT EXISTS idx_order_items_sku ON order_items (sku);

-- Courier/tracking details Shopify sends after an order is fulfilled (FULFILLMENTS_CREATE /
-- FULFILLMENTS_UPDATE webhooks). One row per fulfillment; an order can have several (split
-- shipments), so this is a child table keyed by order_gid, mirroring order_items exactly
-- (FK to orders(gid) ON DELETE CASCADE, indexed by order_gid for the batched `= ANY` read).
-- Read-only Q&A enrichment: the order-tracking agent surfaces the tracking link when asked
-- (Q10). Additive + idempotent, applied the same way every other table here is.
CREATE TABLE IF NOT EXISTS fulfillments (
    gid                text PRIMARY KEY,
    order_gid          text NOT NULL REFERENCES orders(gid) ON DELETE CASCADE,
    status             text,
    tracking_company   text,
    tracking_number    text,
    tracking_url       text,
    created_at         timestamptz,
    -- Shopify's OWN last-modified stamp (distinct from updated_at below, which is when WE synced).
    -- The out-of-order-delivery guard: a replayed fulfillments/create (label made, tracking empty)
    -- arriving after a fulfillments/update (tracking populated) must not revert good tracking.
    -- NULL = unknown, always writable (backfill / payloads without the field).
    shopify_updated_at timestamptz,
    -- Shopify's OWN delivery timestamp (Admin GraphQL Fulfillment.deliveredAt): the date the
    -- shipment was actually delivered. NULL until delivered (the common case) AND for every
    -- webhook-pushed row -- the REST fulfillment webhook payload has no delivery-date field, so
    -- this is populated only via the live GraphQL read path (get_order_fulfillments / backfill).
    -- Capture-and-store only; no deletion/retention logic is wired to it (that is gated behind a
    -- pending client decision, Q18).
    delivered_at       timestamptz,
    updated_at         timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_fulfillments_order_gid ON fulfillments (order_gid);
-- Idempotent adds for any install that created the table before these columns existed (mirrors
-- the orders/customers updated_at ALTERs below).
ALTER TABLE fulfillments ADD COLUMN IF NOT EXISTS shopify_updated_at timestamptz;
ALTER TABLE fulfillments ADD COLUMN IF NOT EXISTS delivered_at timestamptz;

-- Shopify's own last-modified stamp for the mirrored resource (distinct from synced_at, which
-- is when WE wrote the row). Shopify does not guarantee webhook delivery order, so the mirror
-- upserts compare this value and refuse a write that is older than the stored one — otherwise a
-- late-arriving retry of an older orders/updated silently reverts fulfillment_status/cancelled_at
-- (permanently, for a terminal order with no further update coming). NULL = unknown, which is
-- always writable (backfill path / payloads without the field).
ALTER TABLE orders    ADD COLUMN IF NOT EXISTS updated_at timestamptz;
ALTER TABLE customers ADD COLUMN IF NOT EXISTS updated_at timestamptz;

-- The balance still unpaid on the order (Shopify REST `total_outstanding` / GraphQL
-- `totalOutstandingSet.shopMoney.amount`), a raw amount string in the order currency. BELOW
-- total_amount on a partial-COD order (an advance paid online, the rest due on delivery); the
-- out-for-delivery cash-ready line reads it (Order.cash_due_amount falls back to total_amount when
-- NULL, so pre-migration rows and fully-unpaid COD are unchanged). Additive + idempotent, so it
-- can be applied to a live table without a rewrite. NOTE: an OWNER-RUN manual migration
-- (add_order_total_outstanding) -- nothing in the app executes schema.sql automatically; it must be
-- applied to the DB BEFORE this code deploys (the mirror INSERT/SELECT now name the column).
ALTER TABLE orders    ADD COLUMN IF NOT EXISTS total_outstanding text;

-- Size-exchange requests (2026-08-20, exchange guide agent). App-owned state, no Shopify
-- counterpart. status is a fixed set matching the store's 4-step process message, advanced
-- by the admin panel -- no courier/QC integration exists to auto-advance it.
CREATE TABLE IF NOT EXISTS exchange_requests (
    id                  bigserial PRIMARY KEY,
    order_gid           text NOT NULL,
    order_name          text NOT NULL,
    phone_e164          text NOT NULL,
    requested_size      text NOT NULL,
    status              text NOT NULL DEFAULT 'requested',
    requested_at        timestamptz NOT NULL DEFAULT now(),
    return_tracking_url text,
    updated_at          timestamptz NOT NULL DEFAULT now()
);
-- Tracking link for the replacement item shipped back to the customer, mirroring
-- return_tracking_url (2026-08-21, admin panel replacement-tracking-url field).
ALTER TABLE exchange_requests ADD COLUMN IF NOT EXISTS replacement_tracking_url text;
CREATE INDEX IF NOT EXISTS idx_exchange_requests_order ON exchange_requests (order_gid);
CREATE INDEX IF NOT EXISTS idx_exchange_requests_phone ON exchange_requests (phone_e164);

-- Repeat-write guard (2026-08-20, Task 4 review fix; corrected 2026-08-20 final-review fix wave,
-- finding 3). app/agents/exchange.py already refuses to create a second exchange request for an
-- order that already has one, REGARDLESS of status -- this unique index is the DB-level backstop
-- against a race between two concurrent turns for the same order. Owner decision: a qc_failed
-- predecessor is TERMINAL for that order's bot-driven exchange flow -- it does NOT free up the
-- order for a fresh bot-created request; any further exchange on that order goes to a human. So
-- this index applies unconditionally (no WHERE clause) and must never allow two rows for the
-- same order_gid, qc_failed included -- matching the Python-level guard above exactly.
--
-- The DROP below is required, not decorative: Postgres matches "CREATE ... IF NOT EXISTS" by
-- INDEX NAME, not by definition. An earlier version of this file created a PARTIAL index under
-- this exact same name (WHERE status != 'qc_failed', the wrong policy this fix wave corrects) --
-- on any database where that version already ran, a bare "CREATE UNIQUE INDEX IF NOT EXISTS"
-- here would silently no-op and leave the stale partial index in place, so the corrected
-- constraint would never actually take effect despite this file reading as fixed.
DROP INDEX IF EXISTS ux_exchange_requests_active_order;
CREATE UNIQUE INDEX ux_exchange_requests_active_order
    ON exchange_requests (order_gid);

-- Inbound customer photos (product-lookup feature, 2026-08-24). Keyed by phone + WhatsApp
-- message id (wamid) -- deliberately NOT a foreign key into messages/conversations, so storing
-- the image never depends on when (or whether) the synthesized turn's own message row is
-- created; the admin thread view joins by phone at read time instead (see
-- IngestStore.find_inbound_images_by_phone). NOTE: an OWNER-RUN manual migration -- nothing in
-- the app executes schema.sql automatically; documented here as the source-of-truth DDL.
CREATE TABLE IF NOT EXISTS inbound_images (
    id          bigserial PRIMARY KEY,
    phone_e164  text NOT NULL,
    wamid       text NOT NULL,
    mime_type   text NOT NULL,
    bytes       bytea NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_inbound_images_phone ON inbound_images (phone_e164, created_at);
CREATE UNIQUE INDEX IF NOT EXISTS ux_inbound_images_wamid ON inbound_images (wamid);

-- Parked delivery-confirmations (RTO-aware delivery, 2026-08-29). A 'delivered' fulfillment
-- webhook records a row here (state='pending') INSTEAD of messaging the customer immediately;
-- a sweep job re-checks each at due_at and advances state (pending -> sent | rto | abandoned).
-- PRIMARY KEY (fulfillment_gid) makes "one parked confirmation per shipment" a DB invariant, so
-- record_pending_delivery_confirmation is an idempotent ON CONFLICT DO NOTHING. FK to orders(gid)
-- ON DELETE CASCADE so a DPDP erasure of the order clears it too. NOTE: an OWNER-RUN manual
-- migration -- nothing in the app executes schema.sql automatically; documented here as the
-- source-of-truth DDL.
CREATE TABLE IF NOT EXISTS pending_delivery_confirmations (
    fulfillment_gid text PRIMARY KEY,
    order_gid       text NOT NULL REFERENCES orders(gid) ON DELETE CASCADE,
    phone_e164      text NOT NULL,
    due_at          timestamptz NOT NULL,
    state           text NOT NULL DEFAULT 'pending',
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now()
);
-- Partial index for the sweep's WHERE state = 'pending' AND due_at <= now ORDER BY due_at scan.
CREATE INDEX IF NOT EXISTS idx_pending_delivery_conf_due
    ON pending_delivery_confirmations (due_at) WHERE state = 'pending';
-- Covers the order_gid foreign key (cascade deletes / DPDP erasure joins). Applied to production
-- 2026-12-01 via migration idx_pending_delivery_conf_order_gid.
CREATE INDEX IF NOT EXISTS idx_pending_delivery_conf_order_gid
    ON pending_delivery_confirmations (order_gid);

-- Our OWN normalized delivery-state mirror + cached ad2ship tracking snapshot on a fulfillment
-- (RTO-aware delivery, 2026-08-29). shipment_status is monotonic (see
-- IngestStore.set_fulfillment_shipment_status); the tracking_* columns feed Task 7's agent
-- enrichment. Written ONLY by set_fulfillment_shipment_status -- the webhook mirror upsert
-- (_upsert_fulfillment_on_conn) never touches them, so they survive a webhook re-mirror unchanged.
-- Additive + idempotent (mirrors the shopify_updated_at/delivered_at ALTERs above).
ALTER TABLE fulfillments ADD COLUMN IF NOT EXISTS shipment_status        text;
ALTER TABLE fulfillments ADD COLUMN IF NOT EXISTS tracking_checked_at    timestamptz;
ALTER TABLE fulfillments ADD COLUMN IF NOT EXISTS tracking_city          text;
ALTER TABLE fulfillments ADD COLUMN IF NOT EXISTS tracking_hub           text;
ALTER TABLE fulfillments ADD COLUMN IF NOT EXISTS tracking_last_scan     text;
ALTER TABLE fulfillments ADD COLUMN IF NOT EXISTS tracking_expected_date text;

-- Monitoring (2026-12-01): operational events + per-rule alert state. RLS on, no policies: the
-- server connects with a privileged role. NOTE: an OWNER-RUN migration; nothing in the app runs it.
CREATE TABLE IF NOT EXISTS health_events (
    id         bigserial PRIMARY KEY,
    kind       text NOT NULL,
    severity   text NOT NULL DEFAULT 'error',
    detail     text NOT NULL DEFAULT '',
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_health_events_kind_created ON health_events (kind, created_at);
ALTER TABLE health_events ENABLE ROW LEVEL SECURITY;

CREATE TABLE IF NOT EXISTS alert_state (
    rule_key        text PRIMARY KEY,
    state           text NOT NULL DEFAULT 'ok',
    last_alerted_at timestamptz,
    last_changed_at timestamptz NOT NULL DEFAULT now(),
    created_at      timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE alert_state ENABLE ROW LEVEL SECURITY;

-- Support cases (2026-12-08): a customer waiting for a human. Replaces the blanket 24h AI pause
-- for handoffs. One OPEN case per conversation (partial unique index). RLS on, no policies:
-- reached only by the service role, like every sibling table.
CREATE TABLE IF NOT EXISTS support_cases (
    id                   bigserial PRIMARY KEY,
    conversation_id      bigint NOT NULL REFERENCES conversations (id) ON DELETE CASCADE,
    phone_e164           text NOT NULL,
    category             text NOT NULL,
    urgency              text NOT NULL DEFAULT 'normal',
    status               text NOT NULL DEFAULT 'open',
    opened_at            timestamptz NOT NULL,
    awaiting_human_since timestamptz,
    last_customer_msg_at timestamptz NOT NULL,
    last_human_reply_at  timestamptz,
    last_ack_at          timestamptz,
    alert_sent_at        timestamptz,
    reminder_1h_at       timestamptz,
    reminder_4h_at       timestamptz,
    reminder_36h_at      timestamptz,
    resolved_at          timestamptz,
    resolved_by          text
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_support_cases_one_open
    ON support_cases (conversation_id) WHERE status = 'open';
CREATE INDEX IF NOT EXISTS idx_support_cases_open_waiting
    ON support_cases (awaiting_human_since) WHERE status = 'open';
ALTER TABLE support_cases ENABLE ROW LEVEL SECURITY;

-- Complaint intake (2026-12-09): evidence collected before a damaged/wrong-item complaint is
-- handed to a human. One COLLECTING intake per conversation (partial unique index). Both tables
-- cascade from conversations so DPDP erasure/retention (which delete conversations) remove them;
-- case_id / intake_id are SET NULL so deleting support_cases first never aborts on the FK.
-- declined_items is the checklist items the customer said they cannot provide (never re-asked).
-- RLS on, no policies: reached only by the service role, like every sibling table.
-- NOTE: an OWNER-RUN migration (add_complaint_intake_tables) -- nothing in the app runs it.
CREATE TABLE IF NOT EXISTS complaint_intakes (
    id                   bigserial PRIMARY KEY,
    conversation_id      bigint NOT NULL REFERENCES conversations (id) ON DELETE CASCADE,
    phone_e164           text NOT NULL,
    kind                 text NOT NULL,
    order_needed         boolean NOT NULL DEFAULT false,
    order_gid            text,
    order_name           text,
    product_text         text,
    photo_count          integer NOT NULL DEFAULT 0,
    video_count          integer NOT NULL DEFAULT 0,
    order_asks           integer NOT NULL DEFAULT 0,
    product_asks         integer NOT NULL DEFAULT 0,
    photo_asks           integer NOT NULL DEFAULT 0,
    video_asks           integer NOT NULL DEFAULT 0,
    started_at           timestamptz NOT NULL,
    last_customer_msg_at timestamptz NOT NULL,
    status               text NOT NULL DEFAULT 'collecting',
    handed_over_reason   text,
    case_id              bigint REFERENCES support_cases (id) ON DELETE SET NULL,
    declined_items       text[] NOT NULL DEFAULT '{}'
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_complaint_intakes_one_collecting
    ON complaint_intakes (conversation_id) WHERE status = 'collecting';
CREATE INDEX IF NOT EXISTS idx_complaint_intakes_collecting_last_msg
    ON complaint_intakes (last_customer_msg_at) WHERE status = 'collecting';
-- Supports latest_for_conversation (WHERE conversation_id = $1 ORDER BY id DESC LIMIT 1) and the
-- conversations ON DELETE CASCADE, so neither sequentially scans complaint_intakes. Additive +
-- idempotent (CREATE INDEX IF NOT EXISTS), applied the same way every other index here is.
CREATE INDEX IF NOT EXISTS idx_complaint_intakes_conversation ON complaint_intakes (conversation_id, id);
CREATE INDEX IF NOT EXISTS idx_complaint_intakes_case ON complaint_intakes (case_id);
CREATE INDEX IF NOT EXISTS idx_complaint_intakes_phone ON complaint_intakes (phone_e164);
ALTER TABLE complaint_intakes ENABLE ROW LEVEL SECURITY;

-- Customer media recorded for complaints (videos in v1). status: pending -> stored | failed.
-- attempts/claimed_until drive the media_fetch job (Phase 2); storage_path is the object key in
-- the private Storage bucket (never contains a phone number).
CREATE TABLE IF NOT EXISTS complaint_media (
    id              bigserial PRIMARY KEY,
    conversation_id bigint NOT NULL REFERENCES conversations (id) ON DELETE CASCADE,
    phone_e164      text NOT NULL,
    intake_id       bigint REFERENCES complaint_intakes (id) ON DELETE SET NULL,
    kind            text NOT NULL,
    wa_media_id     text NOT NULL,
    mime            text NOT NULL,
    size_bytes      bigint,
    storage_path    text,
    status          text NOT NULL DEFAULT 'pending',
    attempts        integer NOT NULL DEFAULT 0,
    claimed_until   timestamptz,
    created_at      timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_complaint_media_wa_media_id ON complaint_media (wa_media_id);
CREATE INDEX IF NOT EXISTS idx_complaint_media_conversation
    ON complaint_media (conversation_id, created_at);
CREATE INDEX IF NOT EXISTS idx_complaint_media_pending
    ON complaint_media (id) WHERE status = 'pending';
CREATE INDEX IF NOT EXISTS idx_complaint_media_intake ON complaint_media (intake_id);
CREATE INDEX IF NOT EXISTS idx_complaint_media_phone ON complaint_media (phone_e164);
ALTER TABLE complaint_media ENABLE ROW LEVEL SECURITY;

-- Per-customer message language (spec 2026-12-15 section 7). Absent row = English.
CREATE TABLE IF NOT EXISTS customer_language (
    phone_e164  text PRIMARY KEY,
    language    text NOT NULL CHECK (language IN ('en', 'hi')),
    updated_at  timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE customer_language ENABLE ROW LEVEL SECURITY;
-- find_last_v2_outbound: newest sent row per phone (no existing index covers phone_e164).
CREATE INDEX IF NOT EXISTS idx_outbound_phone_created ON outbound_messages (phone_e164, created_at DESC);

-- Address confirmation (Plan 3, 2026-12-20). OWNER-RUN manual migration (add_address_prompts);
-- nothing in the app executes schema.sql. Apply BEFORE the code that uses it deploys.
ALTER TABLE order_mappings ADD COLUMN IF NOT EXISTS address_due_at       timestamptz;
ALTER TABLE order_mappings ADD COLUMN IF NOT EXISTS address_sent_at      timestamptz;
ALTER TABLE order_mappings ADD COLUMN IF NOT EXISTS address_skip_reason  text;
CREATE INDEX IF NOT EXISTS idx_order_mappings_address_due
    ON order_mappings (address_due_at)
    WHERE address_due_at IS NOT NULL AND address_sent_at IS NULL AND address_skip_reason IS NULL;

CREATE TABLE IF NOT EXISTS pending_address_changes (
    id          bigserial PRIMARY KEY,
    order_gid   text NOT NULL,
    phone_e164  text NOT NULL,
    address_json text NOT NULL,
    state       text NOT NULL DEFAULT 'pending',   -- pending | used | superseded
    created_at  timestamptz NOT NULL DEFAULT now(),
    expires_at  timestamptz NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_pending_address_order ON pending_address_changes (order_gid, state);
CREATE INDEX IF NOT EXISTS idx_pending_address_phone ON pending_address_changes (phone_e164);
ALTER TABLE pending_address_changes ENABLE ROW LEVEL SECURITY;

-- Pincode verification (Plan 4, 2026-12-21). OWNER-RUN manual migration (add_pincode_verification);
-- nothing in the app executes schema.sql. Apply BEFORE the code that uses it deploys.
CREATE TABLE IF NOT EXISTS pincode_directory (
    pincode     text NOT NULL,
    office_name text NOT NULL,
    district    text NOT NULL,
    state_code  text NOT NULL,
    state_name  text NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_pincode_directory_pincode ON pincode_directory (pincode);
ALTER TABLE pincode_directory ENABLE ROW LEVEL SECURITY;

CREATE TABLE IF NOT EXISTS pincode_aliases (
    id            bigserial PRIMARY KEY,
    scope         text NOT NULL CHECK (scope IN ('pincode', 'district')),
    key           text NOT NULL,
    accepted_name text NOT NULL,
    created_at    timestamptz NOT NULL DEFAULT now(),
    UNIQUE (scope, key, accepted_name)
);
ALTER TABLE pincode_aliases ENABLE ROW LEVEL SECURITY;

ALTER TABLE order_mappings ADD COLUMN IF NOT EXISTS pincode_status             text;
ALTER TABLE order_mappings ADD COLUMN IF NOT EXISTS pincode_checked_at         timestamptz;
ALTER TABLE order_mappings ADD COLUMN IF NOT EXISTS pincode_alerted_at         timestamptz;
ALTER TABLE order_mappings ADD COLUMN IF NOT EXISTS pincode_warn_due_at        timestamptz;
ALTER TABLE order_mappings ADD COLUMN IF NOT EXISTS pincode_warn_sent_at       timestamptz;
ALTER TABLE order_mappings ADD COLUMN IF NOT EXISTS pincode_warn_skip_reason   text;
ALTER TABLE order_mappings ADD COLUMN IF NOT EXISTS pincode_review_at          timestamptz;
ALTER TABLE order_mappings ADD COLUMN IF NOT EXISTS address_failed_alerted_at  timestamptz;
CREATE INDEX IF NOT EXISTS idx_order_mappings_pincode_unchecked
    ON order_mappings (created_at) WHERE pincode_checked_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_order_mappings_pincode_warn_due
    ON order_mappings (pincode_warn_due_at)
    WHERE pincode_warn_due_at IS NOT NULL AND pincode_warn_sent_at IS NULL
      AND pincode_warn_skip_reason IS NULL AND pincode_review_at IS NULL;
