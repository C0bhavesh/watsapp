import json
from collections.abc import Collection, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any

from app.core.case_models import CaseCategory, CaseUrgency, NotifyKind, SupportCase
from app.core.delivery_status import should_apply_delivery_status
from app.core.exchange_models import ExchangeRequest, ExchangeStatus
from app.core.intake_models import (
    ComplaintIntake,
    ComplaintKind,
    ComplaintMedia,
    HandOverReason,
    MediaKind,
)
from app.core.notify_guard import FulfillmentNotifyState
from app.core.phone import validate_e164
from app.core.pincode_check import PincodeRow, is_pincode_prefix
from app.shopify.models import (
    LADDER_TERMINAL_STATES,
    Customer,
    Fulfillment,
    LineItem,
    Order,
    normalize_order_name,
    status_rank,
)
from app.store.base import (
    INLINE_TIMEOUT_REQUEUED_CODE,
    NEVER_SENT_EXPIRED_CODE,
    NEVER_SENT_MAX_AGE_MINUTES,
    STALE_PROCESSING_CODE,
    TRANSIT_SWEEP_EXCLUDED_STATES,
    V2_RESEND_LOOKBACK_DAYS,
    ConversationSummary,
    DeletionResult,
    DueAddressPrompt,
    DuePincodeWarning,
    ExchangeOrderConflict,
    InboundImageEntry,
    IngestResult,
    MappingUpsert,
    MappingView,
    MessageRetryInfo,
    OrderActionEntry,
    OutboundClaim,
    OutboundDraft,
    OutboundEntry,
    OutboundRetryInfo,
    OutboundView,
    PendingAddress,
    PendingDeliveryConfirmation,
    PincodeAlias,
    StoredInboundImage,
    StoredMessage,
    ThreadActivity,
    TransitCandidate,
    UncheckedPincode,
)
from app.store.postgres import MAX_MIRROR_FULFILLMENTS, _e164, _search_name_patterns


@dataclass
class _PincodeState:
    """Per-order pincode check / alert / warning state (the order_mappings pincode_* columns)."""

    status: str | None = None
    checked_at: datetime | None = None
    alerted_at: datetime | None = None
    warn_due_at: datetime | None = None
    warn_sent_at: datetime | None = None
    warn_skip_reason: str | None = None
    review_at: datetime | None = None
    address_failed_alerted_at: datetime | None = None


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    # Every stored stamp is tz-aware UTC; a NAIVE parse (e.g. an adversarial cursor like
    # "2026-01-01T00:00:00" with no offset) would raise TypeError on the `< cursor` comparisons in
    # the list-source queries. Normalize naive -> UTC so the comparison is always aware-vs-aware.
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt


def _fulfillment_update_wins(existing: Fulfillment, incoming: Fulfillment) -> bool:
    """Mirror the Postgres shopify_updated_at guard: a NULL stored stamp is always overwritable;
    otherwise the incoming write must carry a stamp >= the stored one (an incoming NULL loses),
    so a replayed older fulfillments/create can't revert good tracking."""
    stored = _parse_iso(existing.updated_at)
    if stored is None:
        return True
    incoming_ts = _parse_iso(incoming.updated_at)
    if incoming_ts is None:
        return False
    return incoming_ts >= stored


# A 'processing' row older than this is treated as abandoned by a dead invocation and expired to
# TERMINAL 'failed'/'stale_processing' (NOT re-claimed — an abandoned row's send outcome is unknown,
# so it must never be resent; mirrors the Postgres claim's `interval '10 minutes'`). There is no
# real concurrency in the in-memory store, but the staleness semantics must not regress behind
# Postgres's.
_PROCESSING_STALE = timedelta(minutes=10)

# Age ceiling (by created_at) past which a queued/processing row is expired to 'failed' instead of
# claimed — mirrors the Postgres claim's `interval '60 minutes'`. See NEVER_SENT_MAX_AGE_MINUTES.
_NEVER_SENT_MAX_AGE = timedelta(minutes=NEVER_SENT_MAX_AGE_MINUTES)

# Cap on the reminder sweep, mirroring the Postgres query's LIMIT. Bounds a single tick's work on
# the shared pool (matches the sibling capped reads: find_mappings_by_phone LIMIT 20, mirror LIMIT
# 10) — a leftover stale row is just picked up on the next tick.
_STALE_SWEEP_LIMIT = 25


@dataclass
class _MessageRow:
    """Mutable per-message state (id, wamid, delivery_status) tracked internally, exactly as
    ``_OutboundRow`` backs the frozen ``OutboundDraft``. The frozen ``StoredMessage`` is only the
    read-boundary VIEW (``_message_view``): it carries the public fields (role/content/created_at/
    delivery_status) and hides the internal id + wamid, mirroring how ``OutboundView`` hides the
    internal row's bookkeeping."""

    id: int
    role: str
    content: str
    created_at: str | None
    wamid: str | None
    delivery_status: str | None
    # Count of delivery-failure retry attempts spent on this AI reply (the in-memory analogue of
    # messages.retry_count). record_message_retry increments it; the resend cap is checked against
    # it. Defaulted so the existing append_message construction site stays unchanged.
    retry_count: int = 0
    # Latest Meta delivery-failure error code captured from a 'failed' status (the in-memory
    # analogue of messages.last_error_code). Written by apply_message_delivery_status when a code
    # is present; no public view surfaces it. Defaulted so append_message stays unchanged.
    last_error_code: str | None = None
    # Display-only marker distinguishing a manually-typed admin reply from an AI-generated one.
    # Defaulted to None (AI) so the existing append_message construction site stays unchanged.
    sender: str | None = None
    # Message batching (2026-12-02): False only for a customer row stored at arrival by
    # append_inbound and not yet considered by a reply. Defaulted True so append_message rows
    # (assistant replies, admin replies, seeded history) never look unanswered -- the in-memory
    # analogue of the Postgres append_message writing answered = true explicitly.
    answered: bool = True


def _message_view(row: _MessageRow) -> StoredMessage:
    """Convert an internal mutable row to its frozen public view at the read boundary."""
    return StoredMessage(
        role=row.role,
        content=row.content,
        created_at=row.created_at,
        delivery_status=row.delivery_status,
        sender=row.sender,
        id=row.id,
    )


_MIN_TS = datetime.min.replace(tzinfo=UTC)


def _message_sort_key(row: _MessageRow) -> tuple[datetime, int]:
    """(created_at, id) -- mirrors the Postgres ORDER BY created_at, id. created_at can now be the
    customer's send time (append_inbound), so insertion order alone is no longer chronological, and
    two messages sent in the same second keep their arrival (id) order."""
    return (_parse_iso(row.created_at) or _MIN_TS, row.id)


@dataclass
class _OutboundRow:
    """Mutable per-row outbox state tracked alongside the frozen ``OutboundDraft``."""

    id: int
    state: str
    attempts: int
    last_error_code: str | None
    template_wamid: str | None
    # Latest Meta delivery/read status for the template send (None until a status webhook lands).
    # The in-memory analogue of outbound_messages.delivery_status.
    delivery_status: str | None
    # Stamp of the last state transition — the in-memory analogue of the Postgres `updated_at`
    # column. Used only to decide whether a 'processing' row is stale enough to reclaim.
    updated_at: datetime
    # Immutable enqueue time — the in-memory analogue of outbound_messages.created_at (never
    # re-stamped on a state transition, unlike updated_at). distinct_outbound_phones orders on it
    # so the recency ranking matches the Postgres MAX(created_at) DESC.
    created_at: datetime
    # Count of delivery-failure retry attempts spent on this send (the in-memory analogue of
    # outbound_messages.retry_count). record_outbound_retry increments it; the resend cap is
    # checked against it. Defaulted so the existing _enqueue construction site stays unchanged.
    retry_count: int = 0


class InMemoryConfigRepo:
    def __init__(self) -> None:
        self._data: dict[str, str] = {}
        self._knowledge: dict[str, str] = {}

    async def get(self, key: str) -> str | None:
        return self._data.get(key)

    async def get_many(self, keys: Sequence[str]) -> dict[str, str]:
        return {k: self._data[k] for k in keys if k in self._data}

    async def set(self, key: str, value: str) -> None:
        self._data[key] = value

    async def get_knowledge_override(self, kind: str) -> str | None:
        return self._knowledge.get(kind)

    async def set_knowledge_override(self, kind: str, content: str) -> None:
        self._knowledge[kind] = content

    async def get_knowledge_overrides(self, kinds: list[str]) -> dict[str, str | None]:
        return {k: self._knowledge.get(k) for k in kinds}

    async def bump_config_int(self, key: str) -> None:
        self._data[key] = str(int(self._data.get(key, "0")) + 1)


