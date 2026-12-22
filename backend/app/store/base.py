from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from app.core.case_models import CaseCategory, CaseUrgency, NotifyKind, SupportCase
from app.core.exchange_models import ExchangeRequest, ExchangeStatus
from app.core.intake_models import (
    ComplaintIntake,
    ComplaintKind,
    ComplaintMedia,
    HandOverReason,
    MediaKind,
)
from app.core.notify_guard import FulfillmentNotifyState
from app.core.pincode_check import PincodeRow
from app.shopify.models import Customer, Fulfillment, Order

# A queued/processing outbound row older than this (by created_at) is NEVER sent: a claim run
# expires it to state='failed' / last_error_code=NEVER_SENT_EXPIRED_CODE instead of claiming it, so
# a message that sat un-sent for over an hour can never be resurfaced and delivered stale or
# duplicate by a later drain. Two orders of magnitude above any legitimate inline/cron send window.
NEVER_SENT_MAX_AGE_MINUTES = 60
NEVER_SENT_EXPIRED_CODE = "never_sent_expired"

# A row stuck in 'processing' longer than this (by updated_at) was abandoned by an invocation killed
# mid-send OR left behind by the cron drain's per-run time budget: its outcome is UNKNOWN (Meta may
# already have accepted it), so a claim run marks it TERMINAL state='failed' /
# last_error_code=STALE_PROCESSING_CODE instead of re-queuing it -- it is NEVER resent (a resend
# could duplicate an accepted message). Two orders of magnitude above any legitimate send window, so
# a genuinely in-flight row is never mistaken for abandoned. Unlike NEVER_SENT_EXPIRED_CODE this
# code is NOT excluded from the outbound-failure health digest (store/health.py), so stuck sends
# still surface as failures.
STALE_PROCESSING_MINUTES = 10
STALE_PROCESSING_CODE = "stale_processing"

# last_error_code of a shipped/delivered row requeued ONCE after an inline timeout (chat quality
# spec 2026-12-09). retry_count = 1 then marks it as already resent.
INLINE_TIMEOUT_REQUEUED_CODE = "inline_timeout_requeued"


class ConfigRepo(Protocol):
    async def get(self, key: str) -> str | None: ...

    # Bulk read: resolve every requested key in ONE round trip (WHERE key = ANY(...)). Absent
    # keys are simply omitted from the result dict (same "missing -> not present" meaning as
    # get() returning None). Deliberately NOT cached -- callers re-read live every turn so the
    # send_mode kill switch takes effect immediately.
    async def get_many(self, keys: Sequence[str]) -> dict[str, str]: ...

    async def set(self, key: str, value: str) -> None: ...

    async def get_knowledge_override(self, kind: str) -> str | None: ...

    async def set_knowledge_override(self, kind: str, content: str) -> None: ...

    async def get_knowledge_overrides(self, kinds: list[str]) -> dict[str, str | None]: ...

    async def bump_config_int(self, key: str) -> None: ...


@dataclass(frozen=True)
class PendingDeliveryConfirmation:
    """A shipment that reported 'delivered' and is now parked, awaiting a due-time re-check before
    the customer is messaged (RTO-aware delivery flow). A 'delivered' webhook records one of these
    instead of sending immediately; the sweep job promotes/aborts it by moving `state`
    (pending -> sent | rto | abandoned)."""

    fulfillment_gid: str
    order_gid: str
    phone_e164: str
    due_at: datetime
    state: str  # pending | sent | rto | abandoned


# shipment_status values that take a fulfillment out of the tracking sweep: nothing more can
# happen to it. An out-for-delivery or delayed parcel is still watched (it can still be delivered
# or returned).
TRANSIT_SWEEP_EXCLUDED_STATES: tuple[str, ...] = (
    "delivered",
    "failure",
    "rto",
    "undelivered",
    "cancelled",
)


@dataclass(frozen=True)
class TransitCandidate:
    """A shipped, not-yet-delivered fulfillment the proactive-shipping sweep should re-check."""

    fulfillment_gid: str
    order_gid: str
    tracking_number: str
    shipped_at: datetime


@dataclass(frozen=True)
class MappingUpsert:
    order_gid: str
    order_name: str
    order_number_int: int | None
    phone_e164: str | None
    customer_name: str | None
    email: str | None
    language: str
    financial_status_at_create: str | None
    is_cod: bool


@dataclass(frozen=True)
class OutboundDraft:
    dedupe_key: str
    kind: str
    phone_e164: str
    payload_json: str


@dataclass(frozen=True)
class OutboundClaim:
    """A queued outbound row handed to the drain job for sending."""

    id: int
    dedupe_key: str
    phone_e164: str
    payload_json: str
    attempts: int
    # outbound_messages.retry_count at claim time: 1 on a row requeued after an inline timeout,
    # which is how the drain recognises a resend. Defaulted so existing constructions stay valid.
    retry_count: int = 0


@dataclass(frozen=True)
class IngestResult:
    duplicate: bool
    queued: bool
    # id of the outbound_messages row this ingest freshly queued, or None when nothing was
    # queued (no eligible draft, or the dedupe_key already existed -> ON CONFLICT DO NOTHING).
    # The inline order-confirmation send (jobs.outbox_drain.send_inline_outbound, ADR-001
    # 2026-08-15 amendment) claims EXACTLY this row by id so it never touches the generic
    # claim/drain path; a duplicate/no-op ingest carries None and triggers no inline send.
    outbound_id: int | None = None


@dataclass(frozen=True)
class MappingView:
    order_gid: str
    order_name: str
    phone_e164: str | None
    status: str
    is_cod: bool
    created_at: str | None  # ISO string; None for in-memory rows


@dataclass(frozen=True)
class DueAddressPrompt:
    order_gid: str
    phone_e164: str | None
    due_at: datetime | None = None


@dataclass(frozen=True)
class UncheckedPincode:
    order_gid: str
    created_at: datetime


@dataclass(frozen=True)
class DuePincodeWarning:
    order_gid: str
    phone_e164: str
    due_at: datetime | None


@dataclass(frozen=True)
class PincodeAlias:
    id: int
    scope: str  # "pincode" | "district"
    key: str  # 6-digit pincode, or a name_key() of the district
    accepted_name: str


@dataclass(frozen=True)
class PendingAddress:
    id: int
    order_gid: str
    phone_e164: str
    address_json: str
    expires_at: datetime


