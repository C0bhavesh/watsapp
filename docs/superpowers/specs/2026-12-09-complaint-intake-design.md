# Complaint intake (evidence-first handoff), lone-emoji rule and video evidence — Design

Date: 2026-12-09. Owner-directed (Bhavesh, sole decision-maker; no client gate). UI changes beyond a minimal evidence viewer are out of scope.

Builds on `2026-12-08-case-handoff-design.md` (cases, ack, owner alert, reminders). This spec CHANGES one decision from it: damaged/wrong-item complaints are no longer an immediate human handoff; the AI collects the evidence first and then hands over.

## Problem (live drill, 2026-12-09)

1. Every damaged-item complaint goes straight to a human with nothing collected, so the owner must ask for the order, the product and the proof himself.
2. A lone emoji (thumbs-down) sent after a resolved case opened a NEW case and paged the owner. The acknowledgement detector deliberately sends non-ack emojis to the LLM, and the LLM flagged a handoff.
3. The bot silently drops videos: `extract_events` handles only text, button, interactive and image, so a customer's unboxing video gets no reply and no record.

## Decisions (owner, 2026-12-09)

- Collect-first applies to: damaged or defective item, wrong item received. Courier failure, refund/payment dispute, angry/threat language and an explicit request for a person remain IMMEDIATE handoffs.
- Checklist: which order (only if the customer has several; one order is auto-selected), which product, a photo, an unboxing video.
- Stall rule: if the customer says they cannot or will not send something, or is silent for 6 hours, hand over with what was collected; the owner alert lists what is missing. Each item is asked at most twice.
- Emoji: a lone emoji never opens a case and never pages the owner. Positive/neutral emojis get no reply (unchanged). A negative emoji gets one short fixed reply asking what went wrong. A case opens only if the customer then describes a real problem.
- Videos: downloaded and stored in a private Supabase Storage bucket. Retention 90 days after the case is resolved; immediate deletion on erasure.
- Build order: Phase 1 (intake, emoji rule, stall rule, video receipt) ships before Phase 2 (download, storage, admin viewer, retention).

## Phase 1

### 1.1 Intake state (deterministic)
A new table `complaint_intakes`, one active row per conversation (partial unique index, like `support_cases`):
`id, conversation_id, kind (damaged|wrong_item), order_gid, product_text, photo_count, video_count, order_asks, product_asks, photo_asks, video_asks, started_at, last_customer_msg_at, status (collecting|handed_over|abandoned), handed_over_reason (complete|customer_declined|stalled), case_id`.

The checklist decision lives in a pure function `core/intake_flow.decide_intake(intake, facts, now) -> IntakeDecision` (ask_order | ask_product | ask_photo | ask_video | hand_over(reason)). The LLM never decides completeness. It only supplies `facts` extracted from the customer's message: the chosen order, the product text, and whether the customer says they cannot or will not provide an item (`declined_items`).

The existing agent JSON contract gains an optional `complaint_kind` (damaged|wrong_item|null) and `intake_facts`. `handoff` stays the mechanism for the immediate-handoff categories.

### 1.2 Asking
Questions are fixed copy in en/hi/hinglish/gu via `copy_for` (new keys `intake_ask_order`, `intake_ask_product`, `intake_ask_photo`, `intake_ask_video`, `intake_thanks`). Order choice is offered only among orders the sender owns (existing `order_resolver` ownership check). With one order it is auto-selected.

### 1.3 Hand-over
`hand_over` calls the existing `apply_complaint` path with category `damaged`/`wrong_item` and an evidence summary. The customer gets the existing `case_opened` acknowledgement ("48 hours"); the owner gets ONE `ops_alert_v2` alert whose text lists order, product, and photo/video present or missing. The 48-hour promise starts at hand-over, not at the first message.

### 1.4 Stall sweep
`run_case_reminders` gains a pass over `complaint_intakes` where `status = 'collecting'` and `last_customer_msg_at` is older than 6 hours: hand over with reason `stalled`. Same claim/release discipline as reminders; one failing intake never blocks the others.

### 1.5 Lone emoji
`ack_detector` gains a third outcome for a message that is ONLY emoji: `positive` (suppress, as today), `negative` (👎 😡 😠 🤬 😤 💔), or `none`. A negative lone emoji sends the fixed copy `emoji_sorry` ("Sorry to hear that. What went wrong?") with no LLM call, no case, no alert. Any message that mixes text with an emoji is unchanged and goes to the LLM.

### 1.6 Video receipt
`whatsapp_inbound` gains `InboundVideo` (media_id, mime, caption, timestamp). Handling mirrors images: the event becomes synthesized text ("[Customer sent a video]") for `run_turn`, and a row is written to `complaint_media(id, conversation_id, intake_id, kind, wa_media_id, mime, size_bytes, storage_path, status pending|stored|failed|deleted, created_at)` with `status='pending'`. The intake counts the video as received immediately. Photos already arrive as images and are counted the same way.

## Phase 2

### 2.1 Download job
A new job `media_fetch` (registered like the other jobs, scheduled every minute) takes `pending` rows, downloads from WhatsApp via the media id, uploads to a private Supabase Storage bucket, then marks the row `stored` (or `failed` after 3 attempts). Download is NOT done inside the webhook because up to 16 MB cannot safely fit its time budget.

### 2.2 Storage credentials
The Supabase Storage service key is stored Fernet-encrypted in `app_config` (never in environment, never returned to the UI), entered through the existing admin credentials screen. Missing key: rows stay `pending`, the flow still works on receipt alone.

### 2.3 Admin viewer (minimal)
Thread detail lists the intake (order, product, photo/video present) and a play/open link per stored file via a short-lived signed URL. Fuller UI is brainstormed later.

### 2.4 Retention and erasure
Files and `complaint_media` rows are deleted 90 days after `support_cases.resolved_at`; open cases keep theirs. `POST /admin/erasure` deletes all of a number's files and rows immediately. Both paths covered by tests against real Postgres.

## Safety rules (unchanged)
- The LLM never triggers a mutation; intake changes no Shopify state.
- Nothing about an order is revealed to a sender who does not own it.
- Intake, media records and alerts run only when `will_send` is true (shadow and allowlist modes open nothing).
- Missing `complaint_intakes`/`complaint_media` tables or storage key degrades to today's immediate handoff. No complaint is dropped.
- No secret is logged; logs carry ids and exception type names only.

## Migrations (owner gate)
`complaint_intakes` and `complaint_media` are additive. Apply to the scratch project first (`thetavas-bot-test`), then production, in the same way as `support_cases`. The Storage bucket and key are created by the owner.

## Out of scope
Courier-failure and refund collect-first flows; auto-refund or replacement; video content analysis; a full evidence-review UI.

## Open points for the plan
- Confirm Meta's retention for received media ids (about 30 days) before Phase 2 is scheduled.
- Confirm Vercel function duration for `media_fetch` with a 16 MB download.
- Decide the exact negative-emoji set and the per-language wording of the new copy keys in the plan.