class InMemoryIngestStore:
    def __init__(self, exchanges: "InMemoryExchangeStore | None" = None) -> None:
        # Optional sibling exchange store (mirrors InMemoryMediaStore(intakes=, cases=)). Wired by
        # the Container so delete_by_phone can erase exchange_requests, which has no FK cascade in
        # Postgres and lives in a separate object in-memory. Most unit tests construct the store
        # bare, so this defaults to None (exchange count then reports 0, never raises).
        self._exchanges = exchanges
        self.webhooks: set[tuple[str, str]] = set()
        self.mappings: dict[str, MappingUpsert] = {}
        self.outbound: dict[str, OutboundDraft] = {}
        # Phase 5: outbox drain state kept parallel to the frozen drafts, plus per-order
        # status and an audit list. `self.outbound` stays a dict[str, OutboundDraft] so
        # existing assertions on it are unchanged.
        self._outbound_meta: dict[str, _OutboundRow] = {}
        self._outbound_by_id: dict[int, str] = {}
        self._outbound_next_id = 1
        self._customer_language: dict[str, str] = {}
        # The in-memory analogue of customer_language.updated_at (purge_older_than ages on it).
        self._customer_language_updated_at: dict[str, datetime] = {}
        self._mapping_status: dict[str, str] = {}
        # Creation timestamp per mapping — the in-memory analogue of order_mappings.created_at,
        # stamped once on first ingest (Postgres never resets it on ON CONFLICT DO UPDATE) and
        # surfaced as MappingView.created_at.
        self._mapping_created_at: dict[str, datetime] = {}
        # Last-write timestamp per mapping — the in-memory analogue of order_mappings.updated_at,
        # re-stamped now() on every ingest upsert and every set_mapping_status (mirrors Postgres'
        # `updated_at = now()`). find_stale_template_sent ages off THIS, not created_at, so a
        # mapping that only just became 'template_sent' (e.g. a backlog flush hours after ingest)
        # is NOT reminded instantly. tests backdate it to simulate an old template-sent order.
        self._mapping_updated_at: dict[str, datetime] = {}
        # Address-confirmation prompt state (the in-memory analogue of order_mappings'
        # address_due_at / address_sent_at / address_skip_reason) and the pending_address_changes
        # table (id -> (row, state); state is pending | used | superseded).
        self._address_due: dict[str, datetime] = {}
        self._address_finished: set[str] = set()  # sent or skipped: terminal
        self._pending_addresses: dict[int, tuple[PendingAddress, str]] = {}
        self._pending_next_id = 1
        # Pincode directory (pincode -> post-office rows) and alias table (id -> alias).
        self._pincode_dir: dict[str, list[PincodeRow]] = {}
        self._pincode_aliases: dict[int, PincodeAlias] = {}
        self._pincode_alias_next_id = 1
        self._pincode: dict[str, _PincodeState] = {}
        self.order_actions: list[dict[str, str | None]] = []
        self.customers: dict[str, Customer] = {}
        self.orders: dict[str, Order] = {}
        self.order_items: dict[str, tuple[LineItem, ...]] = {}
        # order_gid -> {fulfillment_gid: Fulfillment}. Keyed by fulfillment gid so a
        # fulfillments/update replaces the same shipment in place; the outer dict-of-dicts models
        # split shipments (several fulfillments per order). Kept separate from `self.orders` so it
        # survives an order re-mirror, exactly like the Postgres fulfillments table + FK.
        self.fulfillments: dict[str, dict[str, Fulfillment]] = {}
        # id -> (phone_e164, wamid, mime_type, bytes, created_at). A plain dict keyed by an
        # incrementing int id mirrors this class's other "_by_id" tables (e.g. _outbound_by_id).
        self._inbound_images: dict[int, tuple[str, str, str, bytes, datetime]] = {}
        self._inbound_images_next_id = 1
        # order_gid -> last mirror-write timestamp (the in-memory analogue of orders.synced_at /
        # fulfillments.updated_at, both stamped now() on every upsert in Postgres). Re-stamped on
        # every upsert_order_mirror AND upsert_fulfillment so latest_activity_for_phone can detect a
        # mirror refresh for this customer's orders, matching the Postgres MAX(synced_at) signal.
        self._order_mirror_synced_at: dict[str, datetime] = {}
        # fulfillment_gid -> parked delivery-confirmation (RTO-aware flow). Keyed by fulfillment_gid
        # so record_* is idempotent per shipment, mirroring the Postgres PRIMARY KEY. Kept separate
        # from `self.fulfillments` because a confirmation outlives (and is queried without) the
        # fulfillment mirror row, exactly like the Postgres table + its FK.
        self._pending_confirmations: dict[str, PendingDeliveryConfirmation] = {}

    async def ingest_order_created(
        self,
        webhook_id: str,
        topic: str,
        mapping: MappingUpsert,
        outbound: OutboundDraft | None,
    ) -> IngestResult:
        key = (webhook_id, topic)
        if key in self.webhooks:
            return IngestResult(duplicate=True, queued=False)
        self.webhooks.add(key)
        self.mappings[mapping.order_gid] = mapping
        self._mapping_created_at.setdefault(mapping.order_gid, datetime.now(UTC))
        self._mapping_updated_at[mapping.order_gid] = datetime.now(UTC)
        outbound_id = self._enqueue(outbound) if outbound is not None else None
        return IngestResult(
            duplicate=False, queued=outbound_id is not None, outbound_id=outbound_id
        )

    def _enqueue(self, outbound: OutboundDraft) -> int | None:
        """Queue one draft, idempotent on dedupe_key (mirrors Postgres ON CONFLICT DO NOTHING).

        Shared by ingest_order_created (original push) and enqueue_outbound (reminder re-queue) so
        the outbox bookkeeping (id, state, updated_at, id index) is created identically for both.
        Returns the new row's id, or None if the dedupe_key already existed (nothing queued).
        """
        if outbound.dedupe_key in self.outbound:
            return None
        self.outbound[outbound.dedupe_key] = outbound
        now = datetime.now(UTC)
        row = _OutboundRow(
            id=self._outbound_next_id,
            state="queued",
            attempts=0,
            last_error_code=None,
            template_wamid=None,
            delivery_status=None,
            updated_at=now,
            created_at=now,
        )
        self._outbound_meta[outbound.dedupe_key] = row
        self._outbound_by_id[row.id] = outbound.dedupe_key
        self._outbound_next_id += 1
        return row.id

    async def upsert_customer(self, customer: Customer) -> None:
        self.customers[customer.gid] = customer

    async def upsert_order_mirror(self, order: Order) -> None:
        # Normalize phones on write with the SAME `_e164` helper Postgres uses, so the two
        # IngestStore impls no longer diverge (delete_by_phone / lookups compare E.164). An
        # unparseable value is kept verbatim (degrade, don't discard).
        order = replace(
            order,
            phone=_e164(order.phone),
            shipping_phone=_e164(order.shipping_phone),
            billing_phone=_e164(order.billing_phone),
            customer=(
                replace(order.customer, phone=_e164(order.customer.phone))
                if order.customer is not None
                else None
            ),
        )
        if order.customer is not None:
            await self.upsert_customer(order.customer)
        self.orders[order.gid] = order
        self.order_items[order.gid] = order.line_items
        self._order_mirror_synced_at[order.gid] = datetime.now(UTC)
        # Persist any fulfillments the order carries (the backfill attaches them from the separate
        # live fetch); webhook-mirrored orders carry none so this is a no-op. The order row now
        # exists, so upsert_fulfillment's existence check passes and its guard applies.
        for fulfillment in order.fulfillments[:MAX_MIRROR_FULFILLMENTS]:
            await self.upsert_fulfillment(order.gid, fulfillment)

    async def upsert_fulfillment(self, order_gid: str, fulfillment: Fulfillment) -> None:
        # Skip a fulfillment for an order we have not mirrored -- parity with the Postgres FK
        # (fulfillments.order_gid REFERENCES orders(gid)), which would reject it. Never raises.
        if order_gid not in self.orders:
            return
        existing = self.fulfillments.get(order_gid, {}).get(fulfillment.gid)
        # Out-of-order-delivery guard, mirroring the Postgres shopify_updated_at WHERE clause.
        if existing is not None and not _fulfillment_update_wins(existing, fulfillment):
            return
        # delivered_at parity with the Postgres COALESCE: it is supplied ONLY by the live GraphQL
        # read (the REST webhook payload has no delivery date), so a winning webhook update carries
        # delivered_at=None. A delivery date is monotonic, so keep a previously captured one rather
        # than let the newer (webhook) write wipe it.
        if (
            existing is not None
            and fulfillment.delivered_at is None
            and existing.delivered_at is not None
        ):
            fulfillment = replace(fulfillment, delivered_at=existing.delivered_at)
        self.fulfillments.setdefault(order_gid, {})[fulfillment.gid] = fulfillment
        self._order_mirror_synced_at[order_gid] = datetime.now(UTC)

    async def record_pending_delivery_confirmation(
        self, *, fulfillment_gid: str, order_gid: str, phone_e164: str, due_at: datetime
    ) -> None:
        # Idempotent on fulfillment_gid (mirrors the Postgres ON CONFLICT DO NOTHING): a second
        # record for the same shipment must NOT reset due_at / phone_e164 / state.
        if fulfillment_gid in self._pending_confirmations:
            return
        self._pending_confirmations[fulfillment_gid] = PendingDeliveryConfirmation(
            fulfillment_gid=fulfillment_gid,
            order_gid=order_gid,
            phone_e164=phone_e164,
            due_at=due_at,
            state="pending",
        )

    async def due_delivery_confirmations(
        self, now: datetime, limit: int = 50
    ) -> list[PendingDeliveryConfirmation]:
        due = [
            row
            for row in self._pending_confirmations.values()
            if row.state == "pending" and row.due_at <= now
        ]
        due.sort(key=lambda r: r.due_at)  # earliest first, mirroring ORDER BY due_at
        return due[:limit]

    async def set_delivery_confirmation_state(self, fulfillment_gid: str, state: str) -> None:
        row = self._pending_confirmations.get(fulfillment_gid)
        if row is not None:
            self._pending_confirmations[fulfillment_gid] = replace(row, state=state)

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
    ) -> str | None:
        # Locate the mirrored fulfillment by its gid across all orders (None if absent). The
        # shipment_status write is forward-only -- a terminal stored state or a higher-ranked one
        # is never regressed -- but the tracking_* snapshot + checked_at are written
        # unconditionally (COALESCE semantics: a None argument leaves the stored value untouched).
        # Mirrors the Postgres CASE + COALESCE.
        for order_gid, fmap in self.fulfillments.items():
            existing = fmap.get(fulfillment_gid)
            if existing is None:
                continue
            keep_existing = existing.shipment_status in LADDER_TERMINAL_STATES or (
                status_rank(existing.shipment_status) > status_rank(shipment_status)
            )
            new_status = existing.shipment_status if keep_existing else shipment_status
            fmap[fulfillment_gid] = replace(
                existing,
                shipment_status=new_status,
                tracking_city=(
                    tracking_city if tracking_city is not None else existing.tracking_city
                ),
                tracking_hub=(tracking_hub if tracking_hub is not None else existing.tracking_hub),
                tracking_last_scan=(
                    last_scan if last_scan is not None else existing.tracking_last_scan
                ),
                tracking_expected_date=(
                    expected_date if expected_date is not None else existing.tracking_expected_date
                ),
                tracking_checked_at=(
                    checked_at.isoformat()
                    if checked_at is not None
                    else existing.tracking_checked_at
                ),
            )
            self._order_mirror_synced_at[order_gid] = datetime.now(UTC)
            return new_status
        return None

    async def touch_tracking_checked(self, fulfillment_gid: str, checked_at: datetime) -> None:
        # Stamp only tracking_checked_at; leave shipment_status and the tracking_* snapshot as-is.
        for fmap in self.fulfillments.values():
            existing = fmap.get(fulfillment_gid)
            if existing is None:
                continue
            fmap[fulfillment_gid] = replace(existing, tracking_checked_at=checked_at.isoformat())
            return

    def _with_fulfillments(self, order: Order | None) -> Order | None:
        if order is None:
            return None
        stored = self.fulfillments.get(order.gid)
        if not stored:
            return order
        # Match Postgres' ORDER BY created_at NULLS LAST, gid so fulfillments[-1] is the NEWEST
        # parcel on both backends (the admin picker's choose_fulfillment relies on this order).
        ordered = sorted(
            stored.values(), key=lambda f: (f.created_at is None, f.created_at or "", f.gid)
        )
        return replace(order, fulfillments=tuple(ordered))

    async def customer_exists(self, gid: str) -> bool:
        return gid in self.customers

    async def get_mirrored_order(self, gid: str) -> Order | None:
        return self._with_fulfillments(self.orders.get(gid))

    async def find_mirrored_order_by_name(self, raw_name: str) -> Order | None:
        name = normalize_order_name(raw_name)
        for order in self.orders.values():
            if order.name == name:
                return self._with_fulfillments(order)
        return None

    async def find_mirrored_orders_by_phone(self, phone_e164: str) -> list[Order]:
        # Q16 (docs/FR/client-decisions-all.md, ANSWERED 2026-08-12): this chat-Q&A lookup matches
        # the buyer's own `o.phone` OR its `o.shipping_phone`. The store's Shopflo checkout often
        # leaves the order's top-level phone empty while the shipping contact number is reliably
        # present (the order-confirmation push falls back to it for the same reason), so o.phone
        # alone would miss many real orders. Still NARROWER than delete_by_phone's three-column
        # erasure predicate — billing stays excluded (never asked for), erasure and disclosure have
        # different safety directions.
        # Cap matches the Postgres impl (10) so the two do not silently diverge; no ordering
        # requirement here since this store is test/dev-only.
        matches = [o for o in self.orders.values() if phone_e164 in (o.phone, o.shipping_phone)]
        return [self._with_fulfillments(o) or o for o in matches[:10]]

    async def find_mirrored_orders_by_phones(self, phones: list[str]) -> dict[str, list[Order]]:
        # Batched sibling of find_mirrored_orders_by_phone for the admin thread LIST. Groups by the
        # queried phone (an order is listed under BOTH its o.phone and o.shipping_phone when either
        # is in `phones`, matching the single-phone OR predicate), capped at 10 per phone. Returned
        # orders carry no fulfillments/line-items -- the list only reads name + customer.
        wanted = set(phones)
        result: dict[str, list[Order]] = {}
        for order in self.orders.values():
            for key in {order.phone, order.shipping_phone} & wanted:
                if key is None:
                    continue
                bucket = result.setdefault(key, [])
                if len(bucket) < 10:
                    bucket.append(order)
        return result

    async def latest_activity_for_phone(
        self, phone_e164: str, wa_ids: list[str]
    ) -> datetime | None:
        # In-memory analogue of the single-scalar activity signal: MAX(created_at) across this
        # customer's outbound sends, button taps, inbound images, plus the mirror-write stamp for
        # any of their orders. Parses the isoformat stamps that some tables store as strings.
        candidates: list[datetime] = []
        for key, draft in self.outbound.items():
            if draft.phone_e164 == phone_e164:
                candidates.append(self._outbound_meta[key].created_at)
        wa_set = set(wa_ids)
        for row in self.order_actions:
            if row.get("actor_wa_id") in wa_set:
                created = _parse_iso(row.get("created_at"))
                if created is not None:
                    candidates.append(created)
        for _phone, _wamid, _mime, _bytes, created_at in self._inbound_images.values():
            if _phone == phone_e164:
                candidates.append(created_at)
        for gid, order in self.orders.items():
            if phone_e164 in (order.phone, order.shipping_phone):
                synced = self._order_mirror_synced_at.get(gid)
                if synced is not None:
                    candidates.append(synced)
        return max(candidates) if candidates else None

    async def recent_mappings(self, limit: int) -> list[MappingView]:
        views = [
            MappingView(
                order_gid=m.order_gid,
                order_name=m.order_name,
                phone_e164=m.phone_e164,
                status=self._mapping_status.get(m.order_gid, "pending"),
                is_cod=m.is_cod,
                created_at=None,
            )
            for m in self.mappings.values()
        ]
        return list(reversed(views))[:limit]

    async def recent_outbound(self, limit: int) -> list[OutboundView]:
        views = [
            OutboundView(
                dedupe_key=o.dedupe_key,
                state=self._outbound_meta[key].state,
                kind=o.kind,
                phone_e164=o.phone_e164,
                attempts=self._outbound_meta[key].attempts,
                last_error_code=self._outbound_meta[key].last_error_code,
                created_at=None,
                delivery_status=self._outbound_meta[key].delivery_status,
            )
            for key, o in self.outbound.items()
        ]
        return list(reversed(views))[:limit]

    async def find_mappings_by_phone(self, phone_e164: str, limit: int = 20) -> list[MappingView]:
        matches = [m for m in self.mappings.values() if m.phone_e164 == phone_e164]
        views = [
            MappingView(
                order_gid=m.order_gid,
                order_name=m.order_name,
                phone_e164=m.phone_e164,
                status=self._mapping_status.get(m.order_gid, "pending"),
                is_cod=m.is_cod,
                created_at=None,
            )
            for m in matches
        ]
        return list(reversed(views))[:limit]

    async def find_outbound_by_phone(
        self, phone_e164: str, limit: int = 100
    ) -> list[OutboundEntry]:
        matches = [
            (dedupe_key, draft)
            for dedupe_key, draft in self.outbound.items()
            if draft.phone_e164 == phone_e164
        ]
        return [
            OutboundEntry(
                dedupe_key=dedupe_key,
                kind=draft.kind,
                state=self._outbound_meta[dedupe_key].state,
                payload_json=draft.payload_json,
                created_at=self._outbound_meta[dedupe_key].updated_at.isoformat(),
                delivery_status=self._outbound_meta[dedupe_key].delivery_status,
            )
            for dedupe_key, draft in matches[-limit:]
        ]

    async def templates_sent_by_phones(self, phones: list[str]) -> dict[str, list[str]]:
        # {phone_e164: sorted distinct template names} across ACTUALLY-sent rows (state == 'sent',
        # mirroring find_last_v2_outbound's "went out" check). See the ExchangeStore.list_for_phones
        # sibling and the IngestStore protocol docstring. A phone with no sent template is absent.
        if not phones:
            return {}
        wanted = set(phones)
        grouped: dict[str, set[str]] = {}
        for dedupe_key, draft in self.outbound.items():
            if draft.phone_e164 not in wanted:
                continue
            if self._outbound_meta[dedupe_key].state != "sent":
                continue
            try:
                data = json.loads(draft.payload_json)
            except (ValueError, TypeError):
                continue
            name = data.get("template") if isinstance(data, dict) else None
            if not isinstance(name, str):
                continue
            grouped.setdefault(draft.phone_e164, set()).add(name)
        return {phone: sorted(names) for phone, names in grouped.items()}

    async def save_inbound_image(
        self, phone_e164: str, wamid: str, mime_type: str, image_bytes: bytes
    ) -> int:
        image_id = self._inbound_images_next_id
        self._inbound_images_next_id += 1
        self._inbound_images[image_id] = (
            phone_e164,
            wamid,
            mime_type,
            image_bytes,
            datetime.now(UTC),
        )
        return image_id

    async def find_inbound_images_by_phone(
        self, phone_e164: str, limit: int = 100
    ) -> list[InboundImageEntry]:
        matches = [
            (image_id, mime_type, created_at)
            for image_id, (
                phone,
                _wamid,
                mime_type,
                _bytes,
                created_at,
            ) in self._inbound_images.items()
            if phone == phone_e164
        ]
        return [
            InboundImageEntry(id=image_id, mime_type=mime_type, created_at=created_at.isoformat())
            for image_id, mime_type, created_at in matches[-limit:]
        ]

    async def get_inbound_image(self, image_id: int) -> StoredInboundImage | None:
        row = self._inbound_images.get(image_id)
        if row is None:
            return None
        phone_e164, _wamid, mime_type, image_bytes, _created_at = row
        return StoredInboundImage(phone_e164=phone_e164, mime_type=mime_type, bytes=image_bytes)

    async def find_order_actions_by_wa_ids(
        self, wa_ids: list[str], limit: int = 100
    ) -> list[OrderActionEntry]:
        candidates = set(wa_ids)
        matches = [row for row in self.order_actions if row.get("actor_wa_id") in candidates]
        return [
            OrderActionEntry(
                order_gid=str(row["order_gid"]),
                action=str(row["action"]),
                result=str(row["result"]),
                created_at=row.get("created_at"),
            )
            for row in matches[-limit:]
        ]

    async def find_order_actions_by_order_gid(
        self, order_gid: str, action: str, limit: int = 100
    ) -> list[OrderActionEntry]:
        matches = [
            row
            for row in self.order_actions
            if row.get("order_gid") == order_gid and row.get("action") == action
        ]
        return [
            OrderActionEntry(
                order_gid=str(row["order_gid"]),
                action=str(row["action"]),
                result=str(row["result"]),
                created_at=row.get("created_at"),
                detail=row.get("user_errors_json"),
            )
            for row in matches[-limit:]
        ]

    async def claim_size_edit(
        self, order_gid: str, actor_wa_id: str | None, source_wamid: str | None
    ) -> bool:
        # Mimics the Postgres partial unique index (ux_order_actions_size_change_started): at most
        # one `started` size-change row per order. The check-and-append has no await between the
        # two statements, so concurrent callers (asyncio.gather) are serialised -- exactly one wins.
        already = any(
            row.get("order_gid") == order_gid
            and row.get("action") == "size_change_requested"
            and row.get("result") == "started"
            for row in self.order_actions
        )
        if already:
            return False
        self.order_actions.append(
            {
                "order_gid": order_gid,
                "action": "size_change_requested",
                "actor_wa_id": actor_wa_id,
                "source_wamid": source_wamid,
                "result": "started",
                "user_errors_json": None,
                "created_at": datetime.now(UTC).isoformat(),
            }
        )
        return True

    async def distinct_outbound_phones(
        self, limit: int = 100, *, before: str | None = None, phone_like: str | None = None
    ) -> list[tuple[str, str | None]]:
        # Recency-ordered (MAX(created_at) DESC) to mirror the Postgres impl: the LIMIT must keep
        # the most-recently-active phones, not an insertion/lexicographic-first slice. Insertion
        # order alone is not enough -- a test (or a real re-enqueue) can produce phones whose newest
        # outbound is not their first, so group by phone taking the latest created_at, then sort.
        # `before` (keyset cursor) drops phones whose latest stamp is not strictly older;
        # `phone_like` is a case-insensitive substring filter for server-side thread search.
        cursor = _parse_iso(before)
        needle = phone_like.lower() if phone_like else None
        latest: dict[str, datetime] = {}
        for key, draft in self.outbound.items():
            if needle is not None and needle not in draft.phone_e164.lower():
                continue
            created = self._outbound_meta[key].created_at
            if draft.phone_e164 not in latest or created > latest[draft.phone_e164]:
                latest[draft.phone_e164] = created
        ordered = sorted(
            (kv for kv in latest.items() if cursor is None or kv[1] < cursor),
            key=lambda kv: kv[1],
            reverse=True,
        )
        return [(phone, ts.isoformat()) for phone, ts in ordered[:limit]]

    async def distinct_order_action_wa_ids(
        self, limit: int = 100, *, before: str | None = None, phone_like: str | None = None
    ) -> list[tuple[str, str | None]]:
        # Same recency ordering as the Postgres impl (MAX(created_at) DESC). order_actions rows
        # carry an ISO created_at string; compare as datetimes (a zero-microsecond stamp serializes
        # shorter, so a naive string compare could misorder). None wa_id / bad stamp is skipped.
        # `before`/`phone_like` mirror distinct_outbound_phones (keyset cursor + search substring).
        cursor = _parse_iso(before)
        needle = phone_like.lower() if phone_like else None
        latest: dict[str, datetime] = {}
        for row in self.order_actions:
            wa_id = row.get("actor_wa_id")
            created = _parse_iso(row.get("created_at"))
            if not isinstance(wa_id, str) or created is None:
                continue
            if needle is not None and needle not in wa_id.lower():
                continue
            if wa_id not in latest or created > latest[wa_id]:
                latest[wa_id] = created
        ordered = sorted(
            (kv for kv in latest.items() if cursor is None or kv[1] < cursor),
            key=lambda kv: kv[1],
            reverse=True,
        )
        return [(wa_id, ts.isoformat()) for wa_id, ts in ordered[:limit]]

    async def search_order_phones(
        self, q: str, limit: int = 100, *, before: str | None = None
    ) -> list[tuple[str, str | None]]:
        # Server-side thread search over the order mirror (see
        # base.IngestStore.search_order_phones): match order name (raw or `tavas<digits>`
        # normalized) OR customer name, case-insensitive.
        cursor = _parse_iso(before)
        patterns = _search_name_patterns(q)
        latest: dict[str, datetime | None] = {}

        def _consider(phone: str | None, when: datetime | None) -> None:
            if not phone:
                return
            if cursor is not None and (when is None or when >= cursor):
                return
            if phone not in latest:
                latest[phone] = when
                return
            existing = latest[phone]
            if when is not None and (existing is None or when > existing):
                latest[phone] = when

        for order in self.orders.values():
            haystacks = [order.name.lower()]
            if order.customer is not None:
                first = (order.customer.first_name or "").lower()
                last = (order.customer.last_name or "").lower()
                haystacks += [first, last, f"{first} {last}".strip()]
            if not any(p in h for p in patterns for h in haystacks):
                continue
            when = _parse_iso(order.updated_at)
            _consider(order.phone, when)
            _consider(order.shipping_phone, when)

        ordered = sorted(
            latest.items(),
            key=lambda kv: (kv[1] is not None, kv[1] or datetime.min.replace(tzinfo=UTC)),
            reverse=True,
        )
        return [
            (phone, when.isoformat() if when is not None else None)
            for phone, when in ordered[:limit]
        ]

    async def find_stale_template_sent(
        self, older_than_minutes: int, max_age_minutes: int
    ) -> list[MappingView]:
        # Q17: a mapping still at status 'template_sent' whose template was SENT between
        # `older_than_minutes` and `max_age_minutes` ago = the customer never tapped Confirm/Cancel
        # in the window. Anchored on updated_at (the template-sent moment), NOT created_at: a
        # backlog flushed hours after ingest would otherwise be reminded the instant it sends.
        # Bounded on both ends: the upper ceiling stops a historically-unanswered order (mappings
        # are kept indefinitely, client Q15) from being mass-reminded on first run. Capped +
        # ordered like the sibling reads (find_mappings_by_phone LIMIT 20 / mirror LIMIT 10).
        now = datetime.now(UTC)
        min_cutoff = now - timedelta(minutes=older_than_minutes)  # updated_at must be <= this
        max_cutoff = now - timedelta(minutes=max_age_minutes)  # updated_at must be > this
        rows: list[tuple[datetime, MappingView]] = []
        for gid, m in self.mappings.items():
            if self._mapping_status.get(gid, "pending") != "template_sent":
                continue
            if not m.is_cod:
                # Prepaid orders get a button-less template, so no Confirm/Cancel tap can ever
                # arrive -- a reminder would be pointless. Skip them (mirrors the Postgres
                # `AND is_cod = true` filter).
                continue
            updated = self._mapping_updated_at.get(gid)
            if updated is None or updated > min_cutoff or updated <= max_cutoff:
                continue
            rows.append(
                (
                    updated,
                    MappingView(
                        order_gid=m.order_gid,
                        order_name=m.order_name,
                        phone_e164=m.phone_e164,
                        status="template_sent",
                        is_cod=m.is_cod,
                        created_at=self._mapping_created_at[gid].isoformat(),
                    ),
                )
            )
        rows.sort(key=lambda r: r[0])
        return [view for _, view in rows[:_STALE_SWEEP_LIMIT]]

    async def find_outbound_by_dedupe_key(self, dedupe_key: str) -> OutboundDraft | None:
        return self.outbound.get(dedupe_key)

    async def find_outbound_by_dedupe_keys(
        self, dedupe_keys: list[str]
    ) -> dict[str, OutboundDraft]:
        # Batched sibling of find_outbound_by_dedupe_key: one lookup for the whole sweep, so the
        # reminder job never round-trips once per stale row (mirrors the mirror-order line-item
        # WHERE ... = ANY($1) batching).
        return {k: self.outbound[k] for k in dedupe_keys if k in self.outbound}

    async def enqueue_outbound(self, outbound: OutboundDraft) -> int | None:
        # `_enqueue` already returns the new row's id (or None on a dedupe_key conflict) --
        # `ingest_order_created` has relied on this since the ADR-001 inline-send amendment; this
        # method just needed to stop discarding that value.
        return self._enqueue(outbound)

    async def get_customer_language(self, phone_e164: str) -> str | None:
        return self._customer_language.get(phone_e164)

    async def set_customer_language(self, phone_e164: str, language: str) -> None:
        if language not in ("en", "hi"):
            raise ValueError("unsupported language")
        self._customer_language[phone_e164] = language
        self._customer_language_updated_at[phone_e164] = datetime.now(UTC)

    async def find_last_v2_outbound(self, phone_e164: str) -> OutboundDraft | None:
        newest: tuple[int, OutboundDraft] | None = None
        since = datetime.now(UTC) - timedelta(days=V2_RESEND_LOOKBACK_DAYS)
        for key, draft in self.outbound.items():
            meta = self._outbound_meta[key]
            if draft.phone_e164 != phone_e164 or meta.state != "sent" or meta.created_at < since:
                continue
            # Mirror Postgres: admin manual resends are excluded from the Hindi lang-switch replay
            # (their dedupe key carries the ORDER gid, not a fulfillment gid -- see the Postgres
            # find_last_v2_outbound comment).
            if draft.kind == "admin_template_resend":
                continue
            try:
                template = json.loads(draft.payload_json).get("template")
            except (ValueError, AttributeError):
                continue
            if not (isinstance(template, str) and template.startswith("v2_")):
                continue
            if newest is None or meta.id > newest[0]:
                newest = (meta.id, draft)
        return None if newest is None else newest[1]

    async def delete_by_phone(self, phone_e164: str) -> DeletionResult:
        # Defence in depth (DPDP gap c): validate the argument at the store boundary too, so any
        # caller bypassing the router's ErasureRequest regex cannot run a wildcard/empty erasure.
        validate_e164(phone_e164)
        removed_mappings = [gid for gid, m in self.mappings.items() if m.phone_e164 == phone_e164]
        for gid in removed_mappings:
            del self.mappings[gid]
            self._mapping_created_at.pop(gid, None)
            self._mapping_updated_at.pop(gid, None)
            self._address_due.pop(gid, None)
            self._address_finished.discard(gid)
            self._pincode.pop(gid, None)
        for pid in [
            p for p, (row, _) in self._pending_addresses.items() if row.phone_e164 == phone_e164
        ]:
            del self._pending_addresses[pid]
        removed_outbound = [key for key, o in self.outbound.items() if o.phone_e164 == phone_e164]
        for key in removed_outbound:
            meta = self._outbound_meta.pop(key, None)
            if meta is not None:
                self._outbound_by_id.pop(meta.id, None)
            del self.outbound[key]
        # Mirror tables: an order carries the number in any of three columns and its items
        # follow it (the Postgres FK cascades). A customer is matched on its own phone OR by
        # being linked from one of those orders — a Shopify customer resource usually has no
        # phone of its own (it lives on the shipping address), so the link is the only way to
        # reach the name/email/address of the ordinary COD customer.
        removed_orders = [
            gid
            for gid, o in self.orders.items()
            if phone_e164 in (o.phone, o.shipping_phone, o.billing_phone)
        ]
        linked_customer_gids = {
            o.customer.gid for gid in removed_orders if (o := self.orders[gid]).customer
        }
        for gid in removed_orders:
            del self.orders[gid]
            self.order_items.pop(gid, None)
            # Courier/AWB tracking for an erased customer must not survive (Postgres cascades
            # via the FK; the in-memory store has to pop it explicitly).
            self.fulfillments.pop(gid, None)
        removed_customers = [
            gid
            for gid, cust in self.customers.items()
            if cust.phone == phone_e164 or gid in linked_customer_gids
        ]
        for gid in removed_customers:
            del self.customers[gid]
        removed_images = [
            image_id
            for image_id, (phone, _w, _m, _b, _c) in self._inbound_images.items()
            if phone == phone_e164
        ]
        for image_id in removed_images:
            del self._inbound_images[image_id]
        removed_language = self._customer_language.pop(phone_e164, None) is not None
        self._customer_language_updated_at.pop(phone_e164, None)
        # order_actions.actor_wa_id is written RAW (no leading +, from event.wa_id); erasure binds
        # the normalized +E.164. Match BOTH forms (mirrors the Postgres ltrim() dual-key) so a
        # button-tap audit row keyed to the raw wa_id does not survive a right-to-erasure request.
        wa_candidates = {phone_e164, phone_e164.lstrip("+")}
        removed_actions = [
            row for row in self.order_actions if row.get("actor_wa_id") in wa_candidates
        ]
        self.order_actions = [
            row for row in self.order_actions if row.get("actor_wa_id") not in wa_candidates
        ]
        # exchange_requests has no FK cascade (Postgres deletes it inside this store's erasure
        # transaction); in-memory it lives in the sibling store, erased here when one is wired.
        removed_exchanges = (
            await self._exchanges.delete_by_phone(phone_e164) if self._exchanges is not None else 0
        )
        # No in-memory conversation/message store yet (Phase 4) -> those counts stay 0; there is
        # also no in-memory pending_actions store, so that count stays 0 (the Postgres impl covers
        # the real table).
        return DeletionResult(
            order_mappings=len(removed_mappings),
            outbound_messages=len(removed_outbound),
            conversations=0,
            messages=0,
            pending_actions=0,
            order_actions=len(removed_actions),
            exchange_requests=removed_exchanges,
            customers=len(removed_customers),
            orders=len(removed_orders),
            inbound_images=len(removed_images),
            customer_language=int(removed_language),
        )

    async def purge_older_than(self, cutoff: datetime) -> DeletionResult:
        # In-memory rows carry no created_at timestamp, so there is nothing to age out for most
        # tables here; the real age-based purge for those is the Postgres implementation. The
        # exceptions are inbound_images (created_at) and customer_language (updated_at), aged out
        # below.
        # order_mappings/outbound_messages are excluded from the age-based purge by design:
        # the client decided (round 3, 2026-08-06, client-decisions-all.md Q15) that
        # customer/order data is kept INDEFINITELY. Even once this store gains timestamps, do
        # NOT age those out here — only delete_by_phone (erasure-on-request) may remove them.
        removed_images = [
            image_id
            for image_id, (_p, _w, _m, _b, created_at) in self._inbound_images.items()
            if created_at < cutoff
        ]
        for image_id in removed_images:
            del self._inbound_images[image_id]
        old_language = [
            phone for phone, at in self._customer_language_updated_at.items() if at < cutoff
        ]
        for phone in old_language:
            self._customer_language.pop(phone, None)
            del self._customer_language_updated_at[phone]
        for pid in [
            p for p, (row, _) in self._pending_addresses.items() if row.expires_at < cutoff
        ]:
            del self._pending_addresses[pid]
        return DeletionResult(
            order_mappings=0,
            outbound_messages=0,
            conversations=0,
            messages=0,
            pending_actions=0,
            order_actions=0,
            inbound_images=len(removed_images),
            customer_language=len(old_language),
        )

    async def count_orders_by_phone(self, phone_e164: str) -> int:
        return len([m for m in self.mappings.values() if m.phone_e164 == phone_e164])

    # --- Phase 5: outbox drain + mutation audit + mapping status ---

    def _meta_by_id(self, id: int) -> _OutboundRow | None:
        key = self._outbound_by_id.get(id)
        return self._outbound_meta.get(key) if key is not None else None

    async def claim_queued_outbound(self, limit: int = 20) -> list[OutboundClaim]:
        # dict preserves insertion order -> oldest first, mirroring ORDER BY created_at.
        # Atomically flip each claimed row 'queued' -> 'processing' as it is returned, matching
        # the Postgres CTE claim's state transition so tests against either store agree (there is
        # no real concurrency to guard here, but the STATE must move so a claimed row is never
        # re-claimed by a later call and bump can move it back to 'queued' for a retry).
        # Also expire a 'processing' row abandoned by a dead invocation (older than the staleness
        # threshold) to TERMINAL 'failed'/'stale_processing' — NOT reclaimed: its send outcome is
        # unknown, so a resend could duplicate a message Meta already accepted. Mirrors the Postgres
        # predicate so this store does not regress behind it.
        now = datetime.now(UTC)
        # (1) Age ceiling backstop (mirrors the Postgres claim): a queued/processing row older than
        # the never-sent ceiling (by created_at) is EXPIRED to 'failed'/'never_sent_expired' without
        # sending, so a future claim run can never resurface and deliver an ancient message. Runs
        # first so an ancient 'processing' row becomes 'never_sent_expired', not 'stale_processing'.
        for meta in self._outbound_meta.values():
            if (
                meta.state in ("queued", "processing")
                and now - meta.created_at >= _NEVER_SENT_MAX_AGE
            ):
                meta.state = "failed"
                meta.last_error_code = NEVER_SENT_EXPIRED_CODE
                meta.updated_at = now
        # (2) Stale-processing expiry (owner decision 2026-12-11, mirrors the Postgres claim): a row
        # stuck 'processing' past the staleness threshold (by updated_at) — abandoned mid-send by a
        # killed invocation, or left behind by the cron drain's time budget — has an UNKNOWN
        # outcome, so it is marked TERMINAL 'failed'/'stale_processing' and NEVER reclaimed/resent
        # (a resend could duplicate a message Meta already accepted).
        for meta in self._outbound_meta.values():
            if meta.state == "processing" and now - meta.updated_at >= _PROCESSING_STALE:
                meta.state = "failed"
                meta.last_error_code = STALE_PROCESSING_CODE
                meta.updated_at = now
        claims: list[OutboundClaim] = []
        for key, draft in self.outbound.items():
            meta = self._outbound_meta[key]
            # Never claim a row past the age ceiling (the expiry loop above already flipped it to
            # 'failed'; this guard keeps the invariant explicit, mirroring the Postgres predicate).
            if now - meta.created_at >= _NEVER_SENT_MAX_AGE:
                continue
            # Claim ONLY genuinely 'queued' rows now — stale 'processing' rows were made terminal
            # above, not reclaimed (no stale-reclaim arm anymore).
            if meta.state != "queued":
                continue
            meta.state = "processing"
            meta.updated_at = now
            claims.append(
                OutboundClaim(
                    id=meta.id,
                    dedupe_key=key,
                    phone_e164=draft.phone_e164,
                    payload_json=draft.payload_json,
                    attempts=meta.attempts,
                    retry_count=meta.retry_count,
                )
            )
            if len(claims) >= limit:
                break
        return claims

    async def claim_outbound_by_id(self, id: int) -> OutboundClaim | None:
        # Atomically claim ONE specific row by id — the inline order-confirmation send path
        # (jobs.outbox_drain.send_inline_outbound) targets only the row it just created. Flip
        # 'queued' -> 'processing' exactly like claim_queued_outbound so a concurrent/backstop
        # run_outbox_drain can never also claim and double-send it. Returns None if the row is
        # missing or not 'queued' (already claimed/sent/suppressed) -> the caller sends nothing.
        # Unlike claim_queued_outbound this does NOT run the stale-processing expiry: the inline
        # path only ever targets a just-queued row, and stale expiry stays the drain claim's job.
        key = self._outbound_by_id.get(id)
        if key is None:
            return None
        meta = self._outbound_meta.get(key)
        if meta is None or meta.state != "queued":
            return None
        meta.state = "processing"
        meta.updated_at = datetime.now(UTC)
        draft = self.outbound[key]
        return OutboundClaim(
            id=meta.id,
            dedupe_key=key,
            phone_e164=draft.phone_e164,
            payload_json=draft.payload_json,
            attempts=meta.attempts,
            retry_count=meta.retry_count,
        )

    async def mark_outbound_sent(self, id: int, wamid: str | None) -> None:
        meta = self._meta_by_id(id)
        if meta is not None:
            meta.state = "sent"
            meta.template_wamid = wamid

    async def apply_outbound_delivery_status(
        self, wamid: str, status: str, error_code: str | None = None
    ) -> str:
        # Route a Meta delivery/read status by template_wamid. "not_found" means the wamid is not
        # in this table (try messages); "applied" means the ordering guard let the write through
        # (a genuine forward move or a fresh 'failed'); "unchanged" means the wamid IS here but the
        # guard rejected the write (a duplicate/regressive report). See base.py for the contract.
        # error_code is persisted (COALESCE semantics: only overwrite when non-None) alongside the
        # applied write, mirroring the Postgres UPDATE that only runs its SET when the guard passes.
        for meta in self._outbound_meta.values():
            if meta.template_wamid == wamid:
                if should_apply_delivery_status(meta.delivery_status, status):
                    meta.delivery_status = status
                    if error_code is not None:
                        meta.last_error_code = error_code
                    return "applied"
                return "unchanged"
        return "not_found"

    async def get_outbound_retry_info(self, wamid: str) -> OutboundRetryInfo | None:
        # Same lookup-by-template_wamid scan as apply_outbound_delivery_status. The draft carries
        # phone/payload; the mutable row carries id + retry_count.
        for key, meta in self._outbound_meta.items():
            if meta.template_wamid == wamid:
                draft = self.outbound[key]
                return OutboundRetryInfo(
                    id=meta.id,
                    phone_e164=draft.phone_e164,
                    payload_json=draft.payload_json,
                    retry_count=meta.retry_count,
                    last_error_code=meta.last_error_code,
                )
        return None

    async def record_outbound_retry(self, id: int, new_wamid: str | None) -> None:
        # Mirror the Postgres UPDATE: always increment retry_count; a non-None new_wamid means the
        # resend succeeded -> reassign the wamid and reset delivery_status to None (a fresh send
        # awaiting its own confirmation). A None new_wamid leaves wamid/delivery_status as-is.
        meta = self._meta_by_id(id)
        if meta is None:
            return
        meta.retry_count += 1
        if new_wamid is not None:
            meta.template_wamid = new_wamid
            meta.delivery_status = None

    async def mark_outbound_suppressed(self, id: int, code: str | None = None) -> None:
        meta = self._meta_by_id(id)
        if meta is not None:
            meta.state = "suppressed"
            if code is not None:
                meta.last_error_code = code

    async def requeue_inline_timeout_once(self, id: int) -> bool:
        # Mirrors the Postgres guarded UPDATE: only a 'processing' row never resent before.
        meta = self._meta_by_id(id)
        if meta is None or meta.state != "processing" or meta.retry_count != 0:
            return False
        meta.state = "queued"
        meta.retry_count = 1
        meta.last_error_code = INLINE_TIMEOUT_REQUEUED_CODE
        meta.updated_at = datetime.now(UTC)
        return True

    async def get_fulfillment_notify_state(
        self, fulfillment_gid: str
    ) -> FulfillmentNotifyState | None:
        for order_gid, fmap in self.fulfillments.items():
            fulfillment = fmap.get(fulfillment_gid)
            if fulfillment is None:
                continue
            order = self.orders.get(order_gid)
            confirmation = self._pending_confirmations.get(fulfillment_gid)
            return FulfillmentNotifyState(
                order_gid=order_gid,
                order_cancelled=order is not None and order.is_cancelled(),
                shipment_status=fulfillment.shipment_status,
                delivery_confirmation_state=confirmation.state if confirmation else None,
            )
        return None

    async def find_transit_candidates(
        self,
        *,
        shipped_after: datetime,
        checked_before: datetime,
        limit: int,
    ) -> list[TransitCandidate]:
        found: list[tuple[tuple[datetime, datetime], TransitCandidate]] = []
        for order_gid, fmap in self.fulfillments.items():
            order = self.orders.get(order_gid)
            if order is None or order.is_cancelled():
                continue
            for f in fmap.values():
                shipped_at = _parse_iso(f.created_at)
                if shipped_at is None or shipped_at < shipped_after:
                    continue
                if not f.tracking_number or f.shipment_status in TRANSIT_SWEEP_EXCLUDED_STATES:
                    continue
                checked = _parse_iso(f.tracking_checked_at)
                if checked is not None and checked >= checked_before:
                    continue
                if f.gid in self._pending_confirmations:
                    continue
                candidate = TransitCandidate(f.gid, order_gid, f.tracking_number, shipped_at)
                found.append(((checked or _MIN_TS, shipped_at), candidate))
        found.sort(key=lambda item: item[0])  # never-checked (_MIN_TS) first, like NULLS FIRST
        return [candidate for _key, candidate in found[:limit]]

    async def mark_outbound_undeliverable(self, id: int, code: str) -> None:
        meta = self._meta_by_id(id)
        if meta is not None:
            meta.state = "undeliverable"
            meta.last_error_code = code

    async def bump_outbound_attempt(self, id: int, code: str, max_attempts: int = 5) -> str:
        meta = self._meta_by_id(id)
        if meta is None:
            return "failed"  # unknown row -> terminal (never happens in practice)
        meta.attempts += 1
        meta.last_error_code = code
        if meta.attempts >= max_attempts:
            meta.state = "failed"
            return "failed"
        # A retryable failure moves the row 'processing' -> 'queued' so a later cron run can
        # re-claim it; it must NOT be left 'processing' (a lingering 'processing' row is never
        # re-sent — the claim's stale expiry turns it TERMINAL). This mirrors the Postgres bump's
        # explicit ELSE 'queued'.
        meta.state = "queued"
        return "queued"

    async def fail_outbound_if_processing(self, id: int, code: str) -> None:
        # Terminal 'processing' -> 'failed' write, guarded on the current state so it is a strict
        # no-op on any non-'processing' row (an already-'sent'/undeliverable/queued row is never
        # clobbered). Mirrors the Postgres `WHERE id = $1 AND state = 'processing'` guard.
        meta = self._meta_by_id(id)
        if meta is not None and meta.state == "processing":
            meta.state = "failed"
            meta.last_error_code = code
            meta.updated_at = datetime.now(UTC)

    async def release_skipped_outbound(self, ids: list[int]) -> None:
        # Put rows the cron drain CLAIMED but SKIPPED (per-run time budget expired before their
        # turn) back to 'queued' so the next run re-claims them -- each was never sent, so this is a
        # deferral, not a drop. Guarded on state == 'processing' so it never touches an attempted
        # row. Mirrors the Postgres `WHERE id = ANY(...) AND state = 'processing'` guard.
        for id in ids:
            meta = self._meta_by_id(id)
            if meta is not None and meta.state == "processing":
                meta.state = "queued"
                meta.updated_at = datetime.now(UTC)

    async def set_mapping_status(self, order_gid: str, status: str) -> None:
        self._mapping_status[order_gid] = status
        # Mirror Postgres' `updated_at = now()`: the transition to 'template_sent' (drain) is what
        # the reminder sweep ages off, so it must move the clock here too.
        self._mapping_updated_at[order_gid] = datetime.now(UTC)

    async def advance_mapping_status_from(
        self, order_gid: str, new_status: str, allowed_from: Collection[str]
    ) -> bool:
        if order_gid not in self.mappings:
            return False
        # Default 'pending' mirrors the Postgres NOT-NULL default (an existing mapping with no
        # explicit status entry is 'pending').
        if self._mapping_status.get(order_gid, "pending") not in allowed_from:
            return False
        self._mapping_status[order_gid] = new_status
        self._mapping_updated_at[order_gid] = datetime.now(UTC)
        return True

    async def set_address_due(self, order_gid: str, due_at: datetime) -> None:
        if order_gid not in self.mappings or order_gid in self._address_finished:
            return
        current = self._address_due.get(order_gid)
        self._address_due[order_gid] = due_at if current is None else min(current, due_at)

    async def find_due_address_prompts(
        self, now: datetime, limit: int = 25
    ) -> list[DueAddressPrompt]:
        due = sorted(
            (when, gid)
            for gid, when in self._address_due.items()
            if when <= now and gid not in self._address_finished and gid in self.mappings
        )
        return [
            DueAddressPrompt(gid, self.mappings[gid].phone_e164, when) for when, gid in due[:limit]
        ]

    async def finish_address_prompt(self, order_gid: str, skip_reason: str | None) -> None:
        self._address_finished.add(order_gid)

    async def find_unchecked_pincode(
        self, created_after: datetime | None, created_before: datetime | None, limit: int = 25
    ) -> list[UncheckedPincode]:
        rows = sorted(
            (
                (created, gid)
                for gid, created in self._mapping_created_at.items()
                if gid in self.mappings
                and (self._pincode.get(gid) or _PincodeState()).checked_at is None
                and (created_after is None or created >= created_after)
                and (created_before is None or created < created_before)
            ),
            reverse=True,
        )
        return [UncheckedPincode(gid, created) for created, gid in rows[:limit]]

    async def record_pincode_check(
        self, order_gid: str, status: str, now: datetime, warn_due_at: datetime | None
    ) -> None:
        if order_gid not in self.mappings:
            return
        state = self._pincode.setdefault(order_gid, _PincodeState())
        state.status = status
        state.checked_at = now
        if status in ("invalid", "state_mismatch"):
            state.warn_due_at = state.warn_due_at or warn_due_at
        else:
            state.warn_due_at = None

    async def claim_pincode_alert(self, order_gid: str, now: datetime) -> bool:
        if order_gid not in self.mappings:
            return False
        state = self._pincode.setdefault(order_gid, _PincodeState())
        if state.alerted_at is not None:
            return False
        state.alerted_at = now
        return True

    async def release_pincode_alert(self, order_gid: str) -> None:
        if (state := self._pincode.get(order_gid)) is not None:
            state.alerted_at = None

    async def find_due_pincode_warnings(
        self, now: datetime, limit: int = 25
    ) -> list[DuePincodeWarning]:
        due = sorted(
            (state.warn_due_at, gid)
            for gid, state in self._pincode.items()
            if state.warn_due_at is not None
            and state.warn_due_at <= now
            and state.warn_sent_at is None
            and state.warn_skip_reason is None
            and state.review_at is None
            and gid in self.mappings
            and self.mappings[gid].phone_e164 is not None
        )
        return [
            DuePincodeWarning(gid, phone, when)
            for when, gid in due[:limit]
            if (phone := self.mappings[gid].phone_e164) is not None
        ]

    async def finish_pincode_warning(self, order_gid: str, skip_reason: str | None) -> None:
        state = self._pincode.get(order_gid)
        if state is None:
            return
        if skip_reason is None:
            state.warn_sent_at = datetime.now(UTC)
            state.warn_skip_reason = None
        else:
            state.warn_sent_at = None
            state.warn_skip_reason = skip_reason

    async def mark_pincode_review(self, order_gid: str, now: datetime) -> None:
        state = self._pincode.get(order_gid)
        if state is not None and state.review_at is None:
            state.review_at = now

    async def claim_address_failed_alert(self, order_gid: str, now: datetime) -> bool:
        if order_gid not in self.mappings:
            return False
        state = self._pincode.setdefault(order_gid, _PincodeState())
        if state.address_failed_alerted_at is not None:
            return False
        state.address_failed_alerted_at = now
        return True

    async def release_address_failed_alert(self, order_gid: str) -> None:
        if (state := self._pincode.get(order_gid)) is not None:
            state.address_failed_alerted_at = None

    async def create_pending_address(
        self,
        order_gid: str,
        phone_e164: str,
        address_json: str,
        now: datetime,
        expires_at: datetime,
    ) -> int:
        for pid, (row, state) in list(self._pending_addresses.items()):
            if row.order_gid == order_gid and state == "pending":
                self._pending_addresses[pid] = (row, "superseded")
            if row.expires_at < now:
                del self._pending_addresses[pid]
        pid = self._pending_next_id
        self._pending_next_id += 1
        row = PendingAddress(pid, order_gid, phone_e164, address_json, expires_at)
        self._pending_addresses[pid] = (row, "pending")
        return pid

    async def consume_pending_address(
        self, pending_id: int, order_gid: str, phone_e164: str, now: datetime
    ) -> PendingAddress | None:
        entry = self._pending_addresses.get(pending_id)
        if entry is None:
            return None
        row, state = entry
        if (
            state != "pending"
            or row.order_gid != order_gid
            or row.phone_e164 != phone_e164
            or row.expires_at <= now
        ):
            return None
        self._pending_addresses[pending_id] = (row, "used")
        return row

    async def pincode_rows(self, pincode: str) -> list[PincodeRow]:
        return list(self._pincode_dir.get(pincode, []))

    async def pincode_prefix_state_codes(self, prefix: str) -> frozenset[str]:
        if not is_pincode_prefix(prefix):
            return frozenset()
        return frozenset(
            r.state_code
            for pincode, rows in self._pincode_dir.items()
            if pincode.startswith(prefix)
            for r in rows
        )

    async def pincode_directory_loaded(self) -> bool:
        return bool(self._pincode_dir)

    async def pincode_alias_names(self, pincode: str, districts: Sequence[str]) -> list[str]:
        wanted = set(districts)
        return [
            a.accepted_name
            for a in self._pincode_aliases.values()
            if (a.scope == "pincode" and a.key == pincode)
            or (a.scope == "district" and a.key in wanted)
        ]

    async def add_pincode_alias(self, scope: str, key: str, accepted_name: str) -> None:
        for a in self._pincode_aliases.values():
            if (a.scope, a.key, a.accepted_name) == (scope, key, accepted_name):
                return
        alias_id = self._pincode_alias_next_id
        self._pincode_alias_next_id += 1
        self._pincode_aliases[alias_id] = PincodeAlias(alias_id, scope, key, accepted_name)

    async def list_pincode_aliases(self, limit: int = 500) -> list[PincodeAlias]:
        return sorted(self._pincode_aliases.values(), key=lambda a: a.id, reverse=True)[:limit]

    async def delete_pincode_alias(self, alias_id: int) -> bool:
        return self._pincode_aliases.pop(alias_id, None) is not None

    async def replace_pincode_directory(self, rows: Sequence[PincodeRow]) -> int:
        rebuilt: dict[str, list[PincodeRow]] = {}
        for r in rows:
            rebuilt.setdefault(r.pincode, []).append(r)
        self._pincode_dir = rebuilt
        return len(rows)

    async def record_order_action(
        self,
        order_gid: str,
        action: str,
        actor_wa_id: str | None,
        source_wamid: str | None,
        result: str,
        user_errors_json: str | None,
    ) -> None:
        self.order_actions.append(
            {
                "order_gid": order_gid,
                "action": action,
                "actor_wa_id": actor_wa_id,
                "source_wamid": source_wamid,
                "result": result,
                "user_errors_json": user_errors_json,
                "created_at": datetime.now(UTC).isoformat(),
            }
        )

    async def get_mapping_phone(self, order_gid: str) -> str | None:
        mapping = self.mappings.get(order_gid)
        return mapping.phone_e164 if mapping is not None else None

    async def get_mapping_is_cod(self, order_gid: str) -> bool | None:
        mapping = self.mappings.get(order_gid)
        return mapping.is_cod if mapping is not None else None

    async def get_mapping_status(self, order_gid: str) -> str | None:
        if order_gid not in self.mappings:
            return None
        # Mirror the Postgres NOT-NULL default: an existing mapping with no explicit status is
        # 'pending' (same default find_stale_template_sent uses).
        return self._mapping_status.get(order_gid, "pending")

    async def orders_awaiting_cancel_reconcile(self, limit: int = 50) -> list[str]:
        # Atomic-claim parity with the Postgres impl: flip each returned order out of
        # 'cancel_requested' to the transient 'cancel_reconciling' state as it is claimed, so a
        # second call (a would-be overlapping reconcile run) never re-hands the same order and
        # cod_cancel is not double-sent. There is no real concurrency here, but the STATE must move
        # so the semantics do not regress behind Postgres. Also reclaim a 'cancel_reconciling' row
        # abandoned by a dead invocation once it is older than the 10-minute staleness threshold
        # (mirrors claim_queued_outbound), so a stranded transient row is not lost forever.
        now = datetime.now(UTC)
        claimed: list[str] = []
        for gid, status in self._mapping_status.items():
            is_stale = (
                status == "cancel_reconciling"
                and now - self._mapping_updated_at.get(gid, now) >= _PROCESSING_STALE
            )
            if status != "cancel_requested" and not is_stale:
                continue
            self._mapping_status[gid] = "cancel_reconciling"
            self._mapping_updated_at[gid] = now
            claimed.append(gid)
            if len(claimed) >= limit:
                break
        return claimed