@dataclass(frozen=True)
class OutboundView:
    dedupe_key: str
    state: str
    kind: str
    phone_e164: str
    attempts: int
    last_error_code: str | None
    created_at: str | None
    # Latest Meta delivery/read status for the send (None until a status webhook lands). Surfaced
    # so a permanently-undeliverable row (delivery_status='failed', or state='undeliverable' once
    # retries are exhausted) is distinguishable in the admin outbox view from a healthy 'sent' row.
    delivery_status: str | None = None


@dataclass(frozen=True)
class ConversationSummary:
    user_id: str
    last_active_at: str | None


@dataclass(frozen=True)
class ThreadActivity:
    """Cheap "has this thread changed" signal for the admin chat poll (2026-08-29 egress work).

    Returned by ConversationStore.thread_activity in ONE round trip so the admin page's poll can
    decide whether to pay for the full get_conversation_thread fetch. `user_id` is the thread's
    normalized phone (also serves the 404 -- None thread_activity means the id does not exist).
    `latest_message_at` is MAX(messages.created_at) for the conversation (a new inbound customer
    message OR a new AI reply both move it). `paused_until` is carried SEPARATELY, never folded
    into a single GREATEST with the activity stamps: it is a FUTURE timestamp while a handoff is
    active, so a GREATEST would let it mask a genuinely newer customer message (created now, which
    is < a future paused_until) -- the router compares the two components independently instead.

    `ai_muted` is the per-chat "No more AI" mute (owner decision 2026-12-13): a persistent boolean
    carried in the signature so an admin toggling it refreshes an open thread's poll. Like
    paused_until it is STATE, not an event stamp, so it too stays its own component (the client
    folds it into the signature string, never the activity GREATEST).
    """

    user_id: str
    latest_message_at: datetime | None
    paused_until: datetime | None
    # Defaulted so any existing ThreadActivity construction stays valid; every store impl sets it.
    ai_muted: bool = False


@dataclass(frozen=True)
class OutboundEntry:
    dedupe_key: str
    kind: str
    state: str
    payload_json: str
    created_at: str | None
    delivery_status: str | None = None


@dataclass(frozen=True)
class InboundImageEntry:
    id: int
    mime_type: str
    created_at: str | None


@dataclass(frozen=True)
class StoredInboundImage:
    phone_e164: str
    mime_type: str
    bytes: bytes


@dataclass(frozen=True)
class OutboundRetryInfo:
    """Retry state of a sent template row, looked up by its current template_wamid. Consumed by
    the delivery-failure auto-retry resend logic: `id` re-targets the row for record_outbound_retry,
    `phone_e164`/`payload_json` are the original send it re-uses verbatim, `retry_count` is how many
    retry attempts have already been spent (the resend cap is checked against it)."""

    id: int
    phone_e164: str
    payload_json: str
    retry_count: int
    # The most recent Meta delivery-failure error code captured for this row (via
    # apply_outbound_delivery_status), or None if none was ever recorded. Used at the retry cap to
    # mark the row undeliverable with a meaningful code instead of a bare "retries_exhausted".
    last_error_code: str | None = None


@dataclass(frozen=True)
class OrderActionEntry:
    order_gid: str
    action: str
    result: str
    created_at: str | None
    # The row's free-form ``user_errors_json`` payload column (reused to carry an admin-authored
    # customer-facing cancel reason, core/cancel_source). Populated only by readers that SELECT it
    # (find_order_actions_by_order_gid); defaulted None so existing construction sites stay valid.
    detail: str | None = None


# find_last_v2_outbound only looks back this far: a language switch weeks after the last
# template must not resend a stale order update in Hindi.
V2_RESEND_LOOKBACK_DAYS = 7


@dataclass(frozen=True)
class DeletionResult:
    """Row counts removed by a DPDP erasure/retention operation, per phone-bearing table.

    Shared by both ``delete_by_phone`` (on-demand right-to-erasure) and ``purge_older_than``
    (automatic age-based retention). ``order_mappings`` and ``outbound_messages`` are only ever
    non-zero for ``delete_by_phone``: the age-based ``purge_older_than`` keeps customer/order
    data INDEFINITELY (client decision, round 3 2026-08-06, Q15) and always reports 0 for those
    two fields — one shared shape is kept rather than a narrower type because the difference is a
    pair of guaranteed-zero counts, not a structural change.

    ``processed_messages`` is intentionally absent: it is a dedupe table with no
    ``phone_e164`` column, aged out blindly by ``purge_older_than`` (received_at cutoff) and
    not attributable to a single phone, so its blanket age-purge count is not reported here.

    ``customers``/``orders`` are the order-mirror tables (name/email/phone/postal address), added
    to ``delete_by_phone``'s coverage with the mirror sync; like the two fields above they are
    always 0 for ``purge_older_than`` (order/customer data is kept indefinitely). ``order_items``
    has no count of its own — those rows follow their order via ``ON DELETE CASCADE``. Both are
    defaulted so the existing five-field construction sites stay valid.

    ``inbound_images`` follows the same retention class as ``conversations``/``messages``/
    ``pending_actions``/``order_actions`` — it is non-zero for BOTH ``delete_by_phone``
    (on-demand erasure) and ``purge_older_than`` (automatic age-based purge), distinct from the
    order/customer-mirror fields which are delete_by_phone-only. Defaulted to 0 so existing
    construction sites stay valid.

    ``customer_language`` (the stored Hindi/English preference) is in the same retention class:
    erased with the phone, and aged out by ``purge_older_than`` on its ``updated_at``.

    ``exchange_requests`` (phone + order + requested size + return/replacement tracking URLs) has
    NO FK cascade off any phone-keyed parent, so ``delete_by_phone`` deletes it explicitly. Like
    the order/customer-mirror fields it is ``delete_by_phone``-only (never age-purged — exchange
    history follows the same indefinite-retention rule as order data, Q15). Defaulted to 0.
    """

    order_mappings: int
    outbound_messages: int
    conversations: int
    messages: int
    pending_actions: int
    order_actions: int
    customers: int = 0
    orders: int = 0
    inbound_images: int = 0
    customer_language: int = 0
    exchange_requests: int = 0