class InMemoryMessageStore:
    def __init__(self) -> None:
        self.seen: set[str] = set()

    async def record_if_new(self, message_id: str) -> bool:
        if message_id in self.seen:
            return False
        self.seen.add(message_id)
        return True


class InMemoryConversationStore:
    def __init__(self) -> None:
        self._conversations: dict[str, int] = {}
        # Internal mutable rows (not the frozen StoredMessage): per-conversation ordered list, plus
        # id- and wamid-indexed lookups for O(1) set_message_wamid / delivery-status routing. Same
        # split as the outbound side (_outbound_meta + _outbound_by_id). Converted to the frozen
        # StoredMessage view only at the recent_messages / find_messages_by_user_id read boundary.
        self._messages: dict[int, list[_MessageRow]] = {}
        self._messages_by_id: dict[int, _MessageRow] = {}
        self._message_by_wamid: dict[str, _MessageRow] = {}
        self._message_next_id = 1
        self._paused_until: dict[int, datetime] = {}
        # Per-chat "No more AI" mute (owner decision 2026-12-13). A distinct primitive from
        # _paused_until: absent -> not muted (default False). Cleared only by set_ai_muted(False).
        self._ai_muted: dict[int, bool] = {}
        self._handoff_attempted_at: dict[int, datetime] = {}
        # Mirrors conversations.last_active_at. Stamped once at row creation (the Postgres column
        # DEFAULT now()); thereafter only touch() bumps it -- get_or_create on an already-existing
        # row must NOT bump (a display-only lookup like the admin thread list would otherwise
        # corrupt recency). Needed so recent_conversations can order threads by recency, same as
        # the Postgres index does.
        self._last_active_at: dict[int, datetime] = {}
        # Mirrors conversations.last_read_at (DEFAULT now() in Postgres). Stamped at row creation
        # so a brand-new thread starts with zero unread, exactly like the Postgres column default.
        self._last_read_at: dict[int, datetime] = {}
        # Turn lease (message batching, 2026-12-02): mirrors conversations.turn_owner /
        # turn_lease_until. claim_turn / release_turn are the only writers.
        self._turn_owner: dict[int, str] = {}
        self._turn_lease_until: dict[int, datetime] = {}
        self._next_id = 1

    async def get_or_create(self, user_id: str) -> int:
        # Not racy: this check-then-set has no `await` between the membership test and the
        # dict writes, so under asyncio's single-threaded cooperative scheduling no other
        # coroutine can run in between — there is no yield point for a concurrent
        # get_or_create(same user_id) call to interleave on. Safe without a lock.
        if user_id not in self._conversations:
            self._conversations[user_id] = self._next_id
            self._messages[self._next_id] = []
            # First-creation stamp only (mirrors the Postgres DEFAULT now()); an existing row is
            # left untouched so a display-only lookup never bumps recency.
            self._last_active_at[self._next_id] = datetime.now(UTC)
            self._last_read_at[self._next_id] = datetime.now(UTC)
            self._next_id += 1
        return self._conversations[user_id]

    async def touch(self, user_id: str) -> None:
        # Explicit recency bump for genuine customer activity. The only place last_active_at is
        # set to now() after row creation. No-op if the conversation does not exist yet.
        conversation_id = self._conversations.get(user_id)
        if conversation_id is not None:
            self._last_active_at[conversation_id] = datetime.now(UTC)

    async def get_or_create_batch(self, user_ids: list[str]) -> dict[str, int]:
        # Batched get_or_create: creates missing rows (display-only, so no recency bump on an
        # existing row -- same rule as get_or_create). Reuses get_or_create so the two cannot drift.
        result: dict[str, int] = {}
        for user_id in user_ids:
            result[user_id] = await self.get_or_create(user_id)
        return result

    async def last_messages_by_user_ids(self, user_ids: list[str]) -> dict[str, StoredMessage]:
        # Most-recent message per user_id (the single-row analogue of find_messages(..., limit=1)).
        # A user with no messages is absent from the dict; never creates a row.
        result: dict[str, StoredMessage] = {}
        for user_id in user_ids:
            conversation_id = self._conversations.get(user_id)
            if conversation_id is None:
                continue
            rows = self._ordered_rows(conversation_id)
            if rows:
                result[user_id] = _message_view(rows[-1])
        return result

    async def get_user_id(self, conversation_id: int) -> str | None:
        for user_id, conv_id in self._conversations.items():
            if conv_id == conversation_id:
                return user_id
        return None

    async def recent_messages(
        self, conversation_id: int, limit: int, exclude_ids: Sequence[int] = ()
    ) -> list[StoredMessage]:
        # exclude_ids: the batch being answered must not also appear as history (2026-12-02).
        excluded = set(exclude_ids)
        rows = [r for r in self._ordered_rows(conversation_id) if r.id not in excluded]
        return [_message_view(r) for r in rows[-limit:]]

    async def append_message(
        self, conversation_id: int, role: str, content: str, sender: str | None = None
    ) -> int:
        # Stamp created_at (Postgres stamps a real timestamp via the column default) so the two
        # implementations stay behaviorally equivalent for the chat-thread timeline ordering.
        row = _MessageRow(
            id=self._message_next_id,
            role=role,
            content=content,
            created_at=datetime.now(UTC).isoformat(),
            wamid=None,
            delivery_status=None,
            sender=sender,
        )
        self._message_next_id += 1
        self._messages.setdefault(conversation_id, []).append(row)
        self._messages_by_id[row.id] = row
        return row.id

    async def append_inbound(
        self, conversation_id: int, content: str, created_at: datetime | None = None
    ) -> int:
        # A customer message stored the moment it arrives (unanswered), stamped with the
        # customer's send time when known, else now -- mirrors the Postgres
        # COALESCE($3::timestamptz, now()).
        row = _MessageRow(
            id=self._message_next_id,
            role="user",
            content=content,
            created_at=(created_at or datetime.now(UTC)).isoformat(),
            wamid=None,
            delivery_status=None,
            answered=False,
        )
        self._message_next_id += 1
        self._messages.setdefault(conversation_id, []).append(row)
        self._messages_by_id[row.id] = row
        return row.id

    async def unanswered_user_messages(self, conversation_id: int) -> list[StoredMessage]:
        rows = [
            r
            for r in self._messages.get(conversation_id, [])
            if r.role == "user" and not r.answered
        ]
        return [_message_view(r) for r in sorted(rows, key=lambda r: r.id)]

    async def mark_answered(self, message_ids: Sequence[int]) -> None:
        for message_id in message_ids:
            row = self._messages_by_id.get(message_id)
            if row is not None:
                row.answered = True

    async def claim_turn(
        self, conversation_id: int, owner: str, now: datetime, lease_until: datetime
    ) -> bool:
        # Same predicate as the Postgres UPDATE: the row must exist, and the lease must be free
        # (turn_owner IS NULL) or expired (turn_lease_until <= now). No await between the check
        # and the write, so this is atomic under asyncio's cooperative scheduling.
        if conversation_id not in self._last_active_at:
            return False
        current = self._turn_owner.get(conversation_id)
        lease = self._turn_lease_until.get(conversation_id)
        if current is not None and not (lease is not None and lease <= now):
            return False
        self._turn_owner[conversation_id] = owner
        self._turn_lease_until[conversation_id] = lease_until
        return True

    async def release_turn(self, conversation_id: int, owner: str) -> None:
        if self._turn_owner.get(conversation_id) == owner:
            del self._turn_owner[conversation_id]
            self._turn_lease_until.pop(conversation_id, None)

    async def set_message_wamid(self, message_id: int, wamid: str) -> None:
        # Attach WhatsApp's message id to an already-persisted row (no-op if the id is unknown,
        # defensive only). Index it by wamid so the status-webhook routing is an O(1) lookup.
        row = self._messages_by_id.get(message_id)
        if row is not None:
            row.wamid = wamid
            self._message_by_wamid[wamid] = row

    async def set_message_delivery_status(self, message_id: int, status: str) -> None:
        # Set delivery_status directly by id (no wamid), mirroring set_message_wamid's by-id
        # lookup. Used for a send that never produced a wamid so the row can still be marked
        # "failed" (no-op if the id is unknown, defensive only).
        row = self._messages_by_id.get(message_id)
        if row is not None:
            row.delivery_status = status

    async def apply_message_delivery_status(
        self, wamid: str, status: str, error_code: str | None = None
    ) -> str:
        # Route a Meta delivery/read status by wamid. "not_found" means the wamid is not in this
        # table (try outbound_messages); "applied" means the ordering guard let the write through
        # (a genuine forward move or a fresh 'failed'); "unchanged" means the wamid IS here but the
        # guard rejected the write (a duplicate/regressive report). See base.py for the contract.
        # error_code is persisted (COALESCE: only overwrite when non-None) on the applied write.
        row = self._message_by_wamid.get(wamid)
        if row is None:
            return "not_found"
        if should_apply_delivery_status(row.delivery_status, status):
            row.delivery_status = status
            if error_code is not None:
                row.last_error_code = error_code
            return "applied"
        return "unchanged"

    async def get_message_retry_info(self, wamid: str) -> MessageRetryInfo | None:
        # Same lookup-by-wamid (O(1) via _message_by_wamid) as apply_message_delivery_status. The
        # mutable row carries id/content/retry_count; conversation_id is not stored on the row, so
        # resolve it from the per-conversation index. The messages-table sibling of
        # get_outbound_retry_info. Defense-in-depth: pin role='assistant' (mirrors the Postgres
        # impl) so a future change stamping an inbound wamid onto a user row can never be "resent".
        row = self._message_by_wamid.get(wamid)
        if row is None or row.role != "assistant":
            return None
        conversation_id = self._conversation_id_of(row.id)
        if conversation_id is None:
            return None
        return MessageRetryInfo(
            id=row.id,
            conversation_id=conversation_id,
            content=row.content,
            retry_count=row.retry_count,
        )

    async def record_message_retry(self, id: int, new_wamid: str | None) -> None:
        # Mirror the Postgres UPDATE: always increment retry_count; a non-None new_wamid means the
        # resend succeeded -> reassign the wamid (re-index it, dropping the old key) and reset
        # delivery_status to None (a fresh send awaiting its own confirmation). A None new_wamid
        # leaves wamid/delivery_status as-is. Sibling of record_outbound_retry.
        row = self._messages_by_id.get(id)
        if row is None:
            return
        row.retry_count += 1
        if new_wamid is not None:
            if row.wamid is not None:
                self._message_by_wamid.pop(row.wamid, None)
            row.wamid = new_wamid
            self._message_by_wamid[new_wamid] = row
            row.delivery_status = None

    def _ordered_rows(self, conversation_id: int) -> list[_MessageRow]:
        return sorted(self._messages.get(conversation_id, []), key=_message_sort_key)

    def _conversation_id_of(self, message_id: int) -> int | None:
        for conversation_id, rows in self._messages.items():
            if any(r.id == message_id for r in rows):
                return conversation_id
        return None

    async def find_messages_by_user_id(self, user_id: str, limit: int = 100) -> list[StoredMessage]:
        conversation_id = self._conversations.get(user_id)
        if conversation_id is None:
            return []
        return [_message_view(r) for r in self._ordered_rows(conversation_id)[-limit:]]

    async def recent_conversations(
        self, limit: int = 50, *, before: str | None = None, phone_like: str | None = None
    ) -> list[ConversationSummary]:
        # A conversation row with zero messages must never surface here -- a brand-new row created
        # by get_or_create's display-only lookup (e.g. a customer who only ever received an
        # outbound template, never sent one) picks up a creation-time stamp, not real activity.
        cursor = _parse_iso(before)
        needle = phone_like.lower() if phone_like else None
        with_messages = [
            (user_id, conv_id)
            for user_id, conv_id in self._conversations.items()
            if self._messages.get(conv_id)
            and (needle is None or needle in user_id.lower())
            and (
                cursor is None
                or ((active := self._last_active_at.get(conv_id)) is not None and active < cursor)
            )
        ]
        ordered = sorted(
            with_messages,
            key=lambda item: self._last_active_at.get(item[1], datetime.min.replace(tzinfo=UTC)),
            reverse=True,
        )
        summaries: list[ConversationSummary] = []
        for user_id, conv_id in ordered[:limit]:
            active = self._last_active_at.get(conv_id)
            summaries.append(
                ConversationSummary(
                    user_id=user_id,
                    last_active_at=active.isoformat() if active is not None else None,
                )
            )
        return summaries

    async def pause_until(self, conversation_id: int, until: datetime) -> None:
        self._paused_until[conversation_id] = until

    async def get_paused_until(self, conversation_id: int) -> datetime | None:
        return self._paused_until.get(conversation_id)

    async def get_paused_until_batch(
        self, conversation_ids: list[int]
    ) -> dict[int, datetime | None]:
        return {cid: self._paused_until.get(cid) for cid in conversation_ids}

    async def set_ai_muted(self, conversation_id: int, muted: bool) -> None:
        self._ai_muted[conversation_id] = muted

    async def get_ai_muted(self, conversation_id: int) -> bool:
        return self._ai_muted.get(conversation_id, False)

    async def get_ai_muted_batch(self, conversation_ids: list[int]) -> dict[int, bool]:
        return {cid: self._ai_muted.get(cid, False) for cid in conversation_ids}

    async def thread_activity(self, conversation_id: int) -> ThreadActivity | None:
        user_id = await self.get_user_id(conversation_id)
        if user_id is None:
            return None
        latest: datetime | None = None
        for row in self._messages.get(conversation_id, []):
            created = _parse_iso(row.created_at)
            if created is not None and (latest is None or created > latest):
                latest = created
        return ThreadActivity(
            user_id=user_id,
            latest_message_at=latest,
            paused_until=self._paused_until.get(conversation_id),
            ai_muted=self._ai_muted.get(conversation_id, False),
        )

    async def mark_handoff_attempted(self, conversation_id: int, at: datetime) -> None:
        self._handoff_attempted_at[conversation_id] = at

    async def get_handoff_attempted_at(self, conversation_id: int) -> datetime | None:
        return self._handoff_attempted_at.get(conversation_id)

    async def mark_read(self, conversation_id: int, at: datetime) -> None:
        self._last_read_at[conversation_id] = at

    async def count_unread_messages(self, conversation_id: int) -> int:
        last_read = self._last_read_at.get(conversation_id, datetime.min.replace(tzinfo=UTC))
        count = 0
        for row in self._messages.get(conversation_id, []):
            if row.role != "user":
                continue
            created = _parse_iso(row.created_at)
            if created is not None and created > last_read:
                count += 1
        return count

    async def count_unread_messages_batch(self, conversation_ids: list[int]) -> dict[int, int]:
        return {cid: await self.count_unread_messages(cid) for cid in conversation_ids}