class IngestStore(Protocol):
    async def ingest_order_created(
        self,
        webhook_id: str,
        topic: str,
        mapping: MappingUpsert,
        outbound: OutboundDraft | None,
    ) -> IngestResult: ...

    async def recent_mappings(self, limit: int) -> list[MappingView]: ...

    async def recent_outbound(self, limit: int) -> list[OutboundView]: ...

    async def find_mappings_by_phone(
        self, phone_e164: str, limit: int = 20
    ) -> list[MappingView]: ...

    async def find_stale_template_sent(
        self, older_than_minutes: int, max_age_minutes: int
    ) -> list[MappingView]: ...

    async def find_outbound_by_dedupe_key(self, dedupe_key: str) -> OutboundDraft | None: ...

    async def find_outbound_by_dedupe_keys(
        self, dedupe_keys: list[str]
    ) -> dict[str, OutboundDraft]: ...

    async def enqueue_outbound(self, outbound: OutboundDraft) -> int | None: ...

    # Per-customer message language (spec 2026-12-15 section 7). None = no row = English.
    # set_customer_language upserts and raises ValueError unless language is "en" or "hi".
    async def get_customer_language(self, phone_e164: str) -> str | None: ...

    async def set_customer_language(self, phone_e164: str, language: str) -> None: ...

    # Newest 'sent' outbound row for this phone whose payload template name starts with "v2_",
    # or None. Lets a later language switch re-send the customer's last v2 template.
    async def find_last_v2_outbound(self, phone_e164: str) -> OutboundDraft | None: ...

    async def delete_by_phone(self, phone_e164: str) -> DeletionResult: ...

    async def purge_older_than(self, cutoff: datetime) -> DeletionResult: ...

    async def count_orders_by_phone(self, phone_e164: str) -> int: ...

    # --- Phase 5: outbox drain + mutation audit + mapping status ---

    async def claim_queued_outbound(self, limit: int = 20) -> list[OutboundClaim]: ...

    async def claim_outbound_by_id(self, id: int) -> OutboundClaim | None: ...

    async def mark_outbound_sent(self, id: int, wamid: str | None) -> None: ...

    # Applies a Meta delivery/read status update, found by template_wamid, through the ordering
    # guard in app.core.delivery_status. Returns one of three strings:
    #   "not_found"  -- no row has this template_wamid (try the messages table instead);
    #   "applied"    -- this call genuinely changed delivery_status (a forward transition or a
    #                   fresh 'failed');
    #   "unchanged"  -- a row was found but the ordering guard rejected the write (a duplicate or
    #                   regressive report, or an already-terminal 'failed' getting another
    #                   'failed').
    # The applied/unchanged distinction lets retry wiring fire only on a genuinely new 'failed',
    # never on a Meta-redelivered duplicate webhook (which would double-fire a retry).
    # error_code (Meta's numeric delivery-failure code, from a 'failed' status' errors[] array) is
    # persisted to last_error_code via COALESCE only when the guarded write applies -- a None
    # error_code (or an unchanged/not_found result) never clears a previously-captured code.
    async def apply_outbound_delivery_status(
        self, wamid: str, status: str, error_code: str | None = None
    ) -> str: ...

    # Looks up a sent template row by its current template_wamid, returning its retry state
    # (id/phone/payload/retry_count) or None if no row carries this wamid. Read-only.
    async def get_outbound_retry_info(self, wamid: str) -> OutboundRetryInfo | None: ...

    # Records that a retry attempt was used. `new_wamid` non-None means the resend succeeded and
    # got a fresh wamid -- the row's wamid is updated to it and delivery_status reset to NULL (a
    # fresh send awaiting its own confirmation). `new_wamid` None means the resend attempt itself
    # could not be sent (or was suppressed by the kill switch) -- retry_count still increments,
    # but wamid/delivery_status are left as-is.
    async def record_outbound_retry(self, id: int, new_wamid: str | None) -> None: ...

    async def mark_outbound_suppressed(self, id: int, code: str | None = None) -> None: ...

    async def mark_outbound_undeliverable(self, id: int, code: str) -> None: ...

    async def bump_outbound_attempt(self, id: int, code: str, max_attempts: int = 5) -> str: ...

    # Terminal failure write for the inline send path (jobs.outbox_drain.send_inline_outbound):
    # flips a row 'processing' -> 'failed' with last_error_code=code, but ONLY if it is still
    # 'processing'. A strict no-op on any other state, so a Meta-accepted send already marked 'sent'
    # (by the shielded terminal write) is never clobbered, and this NEVER requeues ('queued') —
    # Meta may already have accepted the message, so an auto-resend would duplicate it. Used on a
    # timeout/exception/cancellation after the claim; idempotent under retries.
    async def fail_outbound_if_processing(self, id: int, code: str) -> None: ...

    # Inline-timeout resend (chat quality spec 2026-12-09): 'processing' -> 'queued' with
    # retry_count 0 -> 1 and last_error_code INLINE_TIMEOUT_REQUEUED_CODE, ONLY if the row is still
    # 'processing' with retry_count 0. Returns whether it requeued; never touches any other row.
    async def requeue_inline_timeout_once(self, id: int) -> bool: ...

    # What the mirror knows now about the order behind a fulfillment (cancelled, our shipment
    # status, the parked delivery-confirmation state), or None if the fulfillment is not mirrored.
    async def get_fulfillment_notify_state(
        self, fulfillment_gid: str
    ) -> FulfillmentNotifyState | None: ...

    # Shipped, not-yet-delivered fulfillments the tracking sweep should re-check: candidates are
    # shipped (created) at or after shipped_after, tracked, uncancelled, not in
    # TRANSIT_SWEEP_EXCLUDED_STATES, not parked in pending_delivery_confirmations, and never
    # checked or last checked before checked_before; oldest-checked first (never-checked first,
    # then oldest shipment); capped at limit. There is NO lower ship-age bound, and a fulfillment
    # that already has a delayed message is still a candidate (it can still be delivered/returned).
    async def find_transit_candidates(
        self,
        *,
        shipped_after: datetime,
        checked_before: datetime,
        limit: int,
    ) -> list[TransitCandidate]: ...

    # Release rows the cron drain CLAIMED but then SKIPPED (its per-run time budget expired before
    # their turn): each was never sent, so its outcome is KNOWN -- safe to put back to 'queued' for
    # the next run. Guarded `AND state = 'processing'` so it only ever touches a row still in that
    # transient claimed state and NEVER an attempted row (sent/failed/undeliverable/already-queued)
    # -- an outcome-unknown attempted row stays terminal via the normal send paths. Called once at
    # end-of-run with exactly the skipped ids.
    async def release_skipped_outbound(self, ids: list[int]) -> None: ...

    async def set_mapping_status(self, order_gid: str, status: str) -> None: ...

    # Conditional status write: set status = new_status ONLY when the current status is one of
    # allowed_from (and a mapping row exists). Returns True when it changed a row. Lets a confirm
    # (tap or post-send) advance pending/template_sent -> confirmed without ever clobbering an
    # already-answered status (confirmed / cancel_requested / cancel_reconciling / cancelled).
    async def advance_mapping_status_from(
        self, order_gid: str, new_status: str, allowed_from: Collection[str]
    ) -> bool: ...

    # Sets the order's address-prompt due time to the EARLIER of the stored and given time (a COD
    # Confirm tap pulls it forward, nothing ever pushes it back). Inert once the prompt was sent or
    # skipped, and for an order with no mapping. Deliberately does NOT touch updated_at: the
    # reminder sweep ages off that column.
    async def set_address_due(self, order_gid: str, due_at: datetime) -> None: ...

    # Mappings whose address prompt is due (address_due_at <= now) and neither sent nor skipped,
    # oldest due first, at most ``limit``.
    async def find_due_address_prompts(
        self, now: datetime, limit: int = 25
    ) -> list[DueAddressPrompt]: ...

    # Terminal either way: ``None`` stamps address_sent_at = now; a string records the
    # address_skip_reason. After this the order is never due again and cannot be rescheduled.
    async def finish_address_prompt(self, order_gid: str, skip_reason: str | None) -> None: ...

    # Orders never pincode-checked (pincode_checked_at IS NULL) with created_at in
    # [created_after, created_before) (either bound may be None), newest first, at most ``limit``.
    async def find_unchecked_pincode(
        self, created_after: datetime | None, created_before: datetime | None, limit: int = 25
    ) -> list[UncheckedPincode]: ...

    # Stamps pincode_status / pincode_checked_at. For a hard status (invalid, state_mismatch) the
    # warning due time keeps an existing value else takes ``warn_due_at`` (a re-check never pushes
    # it back); every other status (ok, city_mismatch, unlisted, skipped, gave_up) clears it.
    # Deliberately does NOT touch updated_at: the reminder sweep ages off that column.
    async def record_pincode_check(
        self, order_gid: str, status: str, now: datetime, warn_due_at: datetime | None
    ) -> None: ...

    # Atomic first-wins claim of the owner alert for this order; False if already claimed (or no
    # such order). release_* puts it back to unclaimed so a failed send can retry.
    async def claim_pincode_alert(self, order_gid: str, now: datetime) -> bool: ...

    async def release_pincode_alert(self, order_gid: str) -> None: ...

    # Orders whose pincode warning is due (due time passed), not sent, no skip reason, not in
    # review, with a phone; oldest due first, at most ``limit``.
    async def find_due_pincode_warnings(
        self, now: datetime, limit: int = 25
    ) -> list[DuePincodeWarning]: ...

    # Terminal either way: ``None`` stamps pincode_warn_sent_at = now; a string records the skip
    # reason.
    async def finish_pincode_warning(self, order_gid: str, skip_reason: str | None) -> None: ...

    # Sets pincode_review_at only while it is still unset (takes the order out of the warning flow).
    async def mark_pincode_review(self, order_gid: str, now: datetime) -> None: ...

    # Same atomic first-wins claim / release for the courier address-failure owner alert.
    async def claim_address_failed_alert(self, order_gid: str, now: datetime) -> bool: ...

    async def release_address_failed_alert(self, order_gid: str) -> None: ...

    # Supersedes this order's earlier still-pending rows and deletes this phone's expired rows,
    # then inserts the new pending row and returns its id.
    async def create_pending_address(
        self,
        order_gid: str,
        phone_e164: str,
        address_json: str,
        now: datetime,
        expires_at: datetime,
    ) -> int: ...

    # Atomically flips a still-'pending', unexpired row for this order to 'used' and returns it;
    # every other case (used, superseded, expired, wrong order or phone, unknown id) returns None,
    # so of two concurrent button taps exactly one wins.
    async def consume_pending_address(
        self, pending_id: int, order_gid: str, phone_e164: str, now: datetime
    ) -> PendingAddress | None: ...

    # The directory's post-office rows for one 6-digit pincode; [] when the pincode is unknown.
    async def pincode_rows(self, pincode: str) -> list[PincodeRow]: ...

    # State codes of the directory pincodes starting with ``prefix`` (as stored, not canonicalised);
    # empty when none does, or when ``prefix`` is not exactly three ASCII digits (never queried).
    async def pincode_prefix_state_codes(self, prefix: str) -> frozenset[str]: ...

    # True when the directory holds at least one row. False means "never loaded" (or emptied):
    # an unknown pincode is then NO evidence, so callers must not flag on it.
    async def pincode_directory_loaded(self) -> bool: ...

    # Owner-approved accepted names for a pincode: pincode-scoped aliases for ``pincode`` plus
    # district-scoped aliases for any of ``districts`` (already name_key() forms).
    async def pincode_alias_names(self, pincode: str, districts: Sequence[str]) -> list[str]: ...

    # Idempotent: adding an existing (scope, key, accepted_name) triple is a no-op.
    async def add_pincode_alias(self, scope: str, key: str, accepted_name: str) -> None: ...

    # Newest first, at most ``limit``.
    async def list_pincode_aliases(self, limit: int = 500) -> list[PincodeAlias]: ...

    # True when a row was deleted, False for an unknown id (so a repeat delete reports False).
    async def delete_pincode_alias(self, alias_id: int) -> bool: ...

    # Atomic swap of the whole directory; returns the number of rows now stored.
    async def replace_pincode_directory(self, rows: Sequence[PincodeRow]) -> int: ...

    async def record_order_action(
        self,
        order_gid: str,
        action: str,
        actor_wa_id: str | None,
        source_wamid: str | None,
        result: str,
        user_errors_json: str | None,
    ) -> None: ...

    async def get_mapping_phone(self, order_gid: str) -> str | None: ...

    # The order's COD flag as stored at ingest (order_mappings.is_cod). None when there is no
    # mapping row. The drain uses it to pick a sent order's mapping status: a prepaid order
    # (False) has a button-less template, so it is marked 'confirmed' straight away, while a COD
    # order (True) stays 'template_sent' until a Confirm/Cancel tap.
    async def get_mapping_is_cod(self, order_gid: str) -> bool | None: ...

    # The order's current mapping status (order_mappings.status), or None when there is no mapping
    # row. The drain uses it to suppress an already-answered order's reminder (C2): a reminder is
    # dropped when the status is past 'template_sent' (confirmed / cancel_requested / cancelled).
    async def get_mapping_status(self, order_gid: str) -> str | None: ...

    async def find_outbound_by_phone(
        self, phone_e164: str, limit: int = 100
    ) -> list[OutboundEntry]: ...

    # Page-wide batched template-name lookup for the admin thread-list Template filter: returns
    # {phone_e164: sorted distinct template names} across outbound rows that ACTUALLY went out
    # (state == 'sent', the same "went out" definition find_last_v2_outbound uses -- a queued /
    # suppressed / failed / undeliverable row never reached the customer). The template name lives
    # in payload_json under "template" (language is a separate field, so Hindi and English sends of
    # the same template collapse to one name). A phone with no such row is absent from the dict;
    # an empty `phones` returns {}. ONE round trip, mirroring ExchangeStore.list_for_phones.
    async def templates_sent_by_phones(self, phones: list[str]) -> dict[str, list[str]]: ...

    async def save_inbound_image(
        self, phone_e164: str, wamid: str, mime_type: str, image_bytes: bytes
    ) -> int: ...

    async def find_inbound_images_by_phone(
        self, phone_e164: str, limit: int = 100
    ) -> list[InboundImageEntry]: ...

    async def get_inbound_image(self, image_id: int) -> StoredInboundImage | None: ...

    # actor_wa_id is written RAW (no leading +, see core/order_actions.py). The unified chat
    # view resolves a thread from the NORMALIZED phone, so it must query with BOTH the normalized
    # and the raw/digits-only candidate keys -- hence a multi-key (ANY) lookup, not a single key.
    async def find_order_actions_by_wa_ids(
        self, wa_ids: list[str], limit: int = 100
    ) -> list[OrderActionEntry]: ...

    # Lookup keyed on the ORDER (plus action), across EVERY actor -- not the tapper's wa_ids. The
    # size-change one-edit-per-order guard must see a `started`/`ok` row no matter which authorised
    # phone (buyer vs shipping) wrote it, and must not be truncated away by a high-activity number's
    # 100-row actor window. Uses only existing columns (order_gid, action), no schema change.
    async def find_order_actions_by_order_gid(
        self, order_gid: str, action: str, limit: int = 100
    ) -> list[OrderActionEntry]: ...

    # Atomic single-edit claim for the pre-dispatch size change (security Medium #1). Inserts the
    # one `started` order_actions row for this order's size change and returns True ONLY for the
    # caller that inserted it; a concurrent/second tap gets False. Backed by the partial unique
    # index ux_order_actions_size_change_started (ON CONFLICT DO NOTHING). RAISES if the claim
    # cannot be made (e.g. the index is absent on an older DB) so the caller fails closed -- it must
    # never silently allow a second edit. One automatic size-edit attempt per order, ever.
    async def claim_size_edit(
        self, order_gid: str, actor_wa_id: str | None, source_wamid: str | None
    ) -> bool: ...

    # Distinct enumeration for the unified thread LIST: the list unions phones/wa_ids across all
    # three sources (conversations, outbound_messages, order_actions), so a customer who only ever
    # received an order confirmation (no conversation row) still surfaces as a thread. Each entry is
    # (identifier, latest_iso) ordered by MAX(created_at) DESC -- so the LIMIT keeps the most
    # RECENTLY-active customers (not a lexicographic slice) and the router can sort the union on the
    # real last-active stamp instead of treating these two sources as always-oldest.
    # `before` (an ISO-8601 stamp) is the keyset paging cursor: return only rows STRICTLY older than
    # it, so the admin thread list can fetch older pages without an OFFSET scan. `phone_like` is a
    # case-insensitive substring filter for server-side thread search by phone. Both default to None
    # (unbounded / unfiltered) so existing callers are unaffected.
    async def distinct_outbound_phones(
        self, limit: int = 100, *, before: str | None = None, phone_like: str | None = None
    ) -> list[tuple[str, str | None]]: ...

    async def distinct_order_action_wa_ids(
        self, limit: int = 100, *, before: str | None = None, phone_like: str | None = None
    ) -> list[tuple[str, str | None]]: ...

    # Server-side thread search over the order mirror: distinct (phone, latest_iso) for every order
    # whose order name (raw or the `tavas<digits>` normalized form) OR customer name matches `q`
    # (case-insensitive substring). Both the buyer's `o.phone` and `o.shipping_phone` are returned
    # (the same disclosure predicate find_mirrored_orders_by_phone uses). `before` pages the results
    # by MAX(order.updated_at) DESC, mirroring the recency ordering of the other list sources.
    async def search_order_phones(
        self, q: str, limit: int = 100, *, before: str | None = None
    ) -> list[tuple[str, str | None]]: ...

    # Atomically CLAIMS the returned orders: each is flipped out of 'cancel_requested' to a
    # transient in-progress state so two overlapping reconcile runs cannot both claim the same
    # order (and double-send cod_cancel). The caller must finalize each claimed order -- advance
    # it on success, or release it back to 'cancel_requested' on any skip/failure.
    async def orders_awaiting_cancel_reconcile(self, limit: int = 50) -> list[str]: ...

    # --- Order mirror sync (Shopify webhook -> Postgres, no live read-path change yet) ---

    async def upsert_customer(self, customer: Customer) -> None: ...

    async def upsert_order_mirror(self, order: Order) -> None: ...

    async def upsert_fulfillment(self, order_gid: str, fulfillment: Fulfillment) -> None: ...

    # --- RTO-aware delivery: parked delivery-confirmations + normalized shipment status ---

    # Records a 'delivered' shipment to re-check at due_at before messaging the customer.
    # Idempotent: ON CONFLICT (fulfillment_gid) DO NOTHING -- a second call for the same
    # fulfillment_gid must NOT change the stored due_at or phone_e164.
    async def record_pending_delivery_confirmation(
        self, *, fulfillment_gid: str, order_gid: str, phone_e164: str, due_at: datetime
    ) -> None: ...

    # Rows with state='pending' AND due_at <= now, ordered by due_at (earliest first), capped.
    async def due_delivery_confirmations(
        self, now: datetime, limit: int = 50
    ) -> list[PendingDeliveryConfirmation]: ...

    async def set_delivery_confirmation_state(self, fulfillment_gid: str, state: str) -> None: ...

    # Writes our OWN normalized shipment_status + cached ad2ship tracking snapshot onto a mirrored
    # fulfillment. shipment_status is FORWARD-ONLY (see STATUS_RANK in app.shopify.models): a lower
    # ranked write is ignored, and a stored terminal status (delivered|failure|rto) is never
    # changed -- but the tracking_* fields + checked_at ARE written unconditionally regardless.
    # Returns the status stored after the write (the higher-ranked of existing and new unless the
    # existing one is terminal), or None when the fulfillment gid is unknown.
    async def set_fulfillment_shipment_status(
        self,
        fulfillment_gid: str,
        shipment_status: str,
        *,
        tracking_city: str | None = None,
        tracking_hub: str | None = None,
        last_scan: str | None = None,
        expected_date: str | None = None,
        checked_at: datetime | None = None,
    ) -> str | None: ...

    # Stamp tracking_checked_at (our "ad2ship last polled" marker) WITHOUT touching shipment_status
    # or the tracking_* snapshot. Used when a poll yields nothing to store (ad2ship unreadable, or a
    # status anomaly we refuse to write) so the sweep does not re-fetch the row every hour and
    # starve real parcels -- yet it is retried once the recheck window elapses. No-op when the
    # fulfillment gid is unknown.
    async def touch_tracking_checked(self, fulfillment_gid: str, checked_at: datetime) -> None: ...

    async def customer_exists(self, gid: str) -> bool: ...

    async def get_mirrored_order(self, gid: str) -> Order | None: ...

    async def find_mirrored_order_by_name(self, raw_name: str) -> Order | None: ...

    async def find_mirrored_orders_by_phone(self, phone_e164: str) -> list[Order]: ...

    # Page-wide batched sibling of find_mirrored_orders_by_phone for the admin thread LIST, which
    # only needs each order's name + customer name (never line items / fulfillments -- the thread
    # DETAIL still calls the single-phone method for those). Groups results by the queried phone
    # (an order is listed under BOTH its o.phone and o.shipping_phone when either is in `phones`,
    # matching the single-phone OR predicate), capped at 10 orders per phone like the single-phone
    # method. Returned Order objects deliberately carry EMPTY line_items/fulfillments -- this is a
    # list-tailored read, not a full-order load. An empty `phones` returns {}.
    async def find_mirrored_orders_by_phones(self, phones: list[str]) -> dict[str, list[Order]]: ...

    # One-scalar "latest activity" signal for the admin chat cheap-poll (2026-08-29 egress work):
    # MAX(created_at) across this customer's outbound_messages / order_actions / inbound_images and
    # MAX(mirror-sync stamp) across their orders + fulfillments, in ONE round trip. `wa_ids` is the
    # raw+normalized actor-id candidate set (order_actions.actor_wa_id is written RAW). Returns the
    # single greatest timestamp, or None when this customer has no such activity. Resilient to the
    # inbound_images table being absent (pre-migration): that contribution degrades to nothing, the
    # rest of the signal still computes -- never raises for a missing optional table.
    async def latest_activity_for_phone(
        self, phone_e164: str, wa_ids: list[str]
    ) -> datetime | None: ...


class MessageStore(Protocol):
    """Dedupe authority for inbound Meta messages (sibling of processed_webhooks)."""

    async def record_if_new(self, message_id: str) -> bool: ...


@dataclass(frozen=True)
class MessageRetryInfo:
    """Retry state of an AI-reply message row, looked up by its current wamid. The messages-table
    sibling of OutboundRetryInfo (template sends). Consumed by the delivery-failure auto-retry
    resend logic: `id` re-targets the row for record_message_retry, `conversation_id`/`content` are
    the original reply it re-uses verbatim, `retry_count` is how many retry attempts have already
    been spent (the resend cap is checked against it)."""

    id: int
    conversation_id: int
    content: str
    retry_count: int


@dataclass(frozen=True)
class StoredMessage:
    role: str
    content: str
    created_at: str | None
    delivery_status: str | None = None
    sender: str | None = None
    # The messages-row id (message batching, 2026-12-02): the coordinator marks exactly these ids
    # answered and excludes them from the LLM history. Populated by every store read; defaulted so
    # keyword construction sites stay valid.
    id: int | None = None


class ConversationStore(Protocol):
    """Windowed chat history + handoff state per WhatsApp sender."""

    async def get_or_create(self, user_id: str) -> int: ...

    # Page-wide batched get_or_create for the admin thread LIST (2026-08-29 egress work):
    # materializes a conversation id for every user_id in ONE round trip (single ON CONFLICT
    # upsert), returning {user_id: conversation_id}. Same display-only semantics as get_or_create --
    # the conflict branch is a self-assignment, so an existing row's last_active_at is NOT bumped.
    # An empty list -> {}.
    async def get_or_create_batch(self, user_ids: list[str]) -> dict[str, int]: ...

    # Batched preview lookup for the admin thread LIST: the single most-recent message per user_id
    # (the single-row analogue of find_messages_by_user_id(..., limit=1)), in ONE round trip via
    # DISTINCT ON. A user_id with no messages is simply absent from the returned dict. Read-only --
    # never creates a conversation row. An empty list -> {}.
    async def last_messages_by_user_ids(self, user_ids: list[str]) -> dict[str, StoredMessage]: ...

    # Explicit "genuine customer activity just happened" bump. This is the ONLY place
    # last_active_at is written to now() after the row is first created -- get_or_create no longer
    # bumps on an already-existing row, so a display-only lookup (e.g. the admin thread list
    # materializing a thread_id) can call get_or_create without corrupting recency. No-op if the
    # conversation does not exist yet.
    async def touch(self, user_id: str) -> None: ...

    # Read-only reverse lookup: thread id -> the conversation's user_id (the normalized phone).
    # Returns None for an unknown id (the unified thread view maps that to a 404). MUST NOT create.
    async def get_user_id(self, conversation_id: int) -> str | None: ...

    # Genuinely read-only: unlike get_or_create, MUST NOT create a conversation row on a miss.
    # A miss (no conversation for this user_id) returns an empty list.
    async def find_messages_by_user_id(
        self, user_id: str, limit: int = 100
    ) -> list[StoredMessage]: ...

    # `before`/`phone_like` mirror the IngestStore list sources: `before` is the ISO keyset cursor
    # (rows strictly older than it), `phone_like` a case-insensitive user_id substring filter for
    # server-side search. Both default to None so existing callers are unaffected.
    async def recent_conversations(
        self, limit: int = 50, *, before: str | None = None, phone_like: str | None = None
    ) -> list[ConversationSummary]: ...

    # exclude_ids (message batching, 2026-12-02): ids of the batch being answered, which must not
    # also be replayed as history. Ordered oldest-first by (created_at, id).
    async def recent_messages(
        self, conversation_id: int, limit: int, exclude_ids: Sequence[int] = ()
    ) -> list[StoredMessage]: ...

    # Writes answered = true: a row stored through this method never needs a reply (assistant
    # replies, admin manual replies). Customer messages arrive through append_inbound instead.
    async def append_message(
        self, conversation_id: int, role: str, content: str, sender: str | None = None
    ) -> int: ...

    # --- Message arrival storage + burst batching (2026-12-02 spec) ---

    # Stores a customer (role='user') message the moment it arrives, answered = false, stamped
    # with the customer's send time when known (created_at) else the DB clock. Returns the id.
    async def append_inbound(
        self, conversation_id: int, content: str, created_at: datetime | None = None
    ) -> int: ...

    # role='user' AND NOT answered for this conversation, ordered by id (arrival order).
    async def unanswered_user_messages(self, conversation_id: int) -> list[StoredMessage]: ...

    # answered = true for exactly these ids. An empty sequence is a no-op.
    async def mark_answered(self, message_ids: Sequence[int]) -> None: ...

    # ONE atomic conditional UPDATE: takes the conversation's turn lease for `owner` until
    # `lease_until` if it is free or expired (turn_lease_until <= now). True = this caller leads.
    # `now`/`lease_until` are computed by the caller in Python (no SQL interval arithmetic).
    async def claim_turn(
        self, conversation_id: int, owner: str, now: datetime, lease_until: datetime
    ) -> bool: ...

    # Clears the lease only if `owner` still holds it (a late release never frees a successor's).
    async def release_turn(self, conversation_id: int, owner: str) -> None: ...

    # Attaches WhatsApp's message id to an already-persisted message row, once the actual send
    # (which happens AFTER persist_turn writes the row) succeeds and returns a wamid. No-op if the
    # message id doesn't exist (should not happen in practice, defensive only).
    async def set_message_wamid(self, message_id: int, wamid: str) -> None: ...

    # Sets delivery_status on a message row directly by its id (NOT by wamid, unlike
    # apply_message_delivery_status). Used when a send never produced a wamid at all -- e.g. a
    # manual admin reply whose WhatsApp send raised or returned not-ok -- so the row can be marked
    # "failed" and show the failed tick instead of a misleading grey "sent" tick. No ordering
    # guard: the caller sets a terminal state on a row it just created.
    async def set_message_delivery_status(self, message_id: int, status: str) -> None: ...

    # Applies a Meta delivery/read status update, found by wamid, through the ordering guard in
    # app.core.delivery_status. Returns one of three strings:
    #   "not_found"  -- no row has this wamid (try the outbound_messages table instead);
    #   "applied"    -- this call genuinely changed delivery_status (a forward transition or a
    #                   fresh 'failed');
    #   "unchanged"  -- a row was found but the ordering guard rejected the write (a duplicate or
    #                   regressive report, or an already-terminal 'failed' getting another
    #                   'failed').
    # The applied/unchanged distinction lets retry wiring fire only on a genuinely new 'failed',
    # never on a Meta-redelivered duplicate webhook (which would double-fire a retry).
    # error_code (see IngestStore.apply_outbound_delivery_status) is persisted to the messages
    # row's last_error_code via COALESCE only when the guarded write applies.
    async def apply_message_delivery_status(
        self, wamid: str, status: str, error_code: str | None = None
    ) -> str: ...

    # Looks up an AI-reply message row by its current wamid, returning its retry state
    # (id/conversation_id/content/retry_count) or None if no row carries this wamid. The
    # messages-table sibling of IngestStore.get_outbound_retry_info. Read-only.
    async def get_message_retry_info(self, wamid: str) -> MessageRetryInfo | None: ...

    # Records that a retry attempt was used. `new_wamid` non-None means the resend succeeded and
    # got a fresh wamid -- the row's wamid is updated to it and delivery_status reset to NULL (a
    # fresh send awaiting its own confirmation). `new_wamid` None means the resend attempt itself
    # could not be sent (or was suppressed by the kill switch) -- retry_count still increments,
    # but wamid/delivery_status are left as-is. Sibling of IngestStore.record_outbound_retry.
    async def record_message_retry(self, id: int, new_wamid: str | None) -> None: ...

    async def pause_until(self, conversation_id: int, until: datetime) -> None: ...

    async def get_paused_until(self, conversation_id: int) -> datetime | None: ...

    # Per-chat "No more AI" mute (owner decision 2026-12-13). A DEDICATED flag, deliberately NOT
    # reusing paused_until (a normal manual reply resets paused_until and would silently re-enable
    # the AI). While set, core/conversation.py's inbound free-text path returns silently -- no AI
    # reply and no case-open holding ack. Deterministic sends (order confirmation, proactive
    # shipping, safe button taps) never consult it. Cleared only by the explicit "Resume AI" action.
    async def set_ai_muted(self, conversation_id: int, muted: bool) -> None: ...

    async def get_ai_muted(self, conversation_id: int) -> bool: ...

    async def mark_handoff_attempted(self, conversation_id: int, at: datetime) -> None: ...

    async def get_handoff_attempted_at(self, conversation_id: int) -> datetime | None: ...

    # Admin "unread" tracking (2026-08-19). Stamps the moment the owner opened this thread in the
    # admin chat page -- called from GET /admin/conversations/{thread_id}, which fires both on
    # thread-open and on every 3s poll tick while that thread stays open, so "read on open" and
    # "stays read while viewing" both fall out of this one call site.
    async def mark_read(self, conversation_id: int, at: datetime) -> None: ...

    # Count of customer (role="user") messages strictly newer than this conversation's
    # last_read_at. Encapsulates the "since" comparison in the store so callers never read a
    # raw last_read_at themselves. A brand-new conversation (mark_read never called) has
    # last_read_at defaulted to its creation time (mirrors the Postgres column's DEFAULT now()),
    # so it starts at 0, not a flood of pre-existing history.
    async def count_unread_messages(self, conversation_id: int) -> int: ...

    # Page-wide batched count_unread_messages for the admin thread LIST (2026-08-29 egress work):
    # {conversation_id: unread_count} for every id, in ONE round trip. Ids with zero unread are
    # still present (value 0) so the caller never has to distinguish "no row" from "zero unread".
    # An empty list -> {}.
    async def count_unread_messages_batch(self, conversation_ids: list[int]) -> dict[int, int]: ...

    # Page-wide batched get_paused_until for the admin thread LIST: {conversation_id: paused_until}
    # for every id, in ONE round trip. A conversation with no pause maps to None. An empty list ->
    # {}.
    async def get_paused_until_batch(
        self, conversation_ids: list[int]
    ) -> dict[int, datetime | None]: ...

    # Page-wide batched get_ai_muted for the admin thread LIST: {conversation_id: ai_muted} for
    # every id, in ONE round trip. An id with no row (or not muted) maps to False, so the caller
    # never distinguishes "row absent" from "not muted". An empty list -> {}.
    async def get_ai_muted_batch(self, conversation_ids: list[int]) -> dict[int, bool]: ...

    # Cheap "has this thread changed" signal for the admin chat poll (2026-08-29 egress work): the
    # thread's user_id + MAX(messages.created_at) + paused_until + ai_muted in ONE round trip. None
    # means the conversation id does not exist (the endpoint maps that to 404). See ThreadActivity
    # for why paused_until/ai_muted are carried separately rather than folded into a GREATEST.
    async def thread_activity(self, conversation_id: int) -> ThreadActivity | None: ...