class InMemoryExchangeStore:
    def __init__(self) -> None:
        self._rows: dict[int, ExchangeRequest] = {}
        self._next_id = 1

    async def create(
        self,
        order_gid: str,
        order_name: str,
        phone_e164: str,
        requested_size: str,
    ) -> ExchangeRequest:
        # Mirror the DB-level ``ux_exchange_requests_active_order`` unique index (one row per
        # order_gid): a second create for an order that already has one raises the typed conflict,
        # so the in-memory store behaves like Postgres for the admin duplicate/race guard.
        if any(r.order_gid == order_gid for r in self._rows.values()):
            raise ExchangeOrderConflict(order_gid)
        now = datetime.now(UTC).isoformat()
        row = ExchangeRequest(
            id=self._next_id,
            order_gid=order_gid,
            order_name=order_name,
            phone_e164=phone_e164,
            requested_size=requested_size,
            status="requested",
            requested_at=now,
            return_tracking_url=None,
            replacement_tracking_url=None,
            updated_at=now,
        )
        self._rows[row.id] = row
        self._next_id += 1
        return row

    async def list_for_phone(self, phone_e164: str) -> list[ExchangeRequest]:
        return [r for r in self._rows.values() if r.phone_e164 == phone_e164]

    async def get_by_order_gid(self, order_gid: str) -> ExchangeRequest | None:
        return next((r for r in self._rows.values() if r.order_gid == order_gid), None)

    async def list_for_phones(self, phones: list[str]) -> dict[str, list[ExchangeRequest]]:
        wanted = set(phones)
        result: dict[str, list[ExchangeRequest]] = {}
        for r in self._rows.values():
            if r.phone_e164 in wanted:
                result.setdefault(r.phone_e164, []).append(r)
        return result

    async def latest_activity_for_phone(self, phone_e164: str) -> datetime | None:
        stamps = [
            _parse_iso(r.updated_at) for r in self._rows.values() if r.phone_e164 == phone_e164
        ]
        present = [s for s in stamps if s is not None]
        return max(present) if present else None

    async def get(self, id: int) -> ExchangeRequest | None:
        return self._rows.get(id)

    async def set_status(self, id: int, status: ExchangeStatus) -> None:
        row = self._rows.get(id)
        if row is None:
            return
        self._rows[id] = replace(row, status=status, updated_at=datetime.now(UTC).isoformat())

    async def set_return_tracking_url(self, id: int, url: str) -> None:
        row = self._rows.get(id)
        if row is None:
            return
        self._rows[id] = replace(
            row, return_tracking_url=url, updated_at=datetime.now(UTC).isoformat()
        )

    async def set_replacement_tracking_url(self, id: int, url: str) -> None:
        row = self._rows.get(id)
        if row is None:
            return
        self._rows[id] = replace(
            row, replacement_tracking_url=url, updated_at=datetime.now(UTC).isoformat()
        )

    async def delete_by_phone(self, phone_e164: str) -> int:
        # DPDP erasure. Dual-keyed (+E.164 and raw no-+ form) like the audit tables, so a request
        # written under a non-canonical phone is still erased. Returns the deleted row count.
        validate_e164(phone_e164)  # reject "" / non-E.164 before matching (defence in depth)
        candidates = {phone_e164, phone_e164.lstrip("+")}
        doomed = [rid for rid, r in self._rows.items() if r.phone_e164 in candidates]
        for rid in doomed:
            del self._rows[rid]
        return len(doomed)