class ExchangeOrderConflict(Exception):
    """An exchange request already exists for this ``order_gid``.

    Raised by ``ExchangeStore.create`` when the ``ux_exchange_requests_active_order`` unique index
    (or the in-memory equivalent) rejects a second row for the same order, so a race between two
    concurrent creates surfaces as a typed conflict here rather than leaking an asyncpg
    ``UniqueViolationError`` to the caller."""

    def __init__(self, order_gid: str) -> None:
        super().__init__(f"an exchange request already exists for {order_gid}")
        self.order_gid = order_gid


class ExchangeStore(Protocol):
    """Size-exchange requests: create, look up by customer phone, advance status/tracking.

    See app/core/exchange_eligibility.py for the eligibility check that gates a create() call
    (enforced in app/agents/exchange.py, not here -- this store trusts its caller, same as
    every other store in this codebase).
    """

    async def create(
        self,
        order_gid: str,
        order_name: str,
        phone_e164: str,
        requested_size: str,
    ) -> ExchangeRequest: ...

    async def list_for_phone(self, phone_e164: str) -> list[ExchangeRequest]: ...

    # The single exchange request for one order, regardless of phone or status (the unique index is
    # on order_gid alone). Used by the admin "Start exchange" duplicate guard so an order already
    # under exchange by ANOTHER phone is still found, and to re-read the winner after a create race
    # loses on the unique index. None when the order has no exchange request.
    async def get_by_order_gid(self, order_gid: str) -> ExchangeRequest | None: ...

    # Page-wide batched list_for_phone for the admin thread LIST (2026-08-29 egress work):
    # {phone_e164: [ExchangeRequest, ...]} for every phone, in ONE round trip. A phone with no
    # exchange requests is absent from the dict. An empty list -> {}.
    async def list_for_phones(self, phones: list[str]) -> dict[str, list[ExchangeRequest]]: ...

    # One-scalar "latest exchange activity" signal for the admin chat cheap-poll: MAX(updated_at)
    # over this customer's exchange_requests (updated_at is bumped by set_status /
    # set_return_tracking_url / set_replacement_tracking_url, so a status change moves it), or None
    # when the customer has none. Folded into the thread's activity signature so an exchange-status
    # change refreshes an open thread.
    async def latest_activity_for_phone(self, phone_e164: str) -> datetime | None: ...

    async def get(self, id: int) -> ExchangeRequest | None: ...

    async def set_status(self, id: int, status: ExchangeStatus) -> None: ...

    async def set_return_tracking_url(self, id: int, url: str) -> None: ...

    async def set_replacement_tracking_url(self, id: int, url: str) -> None: ...

    # DPDP right-to-erasure: delete every exchange request for this phone (no FK cascade reaches
    # it). Dual-keyed on both the +E.164 and the raw (no-+) form, like the audit tables. Returns
    # the row count. In Postgres the erasure runs INSIDE PostgresIngestStore.delete_by_phone's
    # transaction (atomic with the rest); this method backs the in-memory store + any direct caller.
    async def delete_by_phone(self, phone_e164: str) -> int: ...