_NOTIFY_FIELD: dict[str, str] = {
    "alert": "alert_sent_at",
    "1h": "reminder_1h_at",
    "4h": "reminder_4h_at",
    "36h": "reminder_36h_at",
}


class InMemoryCaseStore:
    def __init__(self) -> None:
        self._cases: dict[int, SupportCase] = {}
        self._next_id = 1

    def _new(
        self,
        conversation_id: int,
        phone_e164: str,
        category: CaseCategory,
        urgency: CaseUrgency,
        now: datetime,
    ) -> SupportCase:
        case = SupportCase(
            id=self._next_id,
            conversation_id=conversation_id,
            phone_e164=phone_e164,
            category=category,
            urgency=urgency,
            status="open",
            opened_at=now,
            awaiting_human_since=now,
            last_customer_msg_at=now,
            last_human_reply_at=None,
            last_ack_at=None,
            alert_sent_at=None,
            reminder_1h_at=None,
            reminder_4h_at=None,
            reminder_36h_at=None,
            resolved_at=None,
            resolved_by=None,
        )
        self._cases[case.id] = case
        self._next_id += 1
        return case

    async def open_case(
        self,
        conversation_id: int,
        phone_e164: str,
        category: CaseCategory,
        urgency: CaseUrgency,
        now: datetime,
    ) -> tuple[SupportCase, bool]:
        existing = await self.get_open(conversation_id)
        if existing is not None:
            return existing, False
        return self._new(conversation_id, phone_e164, category, urgency, now), True

    async def get_open(self, conversation_id: int) -> SupportCase | None:
        for case in self._cases.values():
            if case.status == "open" and case.conversation_id == conversation_id:
                return case
        return None

    async def touch_customer(self, case_id: int, now: datetime, *, complaint: bool) -> None:
        case = self._cases.get(case_id)
        if case is None or case.status != "open":
            return
        if complaint and case.awaiting_human_since is None:
            self._cases[case_id] = replace(
                case,
                last_customer_msg_at=now,
                awaiting_human_since=now,
                reminder_1h_at=None,
                reminder_4h_at=None,
                reminder_36h_at=None,
            )
        else:
            self._cases[case_id] = replace(case, last_customer_msg_at=now)

    async def mark_acked(self, case_id: int, now: datetime) -> None:
        case = self._cases.get(case_id)
        if case is not None and case.status == "open":
            self._cases[case_id] = replace(case, last_ack_at=now)

    async def record_human_reply(
        self, conversation_id: int, phone_e164: str, now: datetime
    ) -> None:
        case = await self.get_open(conversation_id)
        if case is None:
            manual = self._new(conversation_id, phone_e164, "manual", "normal", now)
            self._cases[manual.id] = replace(
                manual, last_human_reply_at=now, awaiting_human_since=None, alert_sent_at=now
            )
            return
        self._cases[case.id] = replace(case, last_human_reply_at=now, awaiting_human_since=None)

    async def claim_notification(self, case_id: int, kind: NotifyKind, now: datetime) -> bool:
        case = self._cases.get(case_id)
        field_name = _NOTIFY_FIELD[kind]
        if case is None or case.status != "open" or getattr(case, field_name) is not None:
            return False
        claimed: dict[str, Any] = {field_name: now}
        self._cases[case_id] = replace(case, **claimed)
        return True

    async def release_notification(self, case_id: int, kind: NotifyKind) -> None:
        case = self._cases.get(case_id)
        if case is not None and case.status == "open":
            cleared: dict[str, Any] = {_NOTIFY_FIELD[kind]: None}
            self._cases[case_id] = replace(case, **cleared)

    async def list_open(self) -> list[SupportCase]:
        return [c for c in self._cases.values() if c.status == "open"]

    async def open_case_conversation_ids(self) -> set[int]:
        return {c.conversation_id for c in self._cases.values() if c.status == "open"}

    async def resolve(self, case_id: int, now: datetime, by: str) -> None:
        case = self._cases.get(case_id)
        if case is not None and case.status == "open":
            self._cases[case_id] = replace(case, status="resolved", resolved_at=now, resolved_by=by)

    async def resolve_open_for_conversation(
        self, conversation_id: int, now: datetime, by: str
    ) -> bool:
        case = await self.get_open(conversation_id)
        if case is None:
            return False
        await self.resolve(case.id, now, by)
        return True

    async def delete_by_phone(self, phone_e164: str) -> int:
        # Dual-keyed (+E.164 and raw no-+ form) like the audit tables so a case written under a
        # non-canonical phone is still erased (DPDP gap a, 2026-12-18).
        validate_e164(phone_e164)  # reject "" / non-E.164 before matching (defence in depth)
        candidates = {phone_e164, phone_e164.lstrip("+")}
        ids = [c.id for c in self._cases.values() if c.phone_e164 in candidates]
        for case_id in ids:
            del self._cases[case_id]
        return len(ids)


class InMemoryIntakeStore:
    def __init__(self) -> None:
        self._rows: dict[int, ComplaintIntake] = {}
        self._next_id = 1

    async def start(
        self,
        conversation_id: int,
        phone_e164: str,
        kind: ComplaintKind,
        order_needed: bool,
        order_gid: str | None,
        order_name: str | None,
        now: datetime,
    ) -> tuple[ComplaintIntake, bool]:
        existing = await self.get_collecting(conversation_id)
        if existing is not None:
            return existing, False
        intake = ComplaintIntake(
            id=self._next_id,
            conversation_id=conversation_id,
            phone_e164=phone_e164,
            kind=kind,
            order_needed=order_needed,
            order_gid=order_gid,
            order_name=order_name,
            product_text=None,
            photo_count=0,
            video_count=0,
            order_asks=0,
            product_asks=0,
            photo_asks=0,
            video_asks=0,
            started_at=now,
            last_customer_msg_at=now,
            status="collecting",
            handed_over_reason=None,
            case_id=None,
            declined=(),
        )
        self._rows[intake.id] = intake
        self._next_id += 1
        return intake, True

    async def get(self, intake_id: int) -> ComplaintIntake | None:
        return self._rows.get(intake_id)

    async def get_collecting(self, conversation_id: int) -> ComplaintIntake | None:
        for intake in self._rows.values():
            if intake.conversation_id == conversation_id and intake.status == "collecting":
                return intake
        return None

    async def save_progress(self, intake: ComplaintIntake) -> bool:
        current = self._rows.get(intake.id)
        if current is None or current.status != "collecting":
            return False
        self._rows[intake.id] = replace(
            current,
            order_gid=intake.order_gid,
            order_name=intake.order_name,
            product_text=intake.product_text,
            photo_count=intake.photo_count,
            video_count=intake.video_count,
            order_asks=intake.order_asks,
            product_asks=intake.product_asks,
            photo_asks=intake.photo_asks,
            video_asks=intake.video_asks,
            last_customer_msg_at=intake.last_customer_msg_at,
            declined=intake.declined,
        )
        return True

    async def mark_handed_over(self, intake_id: int, reason: HandOverReason) -> bool:
        current = self._rows.get(intake_id)
        if current is None or current.status != "collecting":
            return False
        self._rows[intake_id] = replace(current, status="handed_over", handed_over_reason=reason)
        return True

    async def reopen(self, intake_id: int) -> None:
        current = self._rows.get(intake_id)
        if current is None or current.status != "handed_over" or current.case_id is not None:
            return
        if await self.get_collecting(current.conversation_id) is not None:
            return
        self._rows[intake_id] = replace(current, status="collecting", handed_over_reason=None)

    async def abandon(self, intake_id: int) -> None:
        current = self._rows.get(intake_id)
        if current is not None and current.status == "collecting":
            self._rows[intake_id] = replace(current, status="abandoned")

    async def link_case(self, intake_id: int, case_id: int) -> None:
        current = self._rows.get(intake_id)
        if current is not None:
            self._rows[intake_id] = replace(current, case_id=case_id)

    async def list_stalled(self, last_msg_before: datetime) -> list[ComplaintIntake]:
        # LIMIT 50 mirrors PostgresIntakeStore.list_stalled so both stores sweep the same batch.
        return sorted(
            (
                i
                for i in self._rows.values()
                if i.status == "collecting" and i.last_customer_msg_at <= last_msg_before
            ),
            key=lambda i: i.id,
        )[:50]

    async def latest_for_conversation(self, conversation_id: int) -> ComplaintIntake | None:
        rows = [i for i in self._rows.values() if i.conversation_id == conversation_id]
        return max(rows, key=lambda i: i.id) if rows else None

    async def delete_by_phone(self, phone_e164: str) -> int:
        # Dual-keyed (+E.164 and raw no-+ form) like the audit tables (DPDP gap a, 2026-12-18).
        validate_e164(phone_e164)  # reject "" / non-E.164 before matching (defence in depth)
        candidates = {phone_e164, phone_e164.lstrip("+")}
        ids = [i.id for i in self._rows.values() if i.phone_e164 in candidates]
        for intake_id in ids:
            del self._rows[intake_id]
        return len(ids)