class CaseStore(Protocol):
    """Open support cases (a customer waiting for a human)."""

    async def open_case(
        self,
        conversation_id: int,
        phone_e164: str,
        category: CaseCategory,
        urgency: CaseUrgency,
        now: datetime,
    ) -> tuple[SupportCase, bool]: ...
    async def get_open(self, conversation_id: int) -> SupportCase | None: ...
    async def touch_customer(self, case_id: int, now: datetime, *, complaint: bool) -> None: ...
    async def mark_acked(self, case_id: int, now: datetime) -> None: ...
    async def record_human_reply(
        self, conversation_id: int, phone_e164: str, now: datetime
    ) -> None: ...
    async def claim_notification(self, case_id: int, kind: NotifyKind, now: datetime) -> bool: ...
    async def release_notification(self, case_id: int, kind: NotifyKind) -> None: ...
    async def list_open(self) -> list[SupportCase]: ...
    async def open_case_conversation_ids(self) -> set[int]: ...
    async def resolve(self, case_id: int, now: datetime, by: str) -> None: ...
    async def resolve_open_for_conversation(
        self, conversation_id: int, now: datetime, by: str
    ) -> bool: ...
    async def delete_by_phone(self, phone_e164: str) -> int: ...


class IntakeStore(Protocol):
    """Complaint intakes (evidence collected before a damaged/wrong-item handoff)."""

    async def start(
        self,
        conversation_id: int,
        phone_e164: str,
        kind: ComplaintKind,
        order_needed: bool,
        order_gid: str | None,
        order_name: str | None,
        now: datetime,
    ) -> tuple[ComplaintIntake, bool]: ...
    async def get(self, intake_id: int) -> ComplaintIntake | None: ...
    async def get_collecting(self, conversation_id: int) -> ComplaintIntake | None: ...
    async def save_progress(self, intake: ComplaintIntake) -> bool: ...
    async def mark_handed_over(self, intake_id: int, reason: HandOverReason) -> bool: ...
    async def reopen(self, intake_id: int) -> None: ...
    async def abandon(self, intake_id: int) -> None: ...
    async def link_case(self, intake_id: int, case_id: int) -> None: ...
    async def list_stalled(self, last_msg_before: datetime) -> list[ComplaintIntake]: ...
    async def latest_for_conversation(self, conversation_id: int) -> ComplaintIntake | None: ...
    async def delete_by_phone(self, phone_e164: str) -> int: ...


class MediaStore(Protocol):
    """Customer media recorded for complaints (complaint_media)."""

    async def record(
        self,
        conversation_id: int,
        phone_e164: str,
        intake_id: int | None,
        kind: MediaKind,
        wa_media_id: str,
        mime: str,
        now: datetime,
    ) -> int | None: ...
    async def get(self, media_id: int) -> ComplaintMedia | None: ...
    async def list_for_conversation(self, conversation_id: int) -> list[ComplaintMedia]: ...
    async def delete_by_phone(self, phone_e164: str) -> int: ...