class InMemoryMediaStore:
    """``intakes``/``cases`` are the sibling in-memory stores, used only by the Phase 2
    retention query (which needs the intake -> case link)."""

    def __init__(
        self, intakes: InMemoryIntakeStore | None = None, cases: InMemoryCaseStore | None = None
    ) -> None:
        self._rows: dict[int, ComplaintMedia] = {}
        self._next_id = 1
        self._intakes = intakes
        self._cases = cases

    async def record(
        self,
        conversation_id: int,
        phone_e164: str,
        intake_id: int | None,
        kind: MediaKind,
        wa_media_id: str,
        mime: str,
        now: datetime,
    ) -> int | None:
        if any(m.wa_media_id == wa_media_id for m in self._rows.values()):
            return None
        media = ComplaintMedia(
            id=self._next_id,
            conversation_id=conversation_id,
            phone_e164=phone_e164,
            intake_id=intake_id,
            kind=kind,
            wa_media_id=wa_media_id,
            mime=mime,
            size_bytes=None,
            storage_path=None,
            status="pending",
            attempts=0,
            claimed_until=None,
            created_at=now,
        )
        self._rows[media.id] = media
        self._next_id += 1
        return media.id

    async def get(self, media_id: int) -> ComplaintMedia | None:
        return self._rows.get(media_id)

    async def list_for_conversation(self, conversation_id: int) -> list[ComplaintMedia]:
        return sorted(
            (m for m in self._rows.values() if m.conversation_id == conversation_id),
            key=lambda m: (m.created_at, m.id),
        )

    async def delete_by_phone(self, phone_e164: str) -> int:
        # Dual-keyed (+E.164 and raw no-+ form) like the audit tables (DPDP gap a, 2026-12-18).
        validate_e164(phone_e164)  # reject "" / non-E.164 before matching (defence in depth)
        candidates = {phone_e164, phone_e164.lstrip("+")}
        ids = [m.id for m in self._rows.values() if m.phone_e164 in candidates]
        for media_id in ids:
            del self._rows[media_id]
        return len(ids)
