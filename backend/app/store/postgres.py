import logging
import re
from collections.abc import Collection, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import asyncpg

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
from app.core.phone import normalize_phone, validate_e164
from app.core.pincode_check import PincodeRow, is_pincode_prefix
from app.shopify.models import (
    LADDER_TERMINAL_STATES,
    STATUS_RANK,
    Customer,
    Fulfillment,
    LineItem,
    Money,
    Order,
    normalize_order_name,
)
from app.store.base import (
    INLINE_TIMEOUT_REQUEUED_CODE,
    NEVER_SENT_EXPIRED_CODE,
    NEVER_SENT_MAX_AGE_MINUTES,
    STALE_PROCESSING_CODE,
    STALE_PROCESSING_MINUTES,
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
from app.store.pg_factory import LazyPool

logger = logging.getLogger(__name__)


# STATUS_RANK tokens/ranks are interpolated straight into SQL (never parameterized), so validate at
# import that every key is a safe bare identifier and every rank an int. STATUS_RANK is a code
# constant today; this guards against a future edit slipping in an unsafe key or a non-int rank.
_STATUS_KEY_RE = re.compile(r"^[a-z_]+$")
for _status, _rank in STATUS_RANK.items():
    if not _STATUS_KEY_RE.match(_status) or not isinstance(_rank, int) or isinstance(_rank, bool):
        raise ValueError(f"unsafe STATUS_RANK entry: {_status!r}={_rank!r}")


def _rank_sql(expr: str) -> str:
    # Built only from the constant STATUS_RANK table (validated above; never user input).
    whens = " ".join(f"WHEN '{status}' THEN {rank}" for status, rank in STATUS_RANK.items())
    return f"(CASE {expr} {whens} ELSE 0 END)"


def _terminal_in_sql() -> str:
    # The rank-4 terminal floor as a SQL IN-list, derived from the SAME constant as the ranks (via
    # LADDER_TERMINAL_STATES) so the two never drift. Sorted for a stable, testable string.
    quoted = ",".join(f"'{status}'" for status in sorted(LADDER_TERMINAL_STATES))
    return f"({quoted})"


def _rows_affected(tag: str) -> int:
    """Rows from an asyncpg command tag, e.g. 'INSERT 0 10' -> 10 (parse suffix, not endswith)."""
    last = tag.rsplit(" ", 1)[-1]
    return int(last) if last.isdigit() else 0


def _parse_cursor(before: str | None) -> datetime | None:
    """Parse an ISO-8601 keyset cursor to a tz-aware UTC datetime; an absent/unparseable/
    out-of-range value means no bound (degrade to page 1, never crash the admin list). A NAIVE
    cursor is pinned to UTC (not silently reinterpreted as server-local by asyncpg's astimezone,
    which would skew the page boundary by up to +/-14h); the astimezone(UTC) below also forces
    asyncpg's own overflow-prone conversion to happen HERE, so an extreme-offset cursor (e.g. year
    9999 at -23:59, crossing into year 10000 on UTC conversion) is caught as OverflowError instead
    of 500ing at query time."""
    if not before:
        return None
    try:
        dt = datetime.fromisoformat(before)
        return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
    except (ValueError, OverflowError, OSError):
        return None


def _like_contains(term: str) -> str:
    """A case-insensitive ILIKE '%...%' pattern with the LIKE metacharacters (\\ % _) escaped, so a
    user-typed '%' / '_' is matched literally, not as a wildcard (used with ESCAPE '\\')."""
    escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _search_name_patterns(q: str) -> list[str]:
    """Lower-cased substrings a thread-search term should match against an order name / customer
    name. A bare (or '#'-prefixed) digit run like '4156' also matches the store's 'tavas4156'
    order-name format -- mirrors chats.js normalizeOrderQuery so server- and client-side agree.
    Always includes the raw lower-cased term so name/partial matches still work."""
    term = q.strip().lower()
    patterns = [term]
    stripped = term.lstrip("#")
    if re.fullmatch(r"\d+", stripped):
        patterns.append(f"tavas{stripped}")
    return patterns


# orders.order_number is an int4; nine digits is far beyond any real Tavas order number
# (four today) while staying inside the column's range.
_MAX_ORDER_NUMBER_DIGITS = 9

# One INSERT per line item, unbounded, runs inside a transaction holding a row lock on a
# 5-connection pool shared with the WhatsApp reply path — a bulk-operation webhook burst or a
# pathological order could stall live replies. Matches the `first: 50` cap the GraphQL
# line-items selection already uses.
MAX_MIRROR_LINE_ITEMS = 50

# Cap on fulfillments carried into a single order-mirror WRITE (parity with MAX_MIRROR_LINE_ITEMS
# and the live GraphQL fetch's `first: 5`). This bounds `upsert_order_mirror`'s per-order write
# only -- the webhook write path (`upsert_fulfillment`, one signed delivery per shipment) is not
# capped by it, and the read paths bound themselves separately (`_fetch_mirror_fulfillments` reuses
# this constant as its LIMIT). An order having more than this many split shipments is not realistic
# for this store.
MAX_MIRROR_FULFILLMENTS = 10


_MIRROR_ORDER_SELECT = (
    "SELECT o.gid, o.name, o.email, o.phone, o.shipping_phone, o.billing_phone, "
    "o.financial_status, o.fulfillment_status, o.cancelled_at, o.tags, "
    "o.payment_gateway_names, o.total_amount, o.total_currency, o.total_outstanding, "
    "o.customer_locale, o.updated_at, o.order_created_at, "
    "c.gid AS c_gid, c.first_name AS c_first_name, c.last_name AS c_last_name, "
    "c.email AS c_email, c.phone AS c_phone, c.address_line1 AS c_address_line1, "
    "c.address_line2 AS c_address_line2, c.city AS c_city, c.state AS c_state, "
    "c.postal_code AS c_postal_code, c.country AS c_country, "
    "c.updated_at AS c_updated_at "
    "FROM orders o LEFT JOIN customers c ON c.gid = o.customer_gid "
)


def _order_from_row(
    row: asyncpg.Record,
    items: list[LineItem],
    fulfillments: list[Fulfillment] | None = None,
) -> Order:
    customer = None
    if row["c_gid"] is not None:
        customer = Customer(
            gid=row["c_gid"],
            first_name=row["c_first_name"],
            last_name=row["c_last_name"],
            email=row["c_email"],
            phone=row["c_phone"],
            address_line1=row["c_address_line1"],
            address_line2=row["c_address_line2"],
            city=row["c_city"],
            state=row["c_state"],
            postal_code=row["c_postal_code"],
            country=row["c_country"],
            updated_at=row["c_updated_at"].isoformat() if row["c_updated_at"] else None,
        )
    total = None
    if row["total_amount"] is not None:
        total = Money(amount=row["total_amount"], currency=row["total_currency"])
    return Order(
        gid=row["gid"],
        name=row["name"],
        email=row["email"],
        phone=row["phone"],
        shipping_phone=row["shipping_phone"],
        billing_phone=row["billing_phone"],
        financial_status=row["financial_status"],
        fulfillment_status=row["fulfillment_status"],
        cancelled_at=row["cancelled_at"].isoformat() if row["cancelled_at"] else None,
        tags=tuple(row["tags"] or ()),
        payment_gateway_names=tuple(row["payment_gateway_names"] or ()),
        total=total,
        # row.get, not row[...]: the admin thread-LIST query (find_mirrored_orders_by_phones)
        # builds its own narrower column set that omits this, and never needs the figure.
        total_outstanding=row.get("total_outstanding"),
        customer_locale=row["customer_locale"],
        line_items=tuple(items),
        customer=customer,
        updated_at=row["updated_at"].isoformat() if row["updated_at"] else None,
        created_at=row["order_created_at"].isoformat() if row["order_created_at"] else None,
        fulfillments=tuple(fulfillments or ()),
    )


_FULFILLMENT_COLUMNS = (
    "gid, status, tracking_company, tracking_number, tracking_url, created_at, "
    "shopify_updated_at, delivered_at, shipment_status, tracking_checked_at, "
    "tracking_city, tracking_hub, tracking_last_scan, tracking_expected_date"
)


def _fulfillment_from_row(r: asyncpg.Record) -> Fulfillment:
    # Single builder shared by the per-order and batched (`= ANY`) fulfillment reads so they
    # cannot silently diverge (same discipline as _line_item_from_row). shopify_updated_at maps
    # back onto Fulfillment.updated_at so a mirror read carries the same freshness stamp the
    # in-memory store returns (otherwise updated_at would always read back None). shipment_status +
    # the tracking_* snapshot (our OWN columns, written only by set_fulfillment_shipment_status)
    # surface here so one mirror read serves Task 7's agent enrichment.
    return Fulfillment(
        gid=str(r["gid"]),
        status=r["status"],
        tracking_company=r["tracking_company"],
        tracking_number=r["tracking_number"],
        tracking_url=r["tracking_url"],
        created_at=r["created_at"].isoformat() if r["created_at"] else None,
        updated_at=(r["shopify_updated_at"].isoformat() if r["shopify_updated_at"] else None),
        delivered_at=r["delivered_at"].isoformat() if r["delivered_at"] else None,
        shipment_status=r["shipment_status"],
        tracking_checked_at=(
            r["tracking_checked_at"].isoformat() if r["tracking_checked_at"] else None
        ),
        tracking_city=r["tracking_city"],
        tracking_hub=r["tracking_hub"],
        tracking_last_scan=r["tracking_last_scan"],
        tracking_expected_date=r["tracking_expected_date"],
    )


async def _fetch_mirror_fulfillments(conn: asyncpg.Connection, order_gid: str) -> list[Fulfillment]:
    # ORDER BY + LIMIT for deterministic ordering and defense-in-depth: the write path caps at
    # MAX_MIRROR_FULFILLMENTS, but the webhook write path (upsert_fulfillment) is uncapped, so a
    # bound here keeps a pathological order from over-reading onto the shared pool.
    rows = await conn.fetch(
        f"SELECT {_FULFILLMENT_COLUMNS} FROM fulfillments WHERE order_gid = $1 "
        f"ORDER BY created_at NULLS LAST, gid LIMIT {MAX_MIRROR_FULFILLMENTS}",
        order_gid,
    )
    return [_fulfillment_from_row(r) for r in rows]


async def _upsert_fulfillment_on_conn(
    conn: asyncpg.Connection, order_gid: str, fulfillment: Fulfillment
) -> None:
    """One fulfillment upsert on an already-acquired connection (shared by the standalone
    upsert_fulfillment and the order-mirror write, so their SQL cannot diverge).

    The DO UPDATE is guarded on the fulfillment's OWN Shopify updated_at (shopify_updated_at):
    Shopify does not guarantee webhook delivery order, so a replayed fulfillments/create
    (label made, tracking often empty) arriving after a fulfillments/update (tracking populated)
    must not silently revert good tracking to stale/NULL. A STORED NULL stamp is always
    overwritable (backfill / payloads without the field); but unlike the orders/customers guards
    this one has no ``EXCLUDED... IS NULL`` half, so an INCOMING NULL stamp LOSES against a stored
    non-NULL one (it does not overwrite). That asymmetry is deliberate and fail-safe: it matches
    memory.py's documented direction -- an unstamped replay never clobbers a stamped row's
    tracking -- so the two IngestStore impls agree.

    delivered_at is COALESCEd (EXCLUDED value, else the stored one) instead of overwritten: it is
    supplied ONLY by the live GraphQL read (the REST fulfillments webhook payload has no
    delivery-date field, so a webhook-sourced write always carries delivered_at = NULL). A later
    fulfillments/update webhook legitimately wins the shopify_updated_at guard above, so without
    the COALESCE it would wipe a delivery date a prior GraphQL/backfill write had captured. A
    delivery date is monotonic (once delivered, never un-delivered), so keeping the known value is
    the fail-safe direction -- matching memory.py's parity handling.
    """
    await conn.execute(
        "INSERT INTO fulfillments (gid, order_gid, status, tracking_company, "
        "tracking_number, tracking_url, created_at, shopify_updated_at, delivered_at, "
        "updated_at) "
        "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, now()) "
        "ON CONFLICT (gid) DO UPDATE SET order_gid = $2, status = $3, "
        "tracking_company = $4, tracking_number = $5, tracking_url = $6, "
        "created_at = $7, shopify_updated_at = $8, "
        "delivered_at = COALESCE(EXCLUDED.delivered_at, fulfillments.delivered_at), "
        "updated_at = now() "
        "WHERE fulfillments.shopify_updated_at IS NULL "
        "OR EXCLUDED.shopify_updated_at >= fulfillments.shopify_updated_at",
        fulfillment.gid,
        order_gid,
        fulfillment.status,
        fulfillment.tracking_company,
        fulfillment.tracking_number,
        fulfillment.tracking_url,
        _parse_timestamp(fulfillment.created_at),
        _parse_timestamp(fulfillment.updated_at),
        _parse_timestamp(fulfillment.delivered_at),
    )


def _line_item_from_row(r: asyncpg.Record) -> LineItem:
    # price_amount is `text`; compare `is not None` (not truthiness) so a stored "0" is kept and
    # the check stays correct if the column type ever changes. Single builder shared by the
    # per-order and the batched (`= ANY`) item reads so they cannot silently diverge.
    return LineItem(
        title=r["title"],
        quantity=r["quantity"],
        variant_title=r["variant_title"],
        price=(
            Money(r["price_amount"], r["price_currency"]) if r["price_amount"] is not None else None
        ),
        sku=r["sku"],
    )


async def _fetch_mirror_line_items(conn: asyncpg.Connection, order_gid: str) -> list[LineItem]:
    rows = await conn.fetch(
        "SELECT title, sku, quantity, variant_title, price_amount, price_currency "
        "FROM order_items WHERE order_gid = $1",
        order_gid,
    )
    return [_line_item_from_row(r) for r in rows]


def _order_number_from_name(name: str) -> int | None:
    """``Order`` has no ``order_number`` field (only ``IncomingOrder`` does, for the separate
    ``order_mappings`` flow) -- derive it from ``Order.name`` at write time instead of widening
    ``Order``'s shape for one column only the mirror needs (Shopify order names are the store
    prefix + this same number, e.g. ``"tavas3733"`` -> ``3733``).

    Two ways the naive version raised on a signed delivery (a 500 burns Shopify's 19-failure
    retry budget): ``str.isdigit()`` is Unicode-aware but ``int()`` is not (``"²"`` passes the
    filter and then raises), and a date-prefixed name (``"TV20260811-3733"``) yields a value
    too large for the int4 column, raising at the DB layer. Require ASCII digits, cap the run
    length, and keep the ``ValueError`` guard as a backstop.
    """
    digits = "".join(c for c in name if c.isascii() and c.isdigit())
    if not digits or len(digits) > _MAX_ORDER_NUMBER_DIGITS:
        return None
    try:
        return int(digits)
    except ValueError:
        return None


def _e164(raw: str | None) -> str | None:
    """Best-effort E.164 for a mirror phone column, keeping the original when unparseable.

    Two writers reach the mirror: the webhook parsers (already normalized) and the GraphQL
    backfill (Shopify's raw string). ``delete_by_phone`` matches these columns by exact string
    equality, so an unnormalized row would survive a DPDP erasure that catches its webhook-
    synced twin. Normalizing at the single write choke point covers both writers; an
    unparseable value is stored verbatim rather than dropped (degrade, don't discard).
    """
    return None if raw is None else (normalize_phone(raw) or raw)


def _parse_timestamp(raw: str | None) -> datetime | None:
    """Shopify sends ``cancelled_at``/``updated_at`` as raw ISO-8601 strs; the columns are
    timestamptz.

    asyncpg's timestamptz codec requires an actual ``datetime`` (or ``None``) — binding the raw
    string raises ``asyncpg.exceptions.DataError``. Mirrors
    ``channels/shopify_orders._parse_created_at``: malformed input degrades to ``None`` rather
    than raising, since every field on a signed-but-attacker-typed payload is untrusted.
    """
    if raw is None:
        return None
    try:
        return datetime.fromisoformat(raw)
    except ValueError:
        return None


async def _upsert_customer_on_conn(conn: asyncpg.Connection, customer: Customer) -> None:
    """Shared by the standalone ``upsert_customer`` and ``upsert_order_mirror``'s transaction.

    Not called from both via the standalone method itself — ``upsert_order_mirror`` must run the
    customer upsert on the SAME connection/transaction as the order + line-item writes, so this
    takes an already-acquired ``conn`` rather than acquiring its own.

    ``customer.updated_at`` is whatever freshness stamp the CALLER decided governs this write:
    the customer's own for a genuine customers/update, the ORDER's for an order-embedded
    customer (see ``upsert_order_mirror``).
    """
    applied = await conn.fetchval(
        "INSERT INTO customers (gid, first_name, last_name, email, phone, "
        "address_line1, address_line2, city, state, postal_code, country, updated_at, "
        "synced_at) "
        "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, now()) "
        "ON CONFLICT (gid) DO UPDATE SET first_name = $2, last_name = $3, email = $4, "
        "phone = $5, address_line1 = $6, address_line2 = $7, city = $8, state = $9, "
        "postal_code = $10, country = $11, updated_at = $12, synced_at = now() "
        # Out-of-order-delivery guard: a late RETRY of an older update must not overwrite a
        # newer row. A NULL on either side still writes (backfill/payload without the field).
        "WHERE customers.updated_at IS NULL OR EXCLUDED.updated_at IS NULL "
        "OR EXCLUDED.updated_at >= customers.updated_at "
        "RETURNING gid",
        customer.gid,
        customer.first_name,
        customer.last_name,
        customer.email,
        _e164(customer.phone),
        customer.address_line1,
        customer.address_line2,
        customer.city,
        customer.state,
        customer.postal_code,
        customer.country,
        _parse_timestamp(customer.updated_at),
    )
    if applied is None:
        # Expected for a replayed/out-of-order delivery, but logged so a guard malfunction
        # (e.g. a timestamp-parsing regression) shows up instead of silently freezing the row.
        logger.info("customer mirror upsert skipped as stale: gid=%s", customer.gid)


class PostgresConfigRepo:
    def __init__(self, pool: LazyPool) -> None:
        self._pool = pool

    async def get(self, key: str) -> str | None:
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow("SELECT value FROM app_config WHERE key = $1", key)
        return None if row is None else str(row["value"])

    async def get_many(self, keys: Sequence[str]) -> dict[str, str]:
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT key, value FROM app_config WHERE key = ANY($1::text[])",
                list(keys),
            )
        return {str(r["key"]): str(r["value"]) for r in rows}

    async def set(self, key: str, value: str) -> None:
        async with self._pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO app_config (key, value, updated_at) VALUES ($1, $2, now()) "
                "ON CONFLICT (key) DO UPDATE SET value = $2, updated_at = now()",
                key,
                value,
            )

    async def get_knowledge_override(self, kind: str) -> str | None:
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT content FROM knowledge_overrides WHERE kind = $1", kind
            )
        return None if row is None else str(row["content"])

    async def set_knowledge_override(self, kind: str, content: str) -> None:
        async with self._pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO knowledge_overrides (kind, content, updated_at)"
                " VALUES ($1, $2, now())"
                " ON CONFLICT (kind) DO UPDATE"
                " SET content = EXCLUDED.content, updated_at = now()",
                kind,
                content,
            )

    async def get_knowledge_overrides(self, kinds: list[str]) -> dict[str, str | None]:
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT kind, content FROM knowledge_overrides WHERE kind = ANY($1::text[])",
                kinds,
            )
        found = {str(r["kind"]): str(r["content"]) for r in rows}
        return {k: found.get(k) for k in kinds}

    async def bump_config_int(self, key: str) -> None:
        # value must remain a decimal integer string; only our code writes this key
        async with self._pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO app_config (key, value) VALUES ($1, '1')"
                " ON CONFLICT (key) DO UPDATE"
                " SET value = ((app_config.value)::bigint + 1)::text, updated_at = now()",
                key,
            )


class PostgresIngestStore:
    def __init__(self, pool: LazyPool) -> None:
        self._pool = pool

    async def ingest_order_created(
        self,
        webhook_id: str,
        topic: str,
        mapping: MappingUpsert,
        outbound: OutboundDraft | None,
    ) -> IngestResult:
        async with self._pool.acquire() as conn:
            async with conn.transaction():
                inserted = await conn.execute(
                    "INSERT INTO processed_webhooks (webhook_id, topic) VALUES ($1, $2) "
                    "ON CONFLICT DO NOTHING",
                    webhook_id,
                    topic,
                )
                if _rows_affected(inserted) == 0:
                    return IngestResult(duplicate=True, queued=False)
                await conn.execute(
                    "INSERT INTO order_mappings (order_gid, order_name, order_number_int, "
                    "phone_e164, customer_name, email, language, financial_status_at_create, "
                    "is_cod) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9) "
                    "ON CONFLICT (order_gid) DO UPDATE SET phone_e164 = $4, "
                    "customer_name = $5, email = $6, language = $7, updated_at = now()",
                    mapping.order_gid,
                    mapping.order_name,
                    mapping.order_number_int,
                    mapping.phone_e164,
                    mapping.customer_name,
                    mapping.email,
                    mapping.language,
                    mapping.financial_status_at_create,
                    mapping.is_cod,
                )
                outbound_id: int | None = None
                if outbound is not None:
                    # RETURNING id gives the freshly-queued row's id (None on ON CONFLICT DO
                    # NOTHING) so the inline send (send_inline_outbound) can claim exactly it.
                    outbound_id = await conn.fetchval(
                        "INSERT INTO outbound_messages (dedupe_key, kind, phone_e164, "
                        "payload_json) VALUES ($1, $2, $3, $4) ON CONFLICT (dedupe_key) "
                        "DO NOTHING RETURNING id",
                        outbound.dedupe_key,
                        outbound.kind,
                        outbound.phone_e164,
                        outbound.payload_json,
                    )
                return IngestResult(
                    duplicate=False,
                    queued=outbound_id is not None,
                    outbound_id=outbound_id,
                )

    async def upsert_customer(self, customer: Customer) -> None:
        async with self._pool.acquire() as conn:
            await _upsert_customer_on_conn(conn, customer)

    async def customer_exists(self, gid: str) -> bool:
        async with self._pool.acquire() as conn:
            found = await conn.fetchval("SELECT 1 FROM customers WHERE gid = $1", gid)
        return found is not None

    async def get_mirrored_order(self, gid: str) -> Order | None:
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(_MIRROR_ORDER_SELECT + "WHERE o.gid = $1", gid)
            if row is None:
                return None
            items = await _fetch_mirror_line_items(conn, gid)
            fulfillments = await _fetch_mirror_fulfillments(conn, gid)
        return _order_from_row(row, items, fulfillments)

    async def find_mirrored_order_by_name(self, raw_name: str) -> Order | None:
        name = normalize_order_name(raw_name)
        # Parity with ShopifyClient.find_order_by_name: a normalized name that is not [a-z0-9]+ is
        # not a valid lookup key -- reject it before querying so both OrderSource impls agree.
        if re.fullmatch(r"[a-z0-9]+", name) is None:
            return None
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(_MIRROR_ORDER_SELECT + "WHERE o.name = $1", name)
            if row is None:
                return None
            gid = str(row["gid"])
            items = await _fetch_mirror_line_items(conn, gid)
            fulfillments = await _fetch_mirror_fulfillments(conn, gid)
        return _order_from_row(row, items, fulfillments)

    async def find_mirrored_orders_by_phone(self, phone_e164: str) -> list[Order]:
        # Backfilled history never writes order_mappings, so resolve_by_phone's fast path is
        # empty for it and falls through here -- a customer with a long history could otherwise
        # scan every order + round-trip once per order for line items on the 5-connection pool
        # shared with the live reply path. Cap at 10 most-recent (matching the Shopify fallback's
        # `first: 10`) and batch-fetch all items in one query keyed by order gid (no N+1).
        #
        # Q16 (docs/FR/client-decisions-all.md, ANSWERED 2026-08-12): this chat-Q&A lookup matches
        # the buyer's own `o.phone` OR its `o.shipping_phone` (the single $1 reused for both). This
        # store's Shopflo checkout frequently leaves the order's top-level phone empty, but the
        # shipping contact number is reliably present -- the same reason the order-confirmation push
        # falls back to it -- so restricting to o.phone alone would return nothing for many real
        # orders. Still NARROWER than delete_by_phone's three-column erasure predicate: billing
        # stays excluded (never asked for), and erasure vs disclosure have different safety
        # directions so their match sets legitimately differ.
        #
        # NULLS LAST: o.updated_at is nullable, and a plain DESC sorts NULLs FIRST -- that would
        # push genuinely-recent orders out of the LIMIT 10. o.gid DESC is a deterministic tiebreak.
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                _MIRROR_ORDER_SELECT + "WHERE o.phone = $1 OR o.shipping_phone = $1 "
                "ORDER BY o.updated_at DESC NULLS LAST, o.gid DESC LIMIT 10",
                phone_e164,
            )
            if not rows:
                return []
            gids = [str(row["gid"]) for row in rows]
            item_rows = await conn.fetch(
                "SELECT order_gid, title, sku, quantity, variant_title, price_amount, "
                "price_currency FROM order_items WHERE order_gid = ANY($1)",
                gids,
            )
            fulfillment_rows = await conn.fetch(
                f"SELECT order_gid, {_FULFILLMENT_COLUMNS} FROM fulfillments "
                # Deterministic per-order ordering (created_at ASC, gid ASC) so fulfillments[-1]
                # is the NEWEST parcel on every backend -- the admin template picker's
                # choose_fulfillment relies on it. Matches _fetch_mirror_fulfillments' own ORDER BY.
                "WHERE order_gid = ANY($1) ORDER BY created_at NULLS LAST, gid",
                gids,
            )
        items_by_gid: dict[str, list[LineItem]] = {}
        for r in item_rows:
            items_by_gid.setdefault(str(r["order_gid"]), []).append(_line_item_from_row(r))
        fulfillments_by_gid: dict[str, list[Fulfillment]] = {}
        for r in fulfillment_rows:
            fulfillments_by_gid.setdefault(str(r["order_gid"]), []).append(_fulfillment_from_row(r))
        return [
            _order_from_row(
                row,
                items_by_gid.get(str(row["gid"]), []),
                fulfillments_by_gid.get(str(row["gid"]), []),
            )
            for row in rows
        ]

    async def find_mirrored_orders_by_phones(self, phones: list[str]) -> dict[str, list[Order]]:
        # Batched sibling of find_mirrored_orders_by_phone for the admin thread LIST, which only
        # reads each order's name + customer name. It therefore deliberately does NOT fetch
        # order_items / fulfillments (the single-phone method does, for the thread DETAIL) -- so a
        # 50-thread page no longer pays 50 * (1 order query + 1 items query + 1 fulfillments query).
        # LATERAL + ROW_NUMBER caps each phone at its 10 most-recent orders (parity with the
        # single-phone LIMIT 10) and yields `match_phone` so results group back by the queried phone
        # exactly like the single-phone `o.phone = $1 OR o.shipping_phone = $1` predicate (an order
        # is listed under whichever queried phone(s) it matches). No unbounded scan: the per-phone
        # cap bounds the result to at most 10 * len(phones) rows.
        if not phones:
            return {}
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT ph AS match_phone, o.gid, o.name, o.email, o.phone, o.shipping_phone, "
                "o.billing_phone, o.financial_status, o.fulfillment_status, o.cancelled_at, "
                "o.tags, o.payment_gateway_names, o.total_amount, o.total_currency, "
                "o.customer_locale, o.updated_at, o.order_created_at, "
                "c.gid AS c_gid, c.first_name AS c_first_name, c.last_name AS c_last_name, "
                "c.email AS c_email, c.phone AS c_phone, c.address_line1 AS c_address_line1, "
                "c.address_line2 AS c_address_line2, c.city AS c_city, c.state AS c_state, "
                "c.postal_code AS c_postal_code, c.country AS c_country, "
                "c.updated_at AS c_updated_at "
                "FROM unnest($1::text[]) AS ph "
                "JOIN LATERAL ("
                "  SELECT o2.*, ROW_NUMBER() OVER ("
                "    ORDER BY o2.updated_at DESC NULLS LAST, o2.gid DESC) AS rn "
                "  FROM orders o2 WHERE o2.phone = ph OR o2.shipping_phone = ph"
                ") o ON o.rn <= 10 "
                "LEFT JOIN customers c ON c.gid = o.customer_gid",
                phones,
            )
        result: dict[str, list[Order]] = {}
        for row in rows:
            # Empty items/fulfillments: this list read never touches those tables (see docstring).
            result.setdefault(str(row["match_phone"]), []).append(_order_from_row(row, [], []))
        return result

    async def latest_activity_for_phone(
        self, phone_e164: str, wa_ids: list[str]
    ) -> datetime | None:
        # One-round-trip "latest activity" scalar for the admin chat cheap-poll: GREATEST over this
        # customer's outbound sends, button taps, inbound images, and the mirror-sync stamp of their
        # orders + fulfillments. GREATEST ignores NULLs (all-NULL -> NULL). inbound_images may not
        # exist yet (owner-run migration) -- on a PostgresError the query is retried WITHOUT that
        # subquery so the rest of the signal still computes (degrade, never 500; matches the
        # get_conversation_thread inbound-images guard). A missing inbound_images table also means
        # no images can be saved, so dropping its contribution loses no real signal in that window.
        full = (
            "SELECT GREATEST("
            " (SELECT MAX(created_at) FROM outbound_messages WHERE phone_e164 = $1),"
            " (SELECT MAX(created_at) FROM order_actions WHERE actor_wa_id = ANY($2)),"
            " (SELECT MAX(created_at) FROM inbound_images WHERE phone_e164 = $1),"
            " (SELECT MAX(synced_at) FROM orders WHERE phone = $1 OR shipping_phone = $1),"
            " (SELECT MAX(f.updated_at) FROM fulfillments f"
            "    JOIN orders o ON f.order_gid = o.gid"
            "    WHERE o.phone = $1 OR o.shipping_phone = $1)"
            ") AS latest"
        )
        without_images = (
            "SELECT GREATEST("
            " (SELECT MAX(created_at) FROM outbound_messages WHERE phone_e164 = $1),"
            " (SELECT MAX(created_at) FROM order_actions WHERE actor_wa_id = ANY($2)),"
            " (SELECT MAX(synced_at) FROM orders WHERE phone = $1 OR shipping_phone = $1),"
            " (SELECT MAX(f.updated_at) FROM fulfillments f"
            "    JOIN orders o ON f.order_gid = o.gid"
            "    WHERE o.phone = $1 OR o.shipping_phone = $1)"
            ") AS latest"
        )
        async with self._pool.acquire() as conn:
            try:
                row = await conn.fetchrow(full, phone_e164, wa_ids)
            except asyncpg.PostgresError:
                logger.warning("latest_activity full query failed; retrying without inbound_images")
                row = await conn.fetchrow(without_images, phone_e164, wa_ids)
        return row["latest"] if row is not None else None

    async def upsert_order_mirror(self, order: Order) -> None:
        # LOCK ORDER: customers, then orders. `delete_by_phone` takes them the other way round
        # (it needs RETURNING customer_gid from the orders delete first), so a sync racing an
        # erasure for the same customer can deadlock; Postgres aborts one side, which is a
        # failed statement, never corruption. Erasure is a rare manual admin action, so the
        # inversion is accepted rather than designed around -- but do not deepen it.
        async with self._pool.acquire() as conn:
            async with conn.transaction():
                if order.customer is not None:
                    # The embedded customer's address fields are a SNAPSHOT of THIS order's
                    # shipping address, so the order's freshness governs them -- the customer
                    # resource's own updated_at does not change when an order does, and two
                    # deliveries for the same order can carry an identical customer stamp with
                    # different addresses (an older one would otherwise revert the address).
                    await _upsert_customer_on_conn(
                        conn, replace(order.customer, updated_at=order.updated_at)
                    )
                customer_gid = order.customer.gid if order.customer is not None else None
                total_amount = order.total.amount if order.total is not None else None
                total_currency = order.total.currency if order.total is not None else None
                applied = await conn.fetchval(
                    "INSERT INTO orders (gid, name, order_number, customer_gid, email, "
                    "phone, shipping_phone, billing_phone, financial_status, "
                    "fulfillment_status, cancelled_at, tags, payment_gateway_names, "
                    "total_amount, total_currency, customer_locale, updated_at, "
                    "order_created_at, total_outstanding, synced_at) "
                    "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, "
                    "$16, $17, $18, $19, now()) ON CONFLICT (gid) DO UPDATE SET name = $2, "
                    "order_number = $3, "
                    "customer_gid = $4, email = $5, phone = $6, shipping_phone = $7, "
                    "billing_phone = $8, financial_status = $9, fulfillment_status = $10, "
                    "cancelled_at = $11, tags = $12, payment_gateway_names = $13, "
                    "total_amount = $14, total_currency = $15, customer_locale = $16, "
                    "updated_at = $17, order_created_at = $18, total_outstanding = $19, "
                    "synced_at = now() "
                    # Out-of-order-delivery guard (see _upsert_customer_on_conn): a late RETRY
                    # of an older orders/updated must not revert newer state -- on a terminal
                    # order (cancelled/fulfilled) nothing would ever correct it again.
                    "WHERE orders.updated_at IS NULL OR EXCLUDED.updated_at IS NULL "
                    "OR EXCLUDED.updated_at >= orders.updated_at "
                    "RETURNING gid",
                    order.gid,
                    order.name,
                    _order_number_from_name(order.name),
                    customer_gid,
                    order.email,
                    _e164(order.phone),
                    _e164(order.shipping_phone),
                    _e164(order.billing_phone),
                    order.financial_status,
                    order.fulfillment_status,
                    _parse_timestamp(order.cancelled_at),
                    list(order.tags),
                    list(order.payment_gateway_names),
                    total_amount,
                    total_currency,
                    order.customer_locale,
                    _parse_timestamp(order.updated_at),
                    _parse_timestamp(order.created_at),
                    order.total_outstanding,
                )
                if applied is None:
                    # The guard rejected this write as stale; leave the stored items alone
                    # rather than replacing them with older ones. Logged (see
                    # _upsert_customer_on_conn) so a guard malfunction is visible.
                    logger.info("mirror upsert skipped as stale: gid=%s", order.gid)
                    return
                # ORDERING IS LOAD-BEARING: the orders upsert above takes the row-exclusive
                # lock that serializes concurrent same-gid syncs. Only because it runs FIRST is
                # this delete + re-insert safe from interleaving into duplicated line items
                # (there is no unique constraint on order_items enforcing that independently).
                # Do not reorder these statements or move them out of this transaction.
                await conn.execute("DELETE FROM order_items WHERE order_gid = $1", order.gid)
                rows = [
                    (
                        order.gid,
                        item.title,
                        item.sku,
                        item.quantity,
                        item.variant_title,
                        item.price.amount if item.price is not None else None,
                        item.price.currency if item.price is not None else None,
                    )
                    for item in order.line_items[:MAX_MIRROR_LINE_ITEMS]
                ]
                if rows:
                    await conn.executemany(
                        "INSERT INTO order_items (order_gid, title, sku, quantity, "
                        "variant_title, price_amount, price_currency) VALUES "
                        "($1, $2, $3, $4, $5, $6, $7)",
                        rows,
                    )
                # Persist any fulfillments the order carries (the backfill attaches them from the
                # separate live fetch; webhook-mirrored orders carry none and this is a no-op).
                # Written in this SAME transaction, AFTER the order row exists, so the child FK is
                # satisfied without needing the standalone existence guard. The per-row
                # shopify_updated_at guard still protects tracking that a later webhook set.
                for fulfillment in order.fulfillments[:MAX_MIRROR_FULFILLMENTS]:
                    await _upsert_fulfillment_on_conn(conn, order.gid, fulfillment)

    async def upsert_fulfillment(self, order_gid: str, fulfillment: Fulfillment) -> None:
        # Guard on order existence FIRST, rather than relying on the FK to raise: the caller is a
        # signed webhook whose soft-fail path logs an exception, and a fulfillment can legitimately
        # arrive for an order not (yet) in the mirror (a stale order predating mirroring, or an
        # orders/create sync that failed). Skipping quietly mirrors the customers/update
        # "known only" decision and keeps a scary FK-violation traceback off the hot path.
        async with self._pool.acquire() as conn:
            exists = await conn.fetchval("SELECT 1 FROM orders WHERE gid = $1", order_gid)
            if exists is None:
                logger.info(
                    "fulfillment mirror skipped, order not mirrored: order_gid=%s", order_gid
                )
                return
            await _upsert_fulfillment_on_conn(conn, order_gid, fulfillment)

    async def record_pending_delivery_confirmation(
        self, *, fulfillment_gid: str, order_gid: str, phone_e164: str, due_at: datetime
    ) -> None:
        # Idempotent per shipment: ON CONFLICT (fulfillment_gid) DO NOTHING -- a re-run of a
        # 'delivered' webhook must not reset the parked due_at / phone_e164.
        async with self._pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO pending_delivery_confirmations "
                "(fulfillment_gid, order_gid, phone_e164, due_at) "
                "VALUES ($1, $2, $3, $4) "
                "ON CONFLICT (fulfillment_gid) DO NOTHING",
                fulfillment_gid,
                order_gid,
                phone_e164,
                due_at,
            )

    async def due_delivery_confirmations(
        self, now: datetime, limit: int = 50
    ) -> list[PendingDeliveryConfirmation]:
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT fulfillment_gid, order_gid, phone_e164, due_at, state "
                "FROM pending_delivery_confirmations "
                "WHERE state = 'pending' AND due_at <= $1 "
                "ORDER BY due_at LIMIT $2",
                now,
                limit,
            )
        return [
            PendingDeliveryConfirmation(
                fulfillment_gid=str(r["fulfillment_gid"]),
                order_gid=str(r["order_gid"]),
                phone_e164=str(r["phone_e164"]),
                due_at=r["due_at"],
                state=str(r["state"]),
            )
            for r in rows
        ]

    async def set_delivery_confirmation_state(self, fulfillment_gid: str, state: str) -> None:
        async with self._pool.acquire() as conn:
            await conn.execute(
                "UPDATE pending_delivery_confirmations "
                "SET state = $2, updated_at = now() WHERE fulfillment_gid = $1",
                fulfillment_gid,
                state,
            )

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
        # Forward-only shipment_status via the CASE guard (a terminal stored state, or one ranked
        # higher on STATUS_RANK, is never regressed); the tracking_* snapshot + checked_at are
        # written unconditionally via COALESCE (a None argument keeps the stored value). Mirrors
        # the in-memory impl exactly. This is the ONLY writer of these columns -- the webhook
        # mirror upsert never touches them. RETURNING gives the status actually stored.
        async with self._pool.acquire() as conn:
            stored = await conn.fetchval(
                "UPDATE fulfillments SET "
                "shipment_status = CASE "
                f"WHEN fulfillments.shipment_status IN {_terminal_in_sql()} "
                "THEN fulfillments.shipment_status "
                f"WHEN {_rank_sql('fulfillments.shipment_status')} > {_rank_sql('$2::text')} "
                "THEN fulfillments.shipment_status "
                "ELSE $2 END, "
                "tracking_checked_at = COALESCE($3, fulfillments.tracking_checked_at), "
                "tracking_city = COALESCE($4, fulfillments.tracking_city), "
                "tracking_hub = COALESCE($5, fulfillments.tracking_hub), "
                "tracking_last_scan = COALESCE($6, fulfillments.tracking_last_scan), "
                "tracking_expected_date = COALESCE($7, fulfillments.tracking_expected_date), "
                "updated_at = now() "
                "WHERE gid = $1 RETURNING shipment_status",
                fulfillment_gid,
                shipment_status,
                checked_at,
                tracking_city,
                tracking_hub,
                last_scan,
                expected_date,
            )
        return None if stored is None else str(stored)

    async def touch_tracking_checked(self, fulfillment_gid: str, checked_at: datetime) -> None:
        # Stamp only tracking_checked_at (no shipment_status or snapshot change). Mirrors the
        # in-memory impl. A no-op when gid is unknown (0 rows updated).
        async with self._pool.acquire() as conn:
            await conn.execute(
                "UPDATE fulfillments SET tracking_checked_at = $2, updated_at = now() "
                "WHERE gid = $1",
                fulfillment_gid,
                checked_at,
            )

    async def recent_mappings(self, limit: int) -> list[MappingView]:
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT order_gid, order_name, phone_e164, status, is_cod, created_at"
                " FROM order_mappings ORDER BY created_at DESC LIMIT $1",
                limit,
            )
        return [
            MappingView(
                order_gid=str(r["order_gid"]),
                order_name=str(r["order_name"]),
                phone_e164=None if r["phone_e164"] is None else str(r["phone_e164"]),
                status=str(r["status"]),
                is_cod=bool(r["is_cod"]),
                created_at=r["created_at"].isoformat() if r["created_at"] else None,
            )
            for r in rows
        ]

    async def recent_outbound(self, limit: int) -> list[OutboundView]:
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT dedupe_key, state, kind, phone_e164, attempts, last_error_code,"
                " created_at, delivery_status FROM outbound_messages"
                " ORDER BY created_at DESC LIMIT $1",
                limit,
            )
        return [
            OutboundView(
                dedupe_key=str(r["dedupe_key"]),
                state=str(r["state"]),
                kind=str(r["kind"]),
                phone_e164=str(r["phone_e164"]),
                attempts=int(r["attempts"]),
                last_error_code=(
                    None if r["last_error_code"] is None else str(r["last_error_code"])
                ),
                created_at=r["created_at"].isoformat() if r["created_at"] else None,
                delivery_status=(
                    None if r["delivery_status"] is None else str(r["delivery_status"])
                ),
            )
            for r in rows
        ]

    async def find_mappings_by_phone(self, phone_e164: str, limit: int = 20) -> list[MappingView]:
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT order_gid, order_name, phone_e164, status, is_cod, created_at"
                " FROM order_mappings WHERE phone_e164 = $1 ORDER BY created_at DESC LIMIT $2",
                phone_e164,
                limit,
            )
        return [
            MappingView(
                order_gid=str(r["order_gid"]),
                order_name=str(r["order_name"]),
                phone_e164=None if r["phone_e164"] is None else str(r["phone_e164"]),
                status=str(r["status"]),
                is_cod=bool(r["is_cod"]),
                created_at=r["created_at"].isoformat() if r["created_at"] else None,
            )
            for r in rows
        ]

    async def find_outbound_by_phone(
        self, phone_e164: str, limit: int = 100
    ) -> list[OutboundEntry]:
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT dedupe_key, kind, state, payload_json, created_at, delivery_status"
                " FROM outbound_messages WHERE phone_e164 = $1"
                " ORDER BY created_at DESC LIMIT $2",
                phone_e164,
                limit,
            )
        return [
            OutboundEntry(
                dedupe_key=str(r["dedupe_key"]),
                kind=str(r["kind"]),
                state=str(r["state"]),
                payload_json=str(r["payload_json"]),
                created_at=r["created_at"].isoformat() if r["created_at"] else None,
                delivery_status=(
                    None if r["delivery_status"] is None else str(r["delivery_status"])
                ),
            )
            for r in rows
        ]

    async def templates_sent_by_phones(self, phones: list[str]) -> dict[str, list[str]]:
        # Batched sibling of find_outbound_by_phone for the admin thread-list Template filter (see
        # the IngestStore protocol docstring). Only rows that ACTUALLY went out count -- state =
        # 'sent' (a queued/suppressed/failed/undeliverable row never reached the customer), the same
        # "went out" definition find_last_v2_outbound uses. ONE round trip (phone_e164 = ANY($1),
        # like ExchangeStore.list_for_phones).
        #
        # The template name is pulled out in SQL with substring() over a POSIX regex and the result
        # de-duplicated with DISTINCT, so the fetch is bounded by distinct (phone, template) pairs
        # rather than every sent message -- a chatty customer no longer streams thousands of rows
        # into Python. substring() over text NEVER raises (a non-matching or malformed payload just
        # yields NULL, filtered out below), so it keeps the same malformed-legacy-payload tolerance
        # a ::jsonb cast would lose: one bad row degrades to "no template", it does not fail the
        # whole page query. Template names are [a-z0-9_] with no quotes, so "([^"]*)" captures the
        # name exactly; \s* absorbs compact or pretty-printed JSON.
        if not phones:
            return {}
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                r"""SELECT DISTINCT phone_e164,
                           substring(payload_json FROM '"template"\s*:\s*"([^"]*)"') AS template
                    FROM outbound_messages
                    WHERE phone_e164 = ANY($1) AND state = 'sent'""",
                phones,
            )
        grouped: dict[str, set[str]] = {}
        for r in rows:
            name = r["template"]
            if not isinstance(name, str) or not name:
                continue
            grouped.setdefault(str(r["phone_e164"]), set()).add(name)
        return {phone: sorted(names) for phone, names in grouped.items()}

    async def save_inbound_image(
        self, phone_e164: str, wamid: str, mime_type: str, image_bytes: bytes
    ) -> int:
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "INSERT INTO inbound_images (phone_e164, wamid, mime_type, bytes)"
                " VALUES ($1, $2, $3, $4) RETURNING id",
                phone_e164,
                wamid,
                mime_type,
                image_bytes,
            )
        assert row is not None
        return int(row["id"])

    async def find_inbound_images_by_phone(
        self, phone_e164: str, limit: int = 100
    ) -> list[InboundImageEntry]:
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT id, mime_type, created_at FROM inbound_images WHERE phone_e164 = $1"
                " ORDER BY created_at DESC LIMIT $2",
                phone_e164,
                limit,
            )
        return [
            InboundImageEntry(
                id=int(r["id"]),
                mime_type=str(r["mime_type"]),
                created_at=r["created_at"].isoformat() if r["created_at"] else None,
            )
            for r in rows
        ]

    async def get_inbound_image(self, image_id: int) -> StoredInboundImage | None:
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT phone_e164, mime_type, bytes FROM inbound_images WHERE id = $1",
                image_id,
            )
        if row is None:
            return None
        return StoredInboundImage(
            phone_e164=str(row["phone_e164"]),
            mime_type=str(row["mime_type"]),
            bytes=bytes(row["bytes"]),
        )

    async def find_order_actions_by_wa_ids(
        self, wa_ids: list[str], limit: int = 100
    ) -> list[OrderActionEntry]:
        # actor_wa_id is written RAW (no +); the caller passes both the normalized and the raw
        # candidate keys, so an ANY match merges the button-tap history into the right thread.
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT order_gid, action, result, created_at FROM order_actions"
                " WHERE actor_wa_id = ANY($1) ORDER BY created_at DESC LIMIT $2",
                wa_ids,
                limit,
            )
        return [
            OrderActionEntry(
                order_gid=str(r["order_gid"]),
                action=str(r["action"]),
                result=str(r["result"]),
                created_at=r["created_at"].isoformat() if r["created_at"] else None,
            )
            for r in rows
        ]

    async def find_order_actions_by_order_gid(
        self, order_gid: str, action: str, limit: int = 100
    ) -> list[OrderActionEntry]:
        # Keyed on the ORDER (+ action) across every actor, so the size-change one-edit-per-order
        # guard sees a started/ok row whichever authorised phone wrote it.
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT order_gid, action, result, created_at, user_errors_json FROM order_actions"
                " WHERE order_gid = $1 AND action = $2 ORDER BY created_at DESC LIMIT $3",
                order_gid,
                action,
                limit,
            )
        return [
            OrderActionEntry(
                order_gid=str(r["order_gid"]),
                action=str(r["action"]),
                result=str(r["result"]),
                created_at=r["created_at"].isoformat() if r["created_at"] else None,
                detail=r["user_errors_json"],
            )
            for r in rows
        ]

    async def claim_size_edit(
        self, order_gid: str, actor_wa_id: str | None, source_wamid: str | None
    ) -> bool:
        # Atomic single-edit claim: the partial unique index ux_order_actions_size_change_started
        # permits one `started` row per order, so this INSERT ... ON CONFLICT DO NOTHING wins for
        # exactly one concurrent tap -- RETURNING id is non-null only when THIS call inserted. If
        # the index is absent (older DB), the ON CONFLICT clause raises -- deliberately NOT caught
        # here, so the caller fails closed (opens a case, never a silent double-edit).
        async with self._pool.acquire() as conn:
            inserted = await conn.fetchval(
                "INSERT INTO order_actions"
                " (order_gid, action, actor_wa_id, source_wamid, result)"
                " VALUES ($1, 'size_change_requested', $2, $3, 'started')"
                " ON CONFLICT (order_gid)"
                " WHERE action = 'size_change_requested' AND result = 'started'"
                " DO NOTHING RETURNING id",
                order_gid,
                actor_wa_id,
                source_wamid,
            )
        return inserted is not None

    async def distinct_outbound_phones(
        self, limit: int = 100, *, before: str | None = None, phone_like: str | None = None
    ) -> list[tuple[str, str | None]]:
        # Order by RECENCY (MAX(created_at) DESC), not the phone string: the LIMIT must keep the
        # most-recently-active customers, not a lexicographic-first slice -- once a real day's
        # order volume yields more distinct outbound-only phones than `limit`, a phone-string
        # ORDER BY would truncate to the wrong (alphabetical) subset before the router ever sorts.
        # Return each phone with its latest stamp so the router sorts the union on real recency.
        # `phone_like` (WHERE) narrows the set for server-side search; `before` (HAVING, on the
        # per-phone MAX) is the keyset cursor so an older page fetches phones strictly older.
        args: list[object] = [limit]
        where = ""
        if phone_like:
            args.append(_like_contains(phone_like))
            where = f" WHERE phone_e164 ILIKE ${len(args)} ESCAPE '\\'"
        having = ""
        cursor = _parse_cursor(before)
        if cursor is not None:
            args.append(cursor)
            having = f" HAVING MAX(created_at) < ${len(args)}"
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT phone_e164, MAX(created_at) AS latest FROM outbound_messages"
                + where
                + " GROUP BY phone_e164"
                + having
                + " ORDER BY latest DESC LIMIT $1",
                *args,
            )
        return [
            (str(r["phone_e164"]), r["latest"].isoformat() if r["latest"] else None) for r in rows
        ]

    async def distinct_order_action_wa_ids(
        self, limit: int = 100, *, before: str | None = None, phone_like: str | None = None
    ) -> list[tuple[str, str | None]]:
        # Same recency ordering rationale as distinct_outbound_phones (MAX(created_at) DESC): keep
        # the most-recently-active button-tappers within the LIMIT, and carry each one's latest
        # stamp back so the router's union sort has real data. The IS NOT NULL guard stays.
        # `phone_like`/`before` mirror distinct_outbound_phones (search substring + keyset cursor).
        args: list[object] = [limit]
        where = " WHERE actor_wa_id IS NOT NULL"
        if phone_like:
            args.append(_like_contains(phone_like))
            where += f" AND actor_wa_id ILIKE ${len(args)} ESCAPE '\\'"
        having = ""
        cursor = _parse_cursor(before)
        if cursor is not None:
            args.append(cursor)
            having = f" HAVING MAX(created_at) < ${len(args)}"
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT actor_wa_id, MAX(created_at) AS latest FROM order_actions"
                + where
                + " GROUP BY actor_wa_id"
                + having
                + " ORDER BY latest DESC LIMIT $1",
                *args,
            )
        return [
            (str(r["actor_wa_id"]), r["latest"].isoformat() if r["latest"] else None) for r in rows
        ]

    async def search_order_phones(
        self, q: str, limit: int = 100, *, before: str | None = None
    ) -> list[tuple[str, str | None]]:
        # Server-side thread search over the order mirror (see
        # base.IngestStore.search_order_phones). An order's name is matched against every
        # _search_name_patterns() form (raw + tavas<digits>); the customer's first/last/full name is
        # matched against the raw term. Both the buyer's
        # o.phone AND o.shipping_phone are surfaced (same disclosure predicate as
        # find_mirrored_orders_by_phone). `before` pages by the per-phone MAX(updated_at).
        args: list[object] = [limit]
        raw = _like_contains(q.strip())
        name_clauses: list[str] = []
        for pattern in _search_name_patterns(q):
            args.append(_like_contains(pattern))
            name_clauses.append(f"o.name ILIKE ${len(args)} ESCAPE '\\'")
        args.append(raw)
        raw_ph = f"${len(args)}"
        match = (
            "("
            + " OR ".join(name_clauses)
            + f" OR c.first_name ILIKE {raw_ph} ESCAPE '\\'"
            + f" OR c.last_name ILIKE {raw_ph} ESCAPE '\\'"
            + f" OR (COALESCE(c.first_name, '') || ' ' || COALESCE(c.last_name, '')) "
            f"ILIKE {raw_ph} ESCAPE '\\')"
        )
        cursor_clause = ""
        cursor = _parse_cursor(before)
        if cursor is not None:
            args.append(cursor)
            cursor_clause = f" AND o.updated_at < ${len(args)}"
        sql = (
            "WITH matched AS ("
            " SELECT o.phone, o.shipping_phone, o.updated_at"
            " FROM orders o LEFT JOIN customers c ON c.gid = o.customer_gid"
            f" WHERE {match}{cursor_clause}"
            "), phones AS ("
            " SELECT phone, updated_at FROM matched WHERE phone IS NOT NULL"
            " UNION ALL"
            " SELECT shipping_phone, updated_at FROM matched WHERE shipping_phone IS NOT NULL"
            ") SELECT phone, MAX(updated_at) AS latest FROM phones"
            " GROUP BY phone ORDER BY latest DESC NULLS LAST LIMIT $1"
        )
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(sql, *args)
        return [(str(r["phone"]), r["latest"].isoformat() if r["latest"] else None) for r in rows]

    async def find_stale_template_sent(
        self, older_than_minutes: int, max_age_minutes: int
    ) -> list[MappingView]:
        # Q17 reminder sweep: mappings still at status 'template_sent' whose template was SENT
        # between `older_than_minutes` and `max_age_minutes` ago (customer never tapped
        # Confirm/Cancel in that window). Anchored on updated_at, NOT created_at: set_mapping_status
        # stamps updated_at = now() when the drain transitions a row to 'template_sent', so this
        # ages off the actual send moment — a backlog flushed hours after webhook-ingest is not
        # reminded instantly (created_at would be already >1h old). The status = 'template_sent'
        # filter keeps this correct despite the ingest upsert also touching updated_at: any tap
        # moves status OFF 'template_sent', so a template_sent row's most-recent updated_at IS its
        # template-sent (or a later duplicate-ingest) time, which only DELAYS a reminder, never
        # duplicates one. The upper ceiling stops a historically-unanswered mapping (kept
        # indefinitely, client Q15) from being mass-reminded on first run. make_interval(mins => $n)
        # parameterizes both bounds (int, injection-safe). ORDER BY updated_at LIMIT bounds a tick's
        # work on the shared pool, matching the sibling capped reads.
        # is_cod = true: prepaid orders get a button-less template, so no Confirm/Cancel tap can
        # ever arrive and a reminder would be pointless -- they are excluded from the sweep.
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT order_gid, order_name, phone_e164, status, is_cod, created_at"
                " FROM order_mappings"
                " WHERE status = 'template_sent'"
                " AND is_cod = true"
                " AND updated_at <= now() - make_interval(mins => $1)"
                " AND updated_at > now() - make_interval(mins => $2)"
                " ORDER BY updated_at LIMIT 25",
                older_than_minutes,
                max_age_minutes,
            )
        return [
            MappingView(
                order_gid=str(r["order_gid"]),
                order_name=str(r["order_name"]),
                phone_e164=None if r["phone_e164"] is None else str(r["phone_e164"]),
                status=str(r["status"]),
                is_cod=bool(r["is_cod"]),
                created_at=r["created_at"].isoformat() if r["created_at"] else None,
            )
            for r in rows
        ]

    async def find_outbound_by_dedupe_key(self, dedupe_key: str) -> OutboundDraft | None:
        # Narrow lookup for the reminder sweep: fetch the ORIGINAL push's queued payload so the
        # reminder reuses it verbatim (never re-fetches from Shopify). Returns an OutboundDraft
        # because that is exactly the {dedupe_key, kind, phone_e164, payload_json} shape the
        # reminder needs to re-enqueue under a new dedupe_key.
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT dedupe_key, kind, phone_e164, payload_json FROM outbound_messages"
                " WHERE dedupe_key = $1",
                dedupe_key,
            )
        if row is None:
            return None
        return OutboundDraft(
            dedupe_key=str(row["dedupe_key"]),
            kind=str(row["kind"]),
            phone_e164=str(row["phone_e164"]),
            payload_json=str(row["payload_json"]),
        )

    async def get_customer_language(self, phone_e164: str) -> str | None:
        async with self._pool.acquire() as conn:
            value = await conn.fetchval(
                "SELECT language FROM customer_language WHERE phone_e164 = $1", phone_e164
            )
        return None if value is None else str(value)

    async def set_customer_language(self, phone_e164: str, language: str) -> None:
        if language not in ("en", "hi"):
            raise ValueError("unsupported language")
        async with self._pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO customer_language (phone_e164, language) VALUES ($1, $2)"
                " ON CONFLICT (phone_e164) DO UPDATE"
                " SET language = EXCLUDED.language, updated_at = now()",
                phone_e164,
                language,
            )

    async def find_last_v2_outbound(self, phone_e164: str) -> OutboundDraft | None:
        # payload_json is a text column, so cast to jsonb for the template-name prefix test;
        # the backslash escapes the LIKE wildcard "_" so only a literal "v2_" prefix matches.
        since = datetime.now(UTC) - timedelta(days=V2_RESEND_LOOKBACK_DAYS)
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT dedupe_key, kind, phone_e164, payload_json FROM outbound_messages"
                " WHERE phone_e164 = $1 AND state = 'sent'"
                " AND (payload_json::jsonb ->> 'template') LIKE 'v2\\_%'"
                # Exclude admin manual resends from the Hindi lang-switch replay: an admin row's
                # dedupe key carries the ORDER gid (not a fulfillment gid), so replaying it would
                # break the drain's fulfillment-gid stale check, and an admin message is a one-off
                # we never auto-translate. The replay falls back to the last AUTOMATIC v2 message.
                " AND kind <> 'admin_template_resend'"
                " AND created_at >= $2"
                " ORDER BY created_at DESC, id DESC LIMIT 1",
                phone_e164,
                since,
            )
        if row is None:
            return None
        return OutboundDraft(
            dedupe_key=str(row["dedupe_key"]),
            kind=str(row["kind"]),
            phone_e164=str(row["phone_e164"]),
            payload_json=str(row["payload_json"]),
        )

    async def find_outbound_by_dedupe_keys(
        self, dedupe_keys: list[str]
    ) -> dict[str, OutboundDraft]:
        # Batched sibling of find_outbound_by_dedupe_key: fetch every stale row's original push
        # payload in ONE round-trip (WHERE ... = ANY($1)) instead of one query per swept row, so the
        # reminder sweep never N+1s the pool it shares with the live reply path (same batching
        # discipline as find_mirrored_orders_by_phone's line-item fetch).
        if not dedupe_keys:
            return {}
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT dedupe_key, kind, phone_e164, payload_json FROM outbound_messages"
                " WHERE dedupe_key = ANY($1)",
                dedupe_keys,
            )
        return {
            str(r["dedupe_key"]): OutboundDraft(
                dedupe_key=str(r["dedupe_key"]),
                kind=str(r["kind"]),
                phone_e164=str(r["phone_e164"]),
                payload_json=str(r["payload_json"]),
            )
            for r in rows
        }

    async def enqueue_outbound(self, outbound: OutboundDraft) -> int | None:
        # Same ON CONFLICT (dedupe_key) DO NOTHING idempotency ingest_order_created uses: the UNIQUE
        # dedupe_key constraint IS the exactly-once guarantee. RETURNING id gives the freshly-queued
        # row's id (None on a conflict) so a caller (e.g. an inline-send-eligible notification) can
        # claim exactly it via claim_outbound_by_id -- ingest_order_created already relies on this
        # same pattern for the original push.
        async with self._pool.acquire() as conn:
            # Route asyncpg's Any return through a typed local (same as ingest_order_created) so
            # mypy strict's warn_return_any stays satisfied.
            outbound_id: int | None = await conn.fetchval(
                "INSERT INTO outbound_messages (dedupe_key, kind, phone_e164, payload_json)"
                " VALUES ($1, $2, $3, $4) ON CONFLICT (dedupe_key) DO NOTHING RETURNING id",
                outbound.dedupe_key,
                outbound.kind,
                outbound.phone_e164,
                outbound.payload_json,
            )
        return outbound_id

    async def delete_by_phone(self, phone_e164: str) -> DeletionResult:
        """DPDP right-to-erasure: purge every row keyed to one phone number, atomically.

        Covers order_mappings, outbound_messages, support_cases, conversations, messages,
        pending_actions, order_actions and the order-mirror tables. The mirror needs two passes:
        orders are deleted first (matching any of phone/shipping_phone/billing_phone) with
        ``RETURNING customer_gid``, then customers are deleted by their own ``phone`` OR by one
        of those returned gids. Matching customers on ``phone`` alone was not enough — a
        Shopify customer resource usually carries NO phone (the number lives on the shipping
        address), so the customer's name/email/postal address survived erasure on the ordinary
        COD order while the endpoint still reported success. ``order_items`` follow their order
        via the FK's ON DELETE CASCADE, so they need no statement of their own.

        Children (messages) are deleted before parents (conversations) for FK integrity.
        conversations/messages have no repo writer yet (Phase 4) but are cleaned defensively
        so erasure is complete the moment that layer starts persisting. pending_actions is
        scoped by ``wa_id`` and order_actions by ``actor_wa_id`` (both the requester's number) --
        matched in BOTH the raw and ``+``-prefixed forms (see the delete below).

        Known residuals:
        - processed_messages retains dedupe rows whose message_id embeds the requester's phone
          in Meta's wamid encoding; these age out via purge_older_than's received_at cutoff but
          are not covered by an on-demand phone-scoped delete (decoding wamids to recover the
          sender number is deliberately out of scope).
        - order_actions.source_wamid likewise embeds a Meta wamid that may encode the sender, but
          the whole order_actions row is erased here (by actor_wa_id), so NO residual survives in
          this table. The out-of-scope residual class is only the bare-wamid case above
          (processed_messages); no other table retains a lone wamid for this phone.
        - an order whose ONLY phone lives on the linked customer resource (none of its own
          phone/shipping_phone/billing_phone columns set) is not matched by the orders delete;
          its customer row still goes (matched on that phone), and the FK's ON DELETE SET NULL
          leaves the order behind minus the link. Rare for a COD store, whose orders reliably
          carry a shipping phone, but not impossible.

        LOCK ORDER: orders, then customers -- the reverse of ``upsert_order_mirror`` (see the
        note there); a concurrent erasure and mirror sync on the same customer can deadlock,
        which Postgres resolves by aborting one side.
        """
        # Defence in depth (DPDP gap c): validate the argument at the store boundary, not only at
        # the router's ErasureRequest regex, so any other caller cannot run a wildcard/empty
        # erasure. Raises ValueError before any statement runs. The value is PII -- never logged.
        validate_e164(phone_e164)
        async with self._pool.acquire() as conn:
            async with conn.transaction():
                # support_cases FK-reference conversations: delete them first, also those whose
                # own phone string differs from the conversation's user_id (else FK aborts us).
                # conversations.user_id / support_cases.phone_e164 can hold the RAW wa_id (no +,
                # when normalize_phone returned None at write time) as well as the normalized
                # +E.164, so both are dual-keyed (ltrim derives the raw form in-SQL) or raw-keyed
                # chat/case rows survive an apparently-successful erasure (DPDP gap a, 2026-12-18).
                await conn.execute(
                    "DELETE FROM support_cases WHERE phone_e164 = ANY(ARRAY[$1, ltrim($1, '+')]) "
                    "OR conversation_id IN "
                    "(SELECT id FROM conversations WHERE user_id = ANY(ARRAY[$1, ltrim($1, '+')]))",
                    phone_e164,
                )
                msgs = await conn.execute(
                    "DELETE FROM messages WHERE conversation_id IN "
                    "(SELECT id FROM conversations WHERE user_id = ANY(ARRAY[$1, ltrim($1, '+')]))",
                    phone_e164,
                )
                convs = await conn.execute(
                    "DELETE FROM conversations WHERE user_id = ANY(ARRAY[$1, ltrim($1, '+')])",
                    phone_e164,
                )
                outbound = await conn.execute(
                    "DELETE FROM outbound_messages WHERE phone_e164 = $1", phone_e164
                )
                mappings = await conn.execute(
                    "DELETE FROM order_mappings WHERE phone_e164 = $1", phone_e164
                )
                # order_actions.actor_wa_id (and pending_actions.wa_id) can hold the RAW wa_id
                # (no leading +, from event.wa_id) as well as the normalized +E.164. Binding the
                # +E.164 alone matched zero raw rows, leaving button-tap audit history behind on a
                # right-to-erasure request. ltrim() derives the raw form in-SQL so BOTH match;
                # ANY(ARRAY[...]) is a superset that also covers rows already stored normalized.
                # This matches by value, so pre-existing orphaned rows are erased too (no backfill).
                pending = await conn.execute(
                    "DELETE FROM pending_actions WHERE wa_id = ANY(ARRAY[$1, ltrim($1, '+')])",
                    phone_e164,
                )
                actions = await conn.execute(
                    "DELETE FROM order_actions WHERE actor_wa_id = ANY(ARRAY[$1, ltrim($1, '+')])",
                    phone_e164,
                )
                # exchange_requests (phone + order + requested size + return/replacement tracking
                # URLs) has NO FK cascade off any phone-keyed parent, so it must be deleted
                # explicitly. Kept INSIDE this transaction so erasure stays atomic (unlike the
                # complaint-row deletes in admin.router, which run outside it). Dual-keyed like the
                # audit tables above: phone_e164 is normally the +E.164, but match the raw form too.
                exchanges = await conn.execute(
                    "DELETE FROM exchange_requests "
                    "WHERE phone_e164 = ANY(ARRAY[$1, ltrim($1, '+')])",
                    phone_e164,
                )
                images = await conn.execute(
                    "DELETE FROM inbound_images WHERE phone_e164 = $1", phone_e164
                )
                language = await conn.execute(
                    "DELETE FROM customer_language WHERE phone_e164 = $1", phone_e164
                )
                order_rows = await conn.fetch(
                    "DELETE FROM orders WHERE phone = $1 OR shipping_phone = $1 "
                    "OR billing_phone = $1 RETURNING customer_gid",
                    phone_e164,
                )
                linked_customer_gids = [
                    str(r["customer_gid"]) for r in order_rows if r["customer_gid"] is not None
                ]
                customers = await conn.execute(
                    "DELETE FROM customers WHERE phone = $1 OR gid = ANY($2::text[])",
                    phone_e164,
                    linked_customer_gids,
                )
                # Staged address-change rows carry the customer's full new shipping address (PII).
                # Not surfaced in DeletionResult (no new field); erased atomically with the rest.
                await conn.execute(
                    "DELETE FROM pending_address_changes WHERE phone_e164 = $1", phone_e164
                )
        return DeletionResult(
            order_mappings=_rows_affected(mappings),
            outbound_messages=_rows_affected(outbound),
            conversations=_rows_affected(convs),
            messages=_rows_affected(msgs),
            pending_actions=_rows_affected(pending),
            order_actions=_rows_affected(actions),
            customers=_rows_affected(customers),
            orders=len(order_rows),
            inbound_images=_rows_affected(images),
            customer_language=_rows_affected(language),
            exchange_requests=_rows_affected(exchanges),
        )

    async def purge_older_than(self, cutoff: datetime) -> DeletionResult:
        """DPDP age-based retention: delete only the deletable tables older than ``cutoff``.

        ``order_mappings`` and ``outbound_messages`` are DELIBERATELY EXCLUDED and are never
        touched by this automatic job — the client decided (round 3, 2026-08-06,
        docs/FR/client-decisions-all.md Q15) that customer/order data (profile, name, phone,
        order history/number/date, products, SKU, payment method, status, spend, count, tags)
        is kept INDEFINITELY. Do NOT re-add DELETEs for those tables here: on-demand
        right-to-erasure (``delete_by_phone`` / POST /admin/erasure) is the only path allowed to
        remove order/outbound rows, and only for a specific number on request.

        Only the "AI conversation history / temporary AI context / processed-message logs /
        operational data" category (client-approved for deletion after 365 days) ages out:
        conversations/messages on ``last_active_at``, pending_actions/order_actions on
        ``created_at``, processed_messages on ``received_at``, customer_language on
        ``updated_at`` (the last time the customer switched). Children first (FK). The
        ``order_mappings``/``outbound_messages`` counts in the returned DeletionResult are
        therefore always 0 (kept indefinitely); processed_messages' blanket count is not
        reported (no phone column, not attributable).
        """
        async with self._pool.acquire() as conn:
            async with conn.transaction():
                # support_cases FK-reference conversations: age them out with their parent.
                # Deleting an OPEN case by retention age is intentional: a conversation
                # inactive for the retention period has no live case.
                await conn.execute(
                    "DELETE FROM support_cases WHERE conversation_id IN "
                    "(SELECT id FROM conversations WHERE last_active_at < $1)",
                    cutoff,
                )
                msgs = await conn.execute(
                    "DELETE FROM messages WHERE conversation_id IN "
                    "(SELECT id FROM conversations WHERE last_active_at < $1)",
                    cutoff,
                )
                convs = await conn.execute(
                    "DELETE FROM conversations WHERE last_active_at < $1", cutoff
                )
                pending = await conn.execute(
                    "DELETE FROM pending_actions WHERE created_at < $1", cutoff
                )
                actions = await conn.execute(
                    "DELETE FROM order_actions WHERE created_at < $1", cutoff
                )
                # Blanket age-out of the dedupe table (no phone column, not attributable).
                await conn.execute("DELETE FROM processed_messages WHERE received_at < $1", cutoff)
                images = await conn.execute(
                    "DELETE FROM inbound_images WHERE created_at < $1", cutoff
                )
                language = await conn.execute(
                    "DELETE FROM customer_language WHERE updated_at < $1", cutoff
                )
                # Short-lived (30 min) address read-backs: nothing may outlive the retention age.
                await conn.execute(
                    "DELETE FROM pending_address_changes WHERE expires_at < $1", cutoff
                )
        return DeletionResult(
            order_mappings=0,  # kept indefinitely — never age-purged (client Q15)
            outbound_messages=0,  # kept indefinitely — never age-purged (client Q15)
            conversations=_rows_affected(convs),
            messages=_rows_affected(msgs),
            pending_actions=_rows_affected(pending),
            order_actions=_rows_affected(actions),
            inbound_images=_rows_affected(images),
            customer_language=_rows_affected(language),
        )

    async def count_orders_by_phone(self, phone_e164: str) -> int:
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT count(*) AS n FROM order_mappings WHERE phone_e164 = $1", phone_e164
            )
        return int(row["n"]) if row else 0

    # --- Phase 5: outbox drain + mutation audit + mapping status ---

    async def claim_queued_outbound(self, limit: int = 20) -> list[OutboundClaim]:
        # Atomic claim: SELECT the oldest queued rows AND flip them to 'processing' in ONE
        # round trip. FOR UPDATE SKIP LOCKED locks the selected rows and makes a concurrent
        # claim skip them, so two overlapping cron runs (one still in flight when the next
        # 1-minute tick fires) can NEVER both receive the same row -> no double-send. The CTE
        # with a row-locking SELECT must run inside an explicit transaction on the connection
        # (same pattern as ingest_order_created above).
        #
        # Stale in-flight rows are NO LONGER reclaimed (owner decision 2026-12-11). A row a killed
        # invocation flipped to 'processing' but never finished sending (Vercel timeout / instance
        # reclaim) has an UNKNOWN outcome (Meta may already have accepted it), so re-queuing it
        # could duplicate an accepted send. Any 'processing' row whose updated_at is older than
        # STALE_PROCESSING_MINUTES is instead expired to TERMINAL 'failed'/'stale_processing' and
        # never resent. (Rows the cron drain's per-run time budget SKIPS are a different case: they
        # were claimed but never sent, so run_outbox_drain RELEASES them back to 'queued' at run end
        # via release_skipped_outbound — they reach this stale expiry only if that release itself
        # was lost to a killed invocation.) That threshold is two
        # orders of magnitude above send_template's 20s timeout, so a genuinely in-flight row
        # (claimed moments ago, fresh updated_at) is never mistaken for abandoned.
        #
        # Age ceiling backstop (NEVER_SENT_MAX_AGE_MINUTES): FIRST expire any queued/processing row
        # older than the ceiling (by created_at) to 'failed'/'never_sent_expired' WITHOUT sending,
        # so a message that sat un-sent for over an hour can never be resurfaced and delivered
        # stale/duplicate by a later drain. The claim WHERE also carries the same created_at guard
        # (defence-in-depth: it holds even if the expiry UPDATE is ever removed). All interval
        # minutes come from trusted int constants, not user input.
        max_age = f"interval '{NEVER_SENT_MAX_AGE_MINUTES} minutes'"
        stale = f"interval '{STALE_PROCESSING_MINUTES} minutes'"
        async with self._pool.acquire() as conn:
            async with conn.transaction():
                # (1) Age ceiling expiry (by created_at) — runs first, so an ancient 'processing'
                # row becomes 'never_sent_expired' and is not double-counted by step (2).
                await conn.execute(
                    "UPDATE outbound_messages"
                    " SET state = 'failed', last_error_code = $1, updated_at = now()"
                    " WHERE state IN ('queued', 'processing')"
                    f"   AND created_at < now() - {max_age}",
                    NEVER_SENT_EXPIRED_CODE,
                )
                # (2) Stale-processing expiry (by updated_at) — a stuck/abandoned send is TERMINAL,
                # never reclaimed/resent.
                await conn.execute(
                    "UPDATE outbound_messages"
                    " SET state = 'failed', last_error_code = $1, updated_at = now()"
                    f"   WHERE state = 'processing' AND updated_at < now() - {stale}",
                    STALE_PROCESSING_CODE,
                )
                # (3) Claim ONLY genuinely 'queued' rows (no stale-'processing' reclaim arm).
                rows = await conn.fetch(
                    "WITH claimed AS ("
                    " SELECT id FROM outbound_messages"
                    " WHERE state = 'queued'"
                    f"   AND created_at >= now() - {max_age}"
                    " ORDER BY created_at"
                    " LIMIT $1"
                    " FOR UPDATE SKIP LOCKED"
                    ")"
                    " UPDATE outbound_messages SET state = 'processing', updated_at = now()"
                    " WHERE id IN (SELECT id FROM claimed)"
                    " RETURNING id, dedupe_key, phone_e164, payload_json, attempts, retry_count",
                    limit,
                )
        return [
            OutboundClaim(
                id=int(r["id"]),
                dedupe_key=str(r["dedupe_key"]),
                phone_e164=str(r["phone_e164"]),
                payload_json=str(r["payload_json"]),
                attempts=int(r["attempts"]),
                retry_count=int(r.get("retry_count") or 0),
            )
            for r in rows
        ]

    async def claim_outbound_by_id(self, id: int) -> OutboundClaim | None:
        # Atomic single-row claim by id for the inline send path (send_inline_outbound): flip the
        # ONE just-created row 'queued' -> 'processing' in one statement, FOR UPDATE SKIP LOCKED so
        # a concurrent/backstop run_outbox_drain's claim skips it — the row can never be claimed by
        # both, so it is never double-sent. WHERE state = 'queued' only (no stale-'processing'
        # expiry here): the inline path only ever targets a freshly-queued row; expiring an
        # abandoned in-flight row to terminal stays claim_queued_outbound's job. Returns None when
        # the row is not (or no longer) 'queued' -> the caller sends nothing.
        async with self._pool.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow(
                    "WITH claimed AS ("
                    " SELECT id FROM outbound_messages"
                    " WHERE id = $1 AND state = 'queued'"
                    " FOR UPDATE SKIP LOCKED"
                    ")"
                    " UPDATE outbound_messages SET state = 'processing', updated_at = now()"
                    " WHERE id IN (SELECT id FROM claimed)"
                    " RETURNING id, dedupe_key, phone_e164, payload_json, attempts, retry_count",
                    id,
                )
        if row is None:
            return None
        return OutboundClaim(
            id=int(row["id"]),
            dedupe_key=str(row["dedupe_key"]),
            phone_e164=str(row["phone_e164"]),
            payload_json=str(row["payload_json"]),
            attempts=int(row["attempts"]),
            retry_count=int(row.get("retry_count") or 0),
        )

    async def mark_outbound_sent(self, id: int, wamid: str | None) -> None:
        async with self._pool.acquire() as conn:
            await conn.execute(
                "UPDATE outbound_messages SET state = 'sent', template_wamid = $2,"
                " updated_at = now() WHERE id = $1",
                id,
                wamid,
            )

    async def apply_outbound_delivery_status(
        self, wamid: str, status: str, error_code: str | None = None
    ) -> str:
        # Existence check + single atomic guarded UPDATE, NOT SELECT-then-conditional-UPDATE:
        # Meta commonly delivers 'delivered' and 'read' milliseconds apart as two separate
        # webhook deliveries, which on serverless can be two CONCURRENT invocations. A read-then-
        # update pair has a race window where both read the same pre-update value, both pass the
        # ordering guard, and the later commit wins -- regressing 'read' back to 'delivered'.
        # Encoding the guard in the UPDATE's WHERE clause makes each UPDATE atomic per row
        # (Postgres row-level locking serializes concurrent same-row UPDATEs, each re-evaluating
        # the WHERE against the just-committed value). The existence check is race-free: a row's
        # template_wamid, once set, never changes.
        # Returns (see base.py): "not_found" if no row has this wamid; "applied" if the guarded
        # UPDATE changed a row (RETURNING id yields a row -- a genuine forward move or a fresh
        # 'failed'); "unchanged" if a row exists but the guard rejected the write (0 rows changed).
        # The WHERE clause below is a faithful mirror of should_apply_delivery_status() in
        # app/core/delivery_status.py -- keep the two in sync.
        async with self._pool.acquire() as conn:
            exists = await conn.fetchval(
                "SELECT 1 FROM outbound_messages WHERE template_wamid = $1", wamid
            )
            if exists is None:
                return "not_found"
            # last_error_code = COALESCE($3, last_error_code) captures Meta's delivery-failure code
            # on the applied write without clearing a previously-stored code when $3 is NULL. It
            # rides inside the SAME guarded UPDATE, so it only writes when the WHERE guard passes --
            # the WHERE clause itself is unchanged (still a faithful mirror of
            # should_apply_delivery_status; keep the two in sync).
            applied_id = await conn.fetchval(
                "UPDATE outbound_messages SET delivery_status = $2,"
                " last_error_code = COALESCE($3, last_error_code), updated_at = now()"
                " WHERE template_wamid = $1"
                "   AND delivery_status IS DISTINCT FROM 'failed'"
                "   AND ("
                "     $2 = 'failed'"
                "     OR ("
                "       $2 IN ('sent', 'delivered', 'read')"
                "       AND ("
                "         delivery_status IS NULL"
                "         OR (CASE delivery_status WHEN 'sent' THEN 0 WHEN 'delivered' THEN 1"
                "             WHEN 'read' THEN 2 ELSE -1 END)"
                "            < (CASE $2 WHEN 'sent' THEN 0 WHEN 'delivered' THEN 1"
                "               WHEN 'read' THEN 2 ELSE -1 END)"
                "       )"
                "     )"
                "   )"
                " RETURNING id",
                wamid,
                status,
                error_code,
            )
        return "applied" if applied_id is not None else "unchanged"

    async def get_outbound_retry_info(self, wamid: str) -> OutboundRetryInfo | None:
        # Looked up by the row's CURRENT template_wamid (uses idx_outbound_template_wamid), the same
        # routing key apply_outbound_delivery_status uses. Read-only.
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT id, phone_e164, payload_json, retry_count, last_error_code"
                " FROM outbound_messages WHERE template_wamid = $1",
                wamid,
            )
        if row is None:
            return None
        return OutboundRetryInfo(
            id=int(row["id"]),
            phone_e164=str(row["phone_e164"]),
            payload_json=str(row["payload_json"]),
            retry_count=int(row["retry_count"]),
            last_error_code=(
                None if row["last_error_code"] is None else str(row["last_error_code"])
            ),
        )

    async def record_outbound_retry(self, id: int, new_wamid: str | None) -> None:
        # Always increment retry_count. A non-None new_wamid means the resend succeeded and got a
        # fresh wamid -> reassign template_wamid to it and reset delivery_status to NULL (the fresh
        # send awaits its own delivery/read confirmation). A None new_wamid (resend could not be
        # sent / kill-switch-suppressed) increments the count only, leaving wamid/status as-is.
        async with self._pool.acquire() as conn:
            if new_wamid is not None:
                await conn.execute(
                    "UPDATE outbound_messages SET retry_count = retry_count + 1,"
                    " template_wamid = $2, delivery_status = NULL, updated_at = now()"
                    " WHERE id = $1",
                    id,
                    new_wamid,
                )
            else:
                await conn.execute(
                    "UPDATE outbound_messages SET retry_count = retry_count + 1, updated_at = now()"
                    " WHERE id = $1",
                    id,
                )

    async def mark_outbound_suppressed(self, id: int, code: str | None = None) -> None:
        async with self._pool.acquire() as conn:
            await conn.execute(
                "UPDATE outbound_messages SET state = 'suppressed',"
                " last_error_code = COALESCE($2, last_error_code), updated_at = now()"
                " WHERE id = $1",
                id,
                code,
            )

    async def requeue_inline_timeout_once(self, id: int) -> bool:
        # Guarded single-statement flip: a row already resent (retry_count >= 1), already 'sent'
        # by the shielded success write, or in any other state matches 0 rows.
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "UPDATE outbound_messages SET state = 'queued', retry_count = retry_count + 1,"
                " last_error_code = $2, updated_at = now()"
                " WHERE id = $1 AND state = 'processing' AND retry_count = 0 RETURNING id",
                id,
                INLINE_TIMEOUT_REQUEUED_CODE,
            )
        return row is not None

    async def get_fulfillment_notify_state(
        self, fulfillment_gid: str
    ) -> FulfillmentNotifyState | None:
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT f.order_gid, (o.cancelled_at IS NOT NULL) AS order_cancelled,"
                " f.shipment_status, p.state AS confirmation_state"
                " FROM fulfillments f JOIN orders o ON o.gid = f.order_gid"
                " LEFT JOIN pending_delivery_confirmations p ON p.fulfillment_gid = f.gid"
                " WHERE f.gid = $1",
                fulfillment_gid,
            )
        if row is None:
            return None
        return FulfillmentNotifyState(
            order_gid=str(row["order_gid"]),
            order_cancelled=bool(row["order_cancelled"]),
            shipment_status=row["shipment_status"],
            delivery_confirmation_state=row["confirmation_state"],
        )

    async def find_transit_candidates(
        self,
        *,
        shipped_after: datetime,
        checked_before: datetime,
        limit: int,
    ) -> list[TransitCandidate]:
        # Small table (a few thousand fulfillments): the created_at range + joins need no new
        # index. No upper created_at bound, and a fulfillment that already has a delayed message
        # is still a candidate (it can still be delivered/returned).
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT f.gid, f.order_gid, f.tracking_number, f.created_at"
                " FROM fulfillments f JOIN orders o ON o.gid = f.order_gid"
                " WHERE f.created_at >= $1"
                "   AND o.cancelled_at IS NULL"
                "   AND f.tracking_number IS NOT NULL AND f.tracking_number <> ''"
                "   AND (f.shipment_status IS NULL OR NOT (f.shipment_status = ANY($2::text[])))"
                "   AND (f.tracking_checked_at IS NULL OR f.tracking_checked_at < $3)"
                "   AND NOT EXISTS (SELECT 1 FROM pending_delivery_confirmations p"
                "                   WHERE p.fulfillment_gid = f.gid)"
                " ORDER BY f.tracking_checked_at ASC NULLS FIRST, f.created_at ASC"
                " LIMIT $4",
                shipped_after,
                list(TRANSIT_SWEEP_EXCLUDED_STATES),
                checked_before,
                limit,
            )
        return [
            TransitCandidate(
                fulfillment_gid=str(r["gid"]),
                order_gid=str(r["order_gid"]),
                tracking_number=str(r["tracking_number"]),
                shipped_at=r["created_at"],
            )
            for r in rows
        ]

    async def mark_outbound_undeliverable(self, id: int, code: str) -> None:
        async with self._pool.acquire() as conn:
            await conn.execute(
                "UPDATE outbound_messages SET state = 'undeliverable', last_error_code = $2,"
                " updated_at = now() WHERE id = $1",
                id,
                code,
            )

    async def bump_outbound_attempt(self, id: int, code: str, max_attempts: int = 5) -> str:
        # `attempts` in the CASE/SET refers to the pre-update value, so `attempts + 1` is the new
        # count. RETURNING gives the resulting state so the caller learns 'queued' vs 'failed'.
        # A retryable failure moves the row 'processing' -> 'queued' so a LATER cron run can
        # re-claim and re-send it; only once attempts hit max_attempts does it go to 'failed'.
        # It must NOT be left in 'processing' (a lingering 'processing' row is never re-sent — the
        # claim's stale expiry turns it TERMINAL). Explicit ELSE 'queued', never ELSE state, is the
        # whole point.
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "UPDATE outbound_messages"
                " SET attempts = attempts + 1, last_error_code = $2,"
                " state = CASE WHEN attempts + 1 >= $3 THEN 'failed' ELSE 'queued' END,"
                " updated_at = now()"
                " WHERE id = $1 RETURNING state",
                id,
                code,
                max_attempts,
            )
        return str(row["state"]) if row else "failed"

    async def fail_outbound_if_processing(self, id: int, code: str) -> None:
        # Terminal 'processing' -> 'failed' write for the inline send path, guarded on the current
        # state in the WHERE clause so it is a strict no-op on any non-'processing' row. The guard
        # makes it safe to race against the shielded 'sent' write: if that write already landed
        # (state = 'sent'), this UPDATE matches 0 rows and never clobbers it. It NEVER requeues —
        # Meta may already have accepted the message, so an auto-resend would duplicate it.
        async with self._pool.acquire() as conn:
            await conn.execute(
                "UPDATE outbound_messages SET state = 'failed', last_error_code = $2,"
                " updated_at = now() WHERE id = $1 AND state = 'processing'",
                id,
                code,
            )

    async def release_skipped_outbound(self, ids: list[int]) -> None:
        # Put rows the cron drain CLAIMED but SKIPPED (its per-run time budget expired before their
        # turn) back to 'queued' so the NEXT run re-claims and sends them. Each was never sent, so
        # its outcome is KNOWN -- this is a deferral, not a drop. `AND state = 'processing'` guards
        # it to still-claimed rows only: it never touches an attempted row (a mid-send row that the
        # send path already moved to sent/failed, or a row another writer requeued), so it can never
        # resend a message Meta may have accepted. last_error_code is deliberately left untouched.
        if not ids:
            return
        async with self._pool.acquire() as conn:
            await conn.execute(
                "UPDATE outbound_messages SET state = 'queued', updated_at = now()"
                " WHERE id = ANY($1::bigint[]) AND state = 'processing'",
                ids,
            )

    async def set_mapping_status(self, order_gid: str, status: str) -> None:
        async with self._pool.acquire() as conn:
            await conn.execute(
                "UPDATE order_mappings SET status = $2, updated_at = now() WHERE order_gid = $1",
                order_gid,
                status,
            )

    async def advance_mapping_status_from(
        self, order_gid: str, new_status: str, allowed_from: Collection[str]
    ) -> bool:
        # Conditional transition: write only when the current status is still one of allowed_from,
        # so a confirm can never clobber an already-answered status (confirmed / cancel_requested /
        # cancel_reconciling / cancelled). One atomic statement; the command tag reports row count.
        async with self._pool.acquire() as conn:
            result = await conn.execute(
                "UPDATE order_mappings SET status = $2, updated_at = now()"
                " WHERE order_gid = $1 AND status = ANY($3)",
                order_gid,
                new_status,
                list(allowed_from),
            )
        return _rows_affected(result) == 1

    async def set_address_due(self, order_gid: str, due_at: datetime) -> None:
        # Earlier-wins (a COD Confirm tap pulls it forward, never back); inert once the prompt was
        # sent or skipped. Deliberately leaves updated_at alone: the reminder sweep ages off it.
        async with self._pool.acquire() as conn:
            await conn.execute(
                "UPDATE order_mappings"
                " SET address_due_at = LEAST(COALESCE(address_due_at, $2), $2)"
                " WHERE order_gid = $1 AND address_sent_at IS NULL"
                " AND address_skip_reason IS NULL",
                order_gid,
                due_at,
            )

    async def find_due_address_prompts(
        self, now: datetime, limit: int = 25
    ) -> list[DueAddressPrompt]:
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT order_gid, phone_e164, address_due_at FROM order_mappings"
                " WHERE address_due_at IS NOT NULL AND address_due_at <= $1"
                " AND address_sent_at IS NULL AND address_skip_reason IS NULL"
                " ORDER BY address_due_at LIMIT $2",
                now,
                limit,
            )
        return [
            DueAddressPrompt(
                str(r["order_gid"]),
                None if r["phone_e164"] is None else str(r["phone_e164"]),
                r["address_due_at"],
            )
            for r in rows
        ]

    async def finish_address_prompt(self, order_gid: str, skip_reason: str | None) -> None:
        async with self._pool.acquire() as conn:
            if skip_reason is None:
                await conn.execute(
                    "UPDATE order_mappings SET address_sent_at = now() WHERE order_gid = $1",
                    order_gid,
                )
            else:
                await conn.execute(
                    "UPDATE order_mappings SET address_skip_reason = $2 WHERE order_gid = $1",
                    order_gid,
                    skip_reason,
                )

    async def find_unchecked_pincode(
        self, created_after: datetime | None, created_before: datetime | None, limit: int = 25
    ) -> list[UncheckedPincode]:
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT order_gid, created_at FROM order_mappings"
                " WHERE pincode_checked_at IS NULL"
                " AND ($1::timestamptz IS NULL OR created_at >= $1)"
                " AND ($2::timestamptz IS NULL OR created_at < $2)"
                " ORDER BY created_at DESC LIMIT $3",
                created_after,
                created_before,
                limit,
            )
        return [UncheckedPincode(str(r["order_gid"]), r["created_at"]) for r in rows]

    async def record_pincode_check(
        self, order_gid: str, status: str, now: datetime, warn_due_at: datetime | None
    ) -> None:
        # Deliberately leaves updated_at alone: the reminder sweep ages off it. A hard status
        # keeps an existing due time (a re-check never pushes it back); any other clears it.
        async with self._pool.acquire() as conn:
            await conn.execute(
                "UPDATE order_mappings SET pincode_status = $2, pincode_checked_at = $3,"
                " pincode_warn_due_at = CASE WHEN $2 IN ('invalid', 'state_mismatch')"
                " THEN COALESCE(pincode_warn_due_at, $4) ELSE NULL END"
                " WHERE order_gid = $1",
                order_gid,
                status,
                now,
                warn_due_at,
            )

    async def claim_pincode_alert(self, order_gid: str, now: datetime) -> bool:
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "UPDATE order_mappings SET pincode_alerted_at = $2"
                " WHERE order_gid = $1 AND pincode_alerted_at IS NULL RETURNING 1",
                order_gid,
                now,
            )
        return row is not None

    async def release_pincode_alert(self, order_gid: str) -> None:
        async with self._pool.acquire() as conn:
            await conn.execute(
                "UPDATE order_mappings SET pincode_alerted_at = NULL WHERE order_gid = $1",
                order_gid,
            )

    async def find_due_pincode_warnings(
        self, now: datetime, limit: int = 25
    ) -> list[DuePincodeWarning]:
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT order_gid, phone_e164, pincode_warn_due_at FROM order_mappings"
                " WHERE pincode_warn_due_at <= $1 AND pincode_warn_sent_at IS NULL"
                " AND pincode_warn_skip_reason IS NULL AND pincode_review_at IS NULL"
                " AND phone_e164 IS NOT NULL"
                " ORDER BY pincode_warn_due_at LIMIT $2",
                now,
                limit,
            )
        return [
            DuePincodeWarning(str(r["order_gid"]), str(r["phone_e164"]), r["pincode_warn_due_at"])
            for r in rows
        ]

    async def finish_pincode_warning(self, order_gid: str, skip_reason: str | None) -> None:
        async with self._pool.acquire() as conn:
            await conn.execute(
                "UPDATE order_mappings SET"
                " pincode_warn_sent_at = CASE WHEN $2::text IS NULL THEN now() END,"
                " pincode_warn_skip_reason = $2 WHERE order_gid = $1",
                order_gid,
                skip_reason,
            )

    async def mark_pincode_review(self, order_gid: str, now: datetime) -> None:
        async with self._pool.acquire() as conn:
            await conn.execute(
                "UPDATE order_mappings SET pincode_review_at = $2"
                " WHERE order_gid = $1 AND pincode_review_at IS NULL",
                order_gid,
                now,
            )

    async def claim_address_failed_alert(self, order_gid: str, now: datetime) -> bool:
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "UPDATE order_mappings SET address_failed_alerted_at = $2"
                " WHERE order_gid = $1 AND address_failed_alerted_at IS NULL RETURNING 1",
                order_gid,
                now,
            )
        return row is not None

    async def release_address_failed_alert(self, order_gid: str) -> None:
        async with self._pool.acquire() as conn:
            await conn.execute(
                "UPDATE order_mappings SET address_failed_alerted_at = NULL WHERE order_gid = $1",
                order_gid,
            )

    async def create_pending_address(
        self,
        order_gid: str,
        phone_e164: str,
        address_json: str,
        now: datetime,
        expires_at: datetime,
    ) -> int:
        async with self._pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    "UPDATE pending_address_changes SET state = 'superseded'"
                    " WHERE order_gid = $1 AND state = 'pending'",
                    order_gid,
                )
                await conn.execute(
                    "DELETE FROM pending_address_changes WHERE expires_at < $1",
                    now,
                )
                new_id = await conn.fetchval(
                    "INSERT INTO pending_address_changes"
                    " (order_gid, phone_e164, address_json, expires_at)"
                    " VALUES ($1, $2, $3, $4) RETURNING id",
                    order_gid,
                    phone_e164,
                    address_json,
                    expires_at,
                )
        return int(new_id)

    async def consume_pending_address(
        self, pending_id: int, order_gid: str, phone_e164: str, now: datetime
    ) -> PendingAddress | None:
        # One atomic UPDATE ... RETURNING: of two concurrent taps exactly one wins. The row is
        # bound to the phone that created it: a tap from any other number consumes nothing.
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "UPDATE pending_address_changes SET state = 'used'"
                " WHERE id = $1 AND order_gid = $2 AND phone_e164 = $3"
                " AND state = 'pending' AND expires_at > $4"
                " RETURNING id, order_gid, phone_e164, address_json, expires_at",
                pending_id,
                order_gid,
                phone_e164,
                now,
            )
        if row is None:
            return None
        return PendingAddress(
            id=int(row["id"]),
            order_gid=str(row["order_gid"]),
            phone_e164=str(row["phone_e164"]),
            address_json=str(row["address_json"]),
            expires_at=row["expires_at"],
        )

    async def pincode_rows(self, pincode: str) -> list[PincodeRow]:
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT pincode, office_name, district, state_code, state_name"
                " FROM pincode_directory WHERE pincode = $1",
                pincode,
            )
        return [
            PincodeRow(
                pincode=str(r["pincode"]),
                office_name=str(r["office_name"]),
                district=str(r["district"]),
                state_code=str(r["state_code"]),
                state_name=str(r["state_name"]),
            )
            for r in rows
        ]

    async def pincode_prefix_state_codes(self, prefix: str) -> frozenset[str]:
        # Validated before querying, so LIKE wildcards (% and _) can never reach the pattern.
        if not is_pincode_prefix(prefix):
            return frozenset()
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT DISTINCT state_code FROM pincode_directory WHERE left(pincode, 3) = $1",
                prefix,
            )
        return frozenset(str(r["state_code"]) for r in rows)

    async def pincode_directory_loaded(self) -> bool:
        # One cheap probe per call (no in-process cache: serverless instances are short-lived and
        # a stale "loaded" answer after a wipe would flag every order).
        async with self._pool.acquire() as conn:
            found = await conn.fetchval("SELECT 1 FROM pincode_directory LIMIT 1")
        return found is not None

    async def pincode_alias_names(self, pincode: str, districts: Sequence[str]) -> list[str]:
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT accepted_name FROM pincode_aliases"
                " WHERE (scope = 'pincode' AND key = $1)"
                " OR (scope = 'district' AND key = ANY($2::text[]))",
                pincode,
                list(districts),
            )
        return [str(r["accepted_name"]) for r in rows]

    async def add_pincode_alias(self, scope: str, key: str, accepted_name: str) -> None:
        async with self._pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO pincode_aliases (scope, key, accepted_name) VALUES ($1, $2, $3)"
                " ON CONFLICT (scope, key, accepted_name) DO NOTHING",
                scope,
                key,
                accepted_name,
            )

    async def list_pincode_aliases(self, limit: int = 500) -> list[PincodeAlias]:
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT id, scope, key, accepted_name FROM pincode_aliases"
                " ORDER BY id DESC LIMIT $1",
                limit,
            )
        return [
            PincodeAlias(
                id=int(r["id"]),
                scope=str(r["scope"]),
                key=str(r["key"]),
                accepted_name=str(r["accepted_name"]),
            )
            for r in rows
        ]

    async def delete_pincode_alias(self, alias_id: int) -> bool:
        async with self._pool.acquire() as conn:
            deleted = await conn.fetchval(
                "DELETE FROM pincode_aliases WHERE id = $1 RETURNING 1", alias_id
            )
        return deleted is not None

    async def replace_pincode_directory(self, rows: Sequence[PincodeRow]) -> int:
        records = [(r.pincode, r.office_name, r.district, r.state_code, r.state_name) for r in rows]
        async with self._pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute("DELETE FROM pincode_directory")
                await conn.copy_records_to_table(
                    "pincode_directory",
                    records=records,
                    columns=["pincode", "office_name", "district", "state_code", "state_name"],
                )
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
        async with self._pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO order_actions (order_gid, action, actor_wa_id, source_wamid,"
                " result, user_errors_json) VALUES ($1, $2, $3, $4, $5, $6)",
                order_gid,
                action,
                actor_wa_id,
                source_wamid,
                result,
                user_errors_json,
            )

    async def get_mapping_phone(self, order_gid: str) -> str | None:
        # The already-E.164 phone that actually held the WhatsApp conversation for this order
        # (order_mappings.phone_e164, written by the signed orders/create webhook). The reconcile
        # notification prefers it over the order's raw Shopify best_phone as the cod_cancel
        # recipient. Returns None when there is no mapping row or no stored phone.
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT phone_e164 FROM order_mappings WHERE order_gid = $1", order_gid
            )
        if row is None or row["phone_e164"] is None:
            return None
        return str(row["phone_e164"])

    async def get_mapping_is_cod(self, order_gid: str) -> bool | None:
        # The order's stored COD flag. The drain uses it to pick a sent order's mapping status
        # (prepaid -> 'confirmed', COD -> 'template_sent'). None when there is no mapping row.
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT is_cod FROM order_mappings WHERE order_gid = $1", order_gid
            )
        if row is None or row["is_cod"] is None:
            return None
        return bool(row["is_cod"])

    async def get_mapping_status(self, order_gid: str) -> str | None:
        # The order's current mapping status, or None when there is no mapping row. The drain uses
        # it to suppress an already-answered order's reminder (C2).
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT status FROM order_mappings WHERE order_gid = $1", order_gid
            )
        return None if row is None else str(row["status"])

    async def orders_awaiting_cancel_reconcile(self, limit: int = 50) -> list[str]:
        # Atomic claim (same idiom as claim_queued_outbound): SELECT the orders still awaiting
        # cancel-reconciliation AND flip each to the transient 'cancel_reconciling' state in ONE
        # round trip inside a transaction. FOR UPDATE SKIP LOCKED makes a concurrent reconcile run
        # skip an already-claimed row, so two overlapping runs can NEVER both claim the same order
        # -> cod_cancel is never double-sent. run_reconcile_cancels advances a claimed row to
        # 'cancelled' on success and reverts it to 'cancel_requested' on any skip/failure so it is
        # never lost. The predicate also RECLAIMS a 'cancel_reconciling' row abandoned by a killed
        # invocation (never finalized or reverted) once it is older than 10 minutes -- two orders
        # of magnitude above a single run's work, so a genuinely in-flight claim is never stolen.
        async with self._pool.acquire() as conn:
            async with conn.transaction():
                rows = await conn.fetch(
                    "WITH claimed AS ("
                    " SELECT order_gid FROM order_mappings"
                    " WHERE status = 'cancel_requested'"
                    " OR (status = 'cancel_reconciling'"
                    " AND updated_at < now() - interval '10 minutes')"
                    " ORDER BY updated_at"
                    " LIMIT $1"
                    " FOR UPDATE SKIP LOCKED"
                    ")"
                    " UPDATE order_mappings SET status = 'cancel_reconciling', updated_at = now()"
                    " WHERE order_gid IN (SELECT order_gid FROM claimed)"
                    " RETURNING order_gid",
                    limit,
                )
        return [str(r["order_gid"]) for r in rows]


class PostgresMessageStore:
    def __init__(self, pool: LazyPool) -> None:
        self._pool = pool

    async def record_if_new(self, message_id: str) -> bool:
        async with self._pool.acquire() as conn:
            result = await conn.execute(
                "INSERT INTO processed_messages (message_id) VALUES ($1) ON CONFLICT DO NOTHING",
                message_id,
            )
        return _rows_affected(result) > 0


def _stored_message(r: asyncpg.Record) -> StoredMessage:
    return StoredMessage(
        role=str(r["role"]),
        content=str(r["content"]),
        created_at=r["created_at"].isoformat() if r["created_at"] else None,
        delivery_status=r["delivery_status"],
        sender=r["sender"],
        id=int(r["id"]),
    )


class PostgresConversationStore:
    def __init__(self, pool: LazyPool) -> None:
        self._pool = pool

    async def get_or_create(self, user_id: str) -> int:
        # Single atomic upsert (relies on the ux_conversations_user_id unique index) instead
        # of SELECT-then-INSERT: two concurrent first-contact messages from the same sender
        # can otherwise both miss the SELECT and both INSERT, splitting history across two
        # conversation ids. ON CONFLICT makes this one round trip with no race window.
        # The conflict branch is a self-assignment (last_active_at = its own value): it does NOT
        # bump recency, it only lets RETURNING hand back the existing row's id. Bumping here
        # corrupted recency -- the admin thread list calls get_or_create purely to materialize a
        # thread_id for display, so every page load used to rewrite up to 50 rows' last_active_at
        # to now(). Genuine activity now bumps via touch() instead. New rows still get
        # DEFAULT now() (schema.sql) on insert.
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "INSERT INTO conversations (user_id) VALUES ($1)"
                " ON CONFLICT (user_id) DO UPDATE SET last_active_at = conversations.last_active_at"
                " RETURNING id",
                user_id,
            )
        return int(row["id"])

    async def touch(self, user_id: str) -> None:
        # Explicit recency bump for genuine customer activity (a real inbound message). The only
        # place last_active_at is set to now() after row creation. No-op if the row is absent.
        async with self._pool.acquire() as conn:
            await conn.execute(
                "UPDATE conversations SET last_active_at = now() WHERE user_id = $1",
                user_id,
            )

    async def get_or_create_batch(self, user_ids: list[str]) -> dict[str, int]:
        # Page-wide get_or_create in ONE round trip (replaces the admin thread list's per-row
        # get_or_create N+1). Same display-only semantics: the ON CONFLICT branch is a
        # self-assignment (no last_active_at bump on an existing row). RETURNING yields a row for
        # both freshly-inserted and conflicting user_ids, so every id comes back. DISTINCT guards
        # against a duplicate in the input tripping "ON CONFLICT ... cannot affect row a second
        # time" (page_phones are already deduped, but this keeps the method safe standalone).
        if not user_ids:
            return {}
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "INSERT INTO conversations (user_id) SELECT DISTINCT unnest($1::text[])"
                " ON CONFLICT (user_id) DO UPDATE SET last_active_at = conversations.last_active_at"
                " RETURNING id, user_id",
                user_ids,
            )
        return {str(r["user_id"]): int(r["id"]) for r in rows}

    async def last_messages_by_user_ids(self, user_ids: list[str]) -> dict[str, StoredMessage]:
        # Most-recent message per user_id in ONE round trip (DISTINCT ON), replacing the admin
        # thread list's per-row find_messages_by_user_id(..., limit=1) preview lookup. Read-only.
        if not user_ids:
            return {}
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT DISTINCT ON (c.user_id) c.user_id, m.id, m.role, m.content, m.created_at,"
                " m.delivery_status, m.sender"
                " FROM messages m JOIN conversations c ON c.id = m.conversation_id"
                " WHERE c.user_id = ANY($1)"
                " ORDER BY c.user_id, m.created_at DESC, m.id DESC",
                user_ids,
            )
        return {str(r["user_id"]): _stored_message(r) for r in rows}

    async def get_user_id(self, conversation_id: int) -> str | None:
        # Read-only reverse lookup (id -> user_id) for the unified thread view; None on unknown id.
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT user_id FROM conversations WHERE id = $1", conversation_id
            )
        return None if row is None else str(row["user_id"])

    async def recent_messages(
        self, conversation_id: int, limit: int, exclude_ids: Sequence[int] = ()
    ) -> list[StoredMessage]:
        # id DESC breaks created_at ties: customer messages are stamped with Meta's whole-second
        # send time, so two sent in the same second must keep their arrival (id) order.
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT id, role, content, created_at, delivery_status, sender FROM messages"
                " WHERE conversation_id = $1 AND NOT (id = ANY($3::bigint[]))"
                " ORDER BY created_at DESC, id DESC LIMIT $2",
                conversation_id,
                limit,
                list(exclude_ids),
            )
        return [_stored_message(r) for r in reversed(rows)]

    async def find_messages_by_user_id(self, user_id: str, limit: int = 100) -> list[StoredMessage]:
        # Genuinely read-only -- unlike get_or_create, a miss (no conversation row for this
        # user_id yet) returns an empty list via the JOIN yielding zero rows, never creates one.
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT m.id, m.role, m.content, m.created_at, m.delivery_status, m.sender"
                " FROM messages m"
                " JOIN conversations c ON c.id = m.conversation_id"
                " WHERE c.user_id = $1 ORDER BY m.created_at DESC, m.id DESC LIMIT $2",
                user_id,
                limit,
            )
        return [_stored_message(r) for r in reversed(rows)]

    async def recent_conversations(
        self, limit: int = 50, *, before: str | None = None, phone_like: str | None = None
    ) -> list[ConversationSummary]:
        # `phone_like` narrows the set for server-side search; `before` (keyset cursor) fetches
        # only conversations strictly older than it. The message-less-row EXISTS filter stays.
        args: list[object] = [limit]
        conditions = ["EXISTS (SELECT 1 FROM messages m WHERE m.conversation_id = c.id)"]
        cursor = _parse_cursor(before)
        if cursor is not None:
            args.append(cursor)
            conditions.append(f"c.last_active_at < ${len(args)}")
        if phone_like:
            args.append(_like_contains(phone_like))
            conditions.append(f"c.user_id ILIKE ${len(args)} ESCAPE '\\'")
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT c.user_id, c.last_active_at FROM conversations c WHERE "
                + " AND ".join(conditions)
                + " ORDER BY c.last_active_at DESC LIMIT $1",
                *args,
            )
        return [
            ConversationSummary(
                user_id=str(r["user_id"]),
                last_active_at=r["last_active_at"].isoformat() if r["last_active_at"] else None,
            )
            for r in rows
        ]

    async def append_message(
        self, conversation_id: int, role: str, content: str, sender: str | None = None
    ) -> int:
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "INSERT INTO messages (conversation_id, role, content, sender, answered) VALUES"
                " ($1, $2, $3, $4, true) RETURNING id",
                conversation_id,
                role,
                content,
                sender,
            )
        return int(row["id"])

    async def append_inbound(
        self, conversation_id: int, content: str, created_at: datetime | None = None
    ) -> int:
        # The customer's send time when known; COALESCE falls back to the DB clock, the same clock
        # domain as every other messages.created_at. The ::timestamptz cast pins $3's type so a
        # None still PREPAREs (error_learnings 2026-12-02: never leave a parameter's type to guess).
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "INSERT INTO messages (conversation_id, role, content, answered, created_at)"
                " VALUES ($1, 'user', $2, false, COALESCE($3::timestamptz, now())) RETURNING id",
                conversation_id,
                content,
                created_at,
            )
        return int(row["id"])

    async def unanswered_user_messages(self, conversation_id: int) -> list[StoredMessage]:
        # Served by the partial index idx_messages_unanswered.
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT id, role, content, created_at, delivery_status, sender FROM messages"
                " WHERE conversation_id = $1 AND role = 'user' AND NOT answered ORDER BY id",
                conversation_id,
            )
        return [_stored_message(r) for r in rows]

    async def mark_answered(self, message_ids: Sequence[int]) -> None:
        if not message_ids:
            return
        async with self._pool.acquire() as conn:
            await conn.execute(
                "UPDATE messages SET answered = true WHERE id = ANY($1::bigint[])",
                list(message_ids),
            )

    async def claim_turn(
        self, conversation_id: int, owner: str, now: datetime, lease_until: datetime
    ) -> bool:
        # ONE atomic conditional UPDATE. Two concurrent claims serialize on the row lock; the
        # second re-evaluates the WHERE after the first commits and matches nothing, so exactly
        # one caller gets a row back. now / lease_until are plain Python timestamps -- each
        # parameter is used once and its type is inferred from its column (no interval math).
        async with self._pool.acquire() as conn:
            claimed = await conn.fetchval(
                "UPDATE conversations SET turn_owner = $2, turn_lease_until = $4"
                " WHERE id = $1 AND (turn_owner IS NULL OR turn_lease_until <= $3)"
                " RETURNING id",
                conversation_id,
                owner,
                now,
                lease_until,
            )
        return claimed is not None

    async def release_turn(self, conversation_id: int, owner: str) -> None:
        async with self._pool.acquire() as conn:
            await conn.execute(
                "UPDATE conversations SET turn_owner = NULL, turn_lease_until = NULL"
                " WHERE id = $1 AND turn_owner = $2",
                conversation_id,
                owner,
            )

    async def set_message_wamid(self, message_id: int, wamid: str) -> None:
        async with self._pool.acquire() as conn:
            await conn.execute("UPDATE messages SET wamid = $2 WHERE id = $1", message_id, wamid)

    async def set_message_delivery_status(self, message_id: int, status: str) -> None:
        async with self._pool.acquire() as conn:
            await conn.execute(
                "UPDATE messages SET delivery_status = $2 WHERE id = $1", message_id, status
            )

    async def apply_message_delivery_status(
        self, wamid: str, status: str, error_code: str | None = None
    ) -> str:
        # Existence check + single atomic guarded UPDATE (see the sibling
        # apply_outbound_delivery_status for the full rationale): a SELECT-then-conditional-UPDATE
        # races when Meta delivers 'delivered' and 'read' as two concurrent webhook invocations,
        # regressing the stored status. A row's wamid, once set, never changes, so the existence
        # check is race-free. Returns (see base.py): "not_found" if no row has this wamid;
        # "applied" if the guarded UPDATE changed a row (RETURNING id yields a row); "unchanged" if
        # a row exists but the guard rejected the write. The WHERE clause is a faithful mirror of
        # should_apply_delivery_status() in app/core/delivery_status.py -- keep the two in sync.
        async with self._pool.acquire() as conn:
            exists = await conn.fetchval("SELECT 1 FROM messages WHERE wamid = $1", wamid)
            if exists is None:
                return "not_found"
            # last_error_code = COALESCE($3, last_error_code): capture Meta's delivery-failure code
            # inside the SAME guarded UPDATE (writes only when the guard passes; a NULL $3 never
            # clears a previously-stored code). WHERE clause unchanged -- keep it a faithful mirror
            # of should_apply_delivery_status.
            applied_id = await conn.fetchval(
                "UPDATE messages SET delivery_status = $2,"
                " last_error_code = COALESCE($3, last_error_code)"
                " WHERE wamid = $1"
                "   AND delivery_status IS DISTINCT FROM 'failed'"
                "   AND ("
                "     $2 = 'failed'"
                "     OR ("
                "       $2 IN ('sent', 'delivered', 'read')"
                "       AND ("
                "         delivery_status IS NULL"
                "         OR (CASE delivery_status WHEN 'sent' THEN 0 WHEN 'delivered' THEN 1"
                "             WHEN 'read' THEN 2 ELSE -1 END)"
                "            < (CASE $2 WHEN 'sent' THEN 0 WHEN 'delivered' THEN 1"
                "               WHEN 'read' THEN 2 ELSE -1 END)"
                "       )"
                "     )"
                "   )"
                " RETURNING id",
                wamid,
                status,
                error_code,
            )
        return "applied" if applied_id is not None else "unchanged"

    async def get_message_retry_info(self, wamid: str) -> MessageRetryInfo | None:
        # Looked up by the row's CURRENT wamid (uses idx_messages_wamid), the same routing key
        # apply_message_delivery_status uses. The messages-table sibling of get_outbound_retry_info.
        # Read-only. Defense-in-depth: only assistant rows ever carry a wamid today, but pin
        # role='assistant' so a future change that stamps an inbound wamid onto a user row can never
        # cause us to "resend" a customer's own message back to them.
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT id, conversation_id, content, retry_count FROM messages "
                "WHERE wamid = $1 AND role = 'assistant'",
                wamid,
            )
        if row is None:
            return None
        return MessageRetryInfo(
            id=int(row["id"]),
            conversation_id=int(row["conversation_id"]),
            content=str(row["content"]),
            retry_count=int(row["retry_count"]),
        )

    async def record_message_retry(self, id: int, new_wamid: str | None) -> None:
        # Always increment retry_count. A non-None new_wamid means the resend succeeded and got a
        # fresh wamid -> reassign wamid to it and reset delivery_status to NULL (the fresh send
        # awaits its own delivery/read confirmation). A None new_wamid (resend could not be sent /
        # kill-switch-suppressed) increments the count only, leaving wamid/status as-is. The
        # messages-table sibling of record_outbound_retry.
        async with self._pool.acquire() as conn:
            if new_wamid is not None:
                await conn.execute(
                    "UPDATE messages SET retry_count = retry_count + 1,"
                    " wamid = $2, delivery_status = NULL WHERE id = $1",
                    id,
                    new_wamid,
                )
            else:
                await conn.execute(
                    "UPDATE messages SET retry_count = retry_count + 1 WHERE id = $1", id
                )

    async def pause_until(self, conversation_id: int, until: datetime) -> None:
        async with self._pool.acquire() as conn:
            await conn.execute(
                "UPDATE conversations SET paused_until = $1 WHERE id = $2", until, conversation_id
            )

    async def get_paused_until(self, conversation_id: int) -> datetime | None:
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT paused_until FROM conversations WHERE id = $1", conversation_id
            )
        return None if row is None else row["paused_until"]

    async def get_paused_until_batch(
        self, conversation_ids: list[int]
    ) -> dict[int, datetime | None]:
        # Page-wide get_paused_until in ONE round trip. Every requested id is present in the result
        # (defaulted to None) so the caller never distinguishes "row absent" from "not paused".
        result: dict[int, datetime | None] = {cid: None for cid in conversation_ids}
        if not conversation_ids:
            return result
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT id, paused_until FROM conversations WHERE id = ANY($1)",
                conversation_ids,
            )
        for r in rows:
            result[int(r["id"])] = r["paused_until"]
        return result

    async def set_ai_muted(self, conversation_id: int, muted: bool) -> None:
        # Per-chat "No more AI" mute (owner decision 2026-12-13). Writes the dedicated ai_muted
        # column -- NOT paused_until -- so a later manual reply (which resets paused_until) cannot
        # silently re-enable the AI. Requires the owner-run add_conversations_ai_muted migration.
        async with self._pool.acquire() as conn:
            await conn.execute(
                "UPDATE conversations SET ai_muted = $1 WHERE id = $2", muted, conversation_id
            )

    async def get_ai_muted(self, conversation_id: int) -> bool:
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT ai_muted FROM conversations WHERE id = $1", conversation_id
            )
        return False if row is None else bool(row["ai_muted"])

    async def get_ai_muted_batch(self, conversation_ids: list[int]) -> dict[int, bool]:
        # Page-wide get_ai_muted in ONE round trip. Every requested id is present in the result
        # (defaulted to False) so the caller never distinguishes "row absent" from "not muted".
        result: dict[int, bool] = {cid: False for cid in conversation_ids}
        if not conversation_ids:
            return result
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT id, ai_muted FROM conversations WHERE id = ANY($1)",
                conversation_ids,
            )
        for r in rows:
            result[int(r["id"])] = bool(r["ai_muted"])
        return result

    async def thread_activity(self, conversation_id: int) -> ThreadActivity | None:
        # Cheap "has this thread changed" signal for the admin chat poll, ONE round trip: the
        # thread's user_id (also the 404 signal -- None means the id does not exist), paused_until,
        # ai_muted, and MAX(messages.created_at). paused_until/ai_muted are returned SEPARATELY,
        # never folded into a GREATEST with the message stamp (see ThreadActivity: a future
        # paused_until would mask a newer customer message, and ai_muted is state not an event).
        # The caller combines this with the ingest/exchange activity.
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT c.user_id, c.paused_until, c.ai_muted,"
                " (SELECT MAX(m.created_at) FROM messages m WHERE m.conversation_id = c.id)"
                "   AS latest_message_at"
                " FROM conversations c WHERE c.id = $1",
                conversation_id,
            )
        if row is None:
            return None
        return ThreadActivity(
            user_id=str(row["user_id"]),
            latest_message_at=row["latest_message_at"],
            paused_until=row["paused_until"],
            ai_muted=bool(row["ai_muted"]),
        )

    async def mark_handoff_attempted(self, conversation_id: int, at: datetime) -> None:
        async with self._pool.acquire() as conn:
            await conn.execute(
                "UPDATE conversations SET handoff_attempted_at = $1 WHERE id = $2",
                at,
                conversation_id,
            )

    async def get_handoff_attempted_at(self, conversation_id: int) -> datetime | None:
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT handoff_attempted_at FROM conversations WHERE id = $1", conversation_id
            )
        return None if row is None else row["handoff_attempted_at"]

    async def mark_read(self, conversation_id: int, at: datetime) -> None:
        # last_read_at is compared against messages.created_at (DB-server DEFAULT now()) in
        # count_unread_messages, but `at` is stamped by the FastAPI process's own clock -- a
        # different clock domain, only NTP-close, not identical. GREATEST($1, now()) guarantees
        # the STORED value is never earlier than the DB's own clock, so the later strict
        # comparison always draws both sides from the same clock domain (see error_learnings.md
        # 2026-08-19 "app-clock vs DB-clock mark_read").
        async with self._pool.acquire() as conn:
            await conn.execute(
                "UPDATE conversations SET last_read_at = GREATEST($1, now()) WHERE id = $2",
                at,
                conversation_id,
            )

    async def count_unread_messages(self, conversation_id: int) -> int:
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT COUNT(*) AS n"
                " FROM messages m"
                " JOIN conversations c ON c.id = m.conversation_id"
                " WHERE m.conversation_id = $1 AND m.role = 'user'"
                "   AND m.created_at > c.last_read_at",
                conversation_id,
            )
        return int(row["n"]) if row is not None else 0

    async def count_unread_messages_batch(self, conversation_ids: list[int]) -> dict[int, int]:
        # Page-wide count_unread_messages in ONE round trip (LEFT JOIN + GROUP BY), replacing the
        # admin thread list's per-row count. Every requested id is present (defaulted to 0) even if
        # it has no unread rows, so the caller never has to distinguish absent from zero. The join
        # predicate mirrors count_unread_messages exactly (role='user' AND created_at>last_read_at).
        result: dict[int, int] = {cid: 0 for cid in conversation_ids}
        if not conversation_ids:
            return result
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT c.id, COUNT(m.id) AS n"
                " FROM conversations c"
                " LEFT JOIN messages m ON m.conversation_id = c.id"
                "   AND m.role = 'user' AND m.created_at > c.last_read_at"
                " WHERE c.id = ANY($1)"
                " GROUP BY c.id",
                conversation_ids,
            )
        for r in rows:
            result[int(r["id"])] = int(r["n"])
        return result


def _exchange_from_row(row: asyncpg.Record) -> ExchangeRequest:
    return ExchangeRequest(
        id=row["id"],
        order_gid=row["order_gid"],
        order_name=row["order_name"],
        phone_e164=row["phone_e164"],
        requested_size=row["requested_size"],
        status=row["status"],
        requested_at=row["requested_at"].isoformat(),
        return_tracking_url=row["return_tracking_url"],
        replacement_tracking_url=row["replacement_tracking_url"],
        updated_at=row["updated_at"].isoformat(),
    )


class PostgresExchangeStore:
    def __init__(self, pool: LazyPool) -> None:
        self._pool = pool

    async def create(
        self,
        order_gid: str,
        order_name: str,
        phone_e164: str,
        requested_size: str,
    ) -> ExchangeRequest:
        try:
            async with self._pool.acquire() as conn:
                row = await conn.fetchrow(
                    "INSERT INTO exchange_requests "
                    "(order_gid, order_name, phone_e164, requested_size) "
                    "VALUES ($1, $2, $3, $4) "
                    "RETURNING id, order_gid, order_name, phone_e164, requested_size, status, "
                    "requested_at, return_tracking_url, replacement_tracking_url, updated_at",
                    order_gid,
                    order_name,
                    phone_e164,
                    requested_size,
                )
        except asyncpg.UniqueViolationError as exc:
            # ux_exchange_requests_active_order lost a race: surface a typed conflict instead of
            # leaking the raw asyncpg error, so the caller can re-read and return the winner.
            raise ExchangeOrderConflict(order_gid) from exc
        return _exchange_from_row(row)

    async def get_by_order_gid(self, order_gid: str) -> ExchangeRequest | None:
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT id, order_gid, order_name, phone_e164, requested_size, status, "
                "requested_at, return_tracking_url, replacement_tracking_url, updated_at "
                "FROM exchange_requests WHERE order_gid = $1",
                order_gid,
            )
        return _exchange_from_row(row) if row else None

    async def list_for_phone(self, phone_e164: str) -> list[ExchangeRequest]:
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT id, order_gid, order_name, phone_e164, requested_size, status, "
                "requested_at, return_tracking_url, replacement_tracking_url, updated_at "
                "FROM exchange_requests WHERE phone_e164 = $1 ORDER BY requested_at DESC",
                phone_e164,
            )
        return [_exchange_from_row(r) for r in rows]

    async def list_for_phones(self, phones: list[str]) -> dict[str, list[ExchangeRequest]]:
        # Page-wide list_for_phone in ONE round trip for the admin thread list. Groups by phone.
        if not phones:
            return {}
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT id, order_gid, order_name, phone_e164, requested_size, status, "
                "requested_at, return_tracking_url, replacement_tracking_url, updated_at "
                "FROM exchange_requests WHERE phone_e164 = ANY($1) ORDER BY requested_at DESC",
                phones,
            )
        result: dict[str, list[ExchangeRequest]] = {}
        for r in rows:
            result.setdefault(str(r["phone_e164"]), []).append(_exchange_from_row(r))
        return result

    async def latest_activity_for_phone(self, phone_e164: str) -> datetime | None:
        # One-scalar "latest exchange activity" for the chat cheap-poll: MAX(updated_at), which is
        # bumped by set_status / set_*_tracking_url, so an exchange status change moves it.
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT MAX(updated_at) AS latest FROM exchange_requests WHERE phone_e164 = $1",
                phone_e164,
            )
        return row["latest"] if row is not None else None

    async def get(self, id: int) -> ExchangeRequest | None:
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT id, order_gid, order_name, phone_e164, requested_size, status, "
                "requested_at, return_tracking_url, replacement_tracking_url, updated_at "
                "FROM exchange_requests WHERE id = $1",
                id,
            )
        return _exchange_from_row(row) if row else None

    async def set_status(self, id: int, status: ExchangeStatus) -> None:
        async with self._pool.acquire() as conn:
            await conn.execute(
                "UPDATE exchange_requests SET status = $1, updated_at = now() WHERE id = $2",
                status,
                id,
            )

    async def set_return_tracking_url(self, id: int, url: str) -> None:
        async with self._pool.acquire() as conn:
            await conn.execute(
                "UPDATE exchange_requests SET return_tracking_url = $1, updated_at = now() "
                "WHERE id = $2",
                url,
                id,
            )

    async def set_replacement_tracking_url(self, id: int, url: str) -> None:
        async with self._pool.acquire() as conn:
            await conn.execute(
                "UPDATE exchange_requests SET replacement_tracking_url = $1, updated_at = now() "
                "WHERE id = $2",
                url,
                id,
            )

    async def delete_by_phone(self, phone_e164: str) -> int:
        # DPDP erasure for a direct caller. The main erasure path deletes exchange_requests inside
        # PostgresIngestStore.delete_by_phone's transaction (atomic); this standalone method mirrors
        # the other stores' delete_by_phone and uses the same dual key (+E.164 and raw no-+ form).
        validate_e164(phone_e164)  # reject "" / non-E.164 before matching (defence in depth)
        async with self._pool.acquire() as conn:
            tag = await conn.execute(
                "DELETE FROM exchange_requests WHERE phone_e164 = ANY(ARRAY[$1, ltrim($1, '+')])",
                phone_e164,
            )
        return _rows_affected(tag)


_CASE_COLUMNS = (
    "id, conversation_id, phone_e164, category, urgency, status, opened_at, "
    "awaiting_human_since, last_customer_msg_at, last_human_reply_at, last_ack_at, "
    "alert_sent_at, reminder_1h_at, reminder_4h_at, reminder_36h_at, resolved_at, resolved_by"
)
# Closed mapping: the only source of a column name ever interpolated into SQL.
_NOTIFY_COLUMN: dict[str, str] = {
    "alert": "alert_sent_at",
    "1h": "reminder_1h_at",
    "4h": "reminder_4h_at",
    "36h": "reminder_36h_at",
}
_OPEN_CASE_ATTEMPTS = 3
_OPEN_CASE_INSERT = (
    "INSERT INTO support_cases (conversation_id, phone_e164, category, urgency, status, "
    "opened_at, awaiting_human_since, last_customer_msg_at) "
    "VALUES ($1, $2, $3, $4, 'open', $5, $5, $5) "
    "ON CONFLICT (conversation_id) WHERE status = 'open' DO NOTHING "
    f"RETURNING {_CASE_COLUMNS}"
)


def _case_from_row(row: asyncpg.Record) -> SupportCase:
    return SupportCase(**{key: row[key] for key in row.keys()})  # columns == dataclass fields


class PostgresCaseStore:
    def __init__(self, pool: LazyPool) -> None:
        self._pool = pool

    async def open_case(
        self,
        conversation_id: int,
        phone_e164: str,
        category: CaseCategory,
        urgency: CaseUrgency,
        now: datetime,
    ) -> tuple[SupportCase, bool]:
        # The partial unique index makes "one open case per conversation" atomic: a racing
        # second insert does nothing and we return the winner's row. If the winner was
        # resolved between our INSERT and SELECT, neither returns a row: retry (bounded).
        async with self._pool.acquire() as conn:
            for _ in range(_OPEN_CASE_ATTEMPTS):
                row = await conn.fetchrow(
                    _OPEN_CASE_INSERT, conversation_id, phone_e164, category, urgency, now
                )
                if row is not None:
                    return _case_from_row(row), True
                existing = await conn.fetchrow(
                    f"SELECT {_CASE_COLUMNS} FROM support_cases "
                    "WHERE conversation_id = $1 AND status = 'open'",
                    conversation_id,
                )
                if existing is not None:
                    return _case_from_row(existing), False
        raise RuntimeError("support case kept vanishing during open_case")

    async def get_open(self, conversation_id: int) -> SupportCase | None:
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                f"SELECT {_CASE_COLUMNS} FROM support_cases "
                "WHERE conversation_id = $1 AND status = 'open'",
                conversation_id,
            )
        return _case_from_row(row) if row is not None else None

    async def touch_customer(self, case_id: int, now: datetime, *, complaint: bool) -> None:
        async with self._pool.acquire() as conn:
            if complaint:
                await conn.execute(
                    "UPDATE support_cases SET last_customer_msg_at = $2, "
                    "reminder_1h_at = CASE WHEN awaiting_human_since IS NULL "
                    "THEN NULL ELSE reminder_1h_at END, "
                    "reminder_4h_at = CASE WHEN awaiting_human_since IS NULL "
                    "THEN NULL ELSE reminder_4h_at END, "
                    "reminder_36h_at = CASE WHEN awaiting_human_since IS NULL "
                    "THEN NULL ELSE reminder_36h_at END, "
                    "awaiting_human_since = COALESCE(awaiting_human_since, $2) "
                    "WHERE id = $1 AND status = 'open'",
                    case_id,
                    now,
                )
            else:
                await conn.execute(
                    "UPDATE support_cases SET last_customer_msg_at = $2 "
                    "WHERE id = $1 AND status = 'open'",
                    case_id,
                    now,
                )

    async def mark_acked(self, case_id: int, now: datetime) -> None:
        async with self._pool.acquire() as conn:
            await conn.execute(
                "UPDATE support_cases SET last_ack_at = $2 WHERE id = $1 AND status = 'open'",
                case_id,
                now,
            )

    async def record_human_reply(
        self, conversation_id: int, phone_e164: str, now: datetime
    ) -> None:
        async with self._pool.acquire() as conn:
            updated = await conn.execute(
                "UPDATE support_cases SET last_human_reply_at = $2, awaiting_human_since = NULL "
                "WHERE conversation_id = $1 AND status = 'open'",
                conversation_id,
                now,
            )
            if _rows_affected(updated) == 0:
                # If a concurrent open_case wins this insert, DO NOTHING leaves that case
                # without this human reply stamp: acceptable (the next reply stamps it).
                await conn.execute(
                    "INSERT INTO support_cases (conversation_id, phone_e164, category, urgency, "
                    "status, opened_at, awaiting_human_since, last_customer_msg_at, "
                    "last_human_reply_at, alert_sent_at) "
                    "VALUES ($1, $2, 'manual', 'normal', 'open', $3, NULL, $3, $3, $3) "
                    "ON CONFLICT (conversation_id) WHERE status = 'open' DO NOTHING",
                    conversation_id,
                    phone_e164,
                    now,
                )

    async def claim_notification(self, case_id: int, kind: NotifyKind, now: datetime) -> bool:
        column = _NOTIFY_COLUMN[kind]  # KeyError on an unknown kind; never caller text in SQL
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                f"UPDATE support_cases SET {column} = $2 "
                f"WHERE id = $1 AND status = 'open' AND {column} IS NULL RETURNING id",
                case_id,
                now,
            )
        return row is not None

    async def release_notification(self, case_id: int, kind: NotifyKind) -> None:
        column = _NOTIFY_COLUMN[kind]
        async with self._pool.acquire() as conn:
            await conn.execute(
                f"UPDATE support_cases SET {column} = NULL WHERE id = $1 AND status = 'open'",
                case_id,
            )

    async def list_open(self) -> list[SupportCase]:
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT {_CASE_COLUMNS} FROM support_cases WHERE status = 'open' ORDER BY id"
            )
        return [_case_from_row(r) for r in rows]

    async def open_case_conversation_ids(self) -> set[int]:
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT conversation_id FROM support_cases WHERE status = 'open'"
            )
        return {int(r["conversation_id"]) for r in rows}

    async def resolve(self, case_id: int, now: datetime, by: str) -> None:
        async with self._pool.acquire() as conn:
            await conn.execute(
                "UPDATE support_cases SET status = 'resolved', resolved_at = $2, resolved_by = $3 "
                "WHERE id = $1 AND status = 'open'",
                case_id,
                now,
                by,
            )

    async def resolve_open_for_conversation(
        self, conversation_id: int, now: datetime, by: str
    ) -> bool:
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "UPDATE support_cases SET status = 'resolved', resolved_at = $2, resolved_by = $3 "
                "WHERE conversation_id = $1 AND status = 'open' RETURNING id",
                conversation_id,
                now,
                by,
            )
        return row is not None

    async def delete_by_phone(self, phone_e164: str) -> int:
        validate_e164(phone_e164)  # reject "" / non-E.164 before matching (defence in depth)
        async with self._pool.acquire() as conn:
            result = await conn.execute(
                "DELETE FROM support_cases WHERE phone_e164 = ANY(ARRAY[$1, ltrim($1, '+')]) "
                "OR conversation_id IN "
                "(SELECT id FROM conversations WHERE user_id = ANY(ARRAY[$1, ltrim($1, '+')]))",
                phone_e164,
            )
        return _rows_affected(result)


# declined_items is the only column whose name differs from its dataclass field (declined), and
# asyncpg hands back a list for a text[] -- _intake_from_row rewrites both so the splat below the
# other columns stays a straight "columns == fields" copy.
_INTAKE_COLUMNS = (
    "id, conversation_id, phone_e164, kind, order_needed, order_gid, order_name, product_text, "
    "photo_count, video_count, order_asks, product_asks, photo_asks, video_asks, started_at, "
    "last_customer_msg_at, status, handed_over_reason, case_id, declined_items"
)
_MEDIA_COLUMNS = (
    "id, conversation_id, phone_e164, intake_id, kind, wa_media_id, mime, size_bytes, "
    "storage_path, status, attempts, claimed_until, created_at"
)
_START_INTAKE_ATTEMPTS = 3
# Dual-keyed (raw wa_id + normalized +E.164) so an erasure also reaches complaint rows whose
# conversation was keyed under a raw wa_id (DPDP gap a, 2026-12-18). Used only by the erasure
# deletes below.
_OWNED_CONVERSATIONS = (
    "(SELECT id FROM conversations WHERE user_id = ANY(ARRAY[$1, ltrim($1, '+')]))"
)


def _intake_from_row(row: asyncpg.Record) -> ComplaintIntake:
    data = dict(row)
    declined = data.pop("declined_items")  # text[] -> tuple[IntakeItem, ...]
    return ComplaintIntake(declined=tuple(declined), **data)  # remaining columns == fields


def _media_from_row(row: asyncpg.Record) -> ComplaintMedia:
    return ComplaintMedia(**{key: row[key] for key in row.keys()})  # columns == fields


class PostgresIntakeStore:
    def __init__(self, pool: LazyPool) -> None:
        self._pool = pool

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
        # The partial unique index makes "one collecting intake per conversation" atomic, the
        # same bounded insert-or-select retry as PostgresCaseStore.open_case.
        async with self._pool.acquire() as conn:
            for _ in range(_START_INTAKE_ATTEMPTS):
                row = await conn.fetchrow(
                    "INSERT INTO complaint_intakes (conversation_id, phone_e164, kind, "
                    "order_needed, order_gid, order_name, started_at, last_customer_msg_at) "
                    "VALUES ($1, $2, $3, $4, $5, $6, $7, $7) "
                    "ON CONFLICT (conversation_id) WHERE status = 'collecting' DO NOTHING "
                    f"RETURNING {_INTAKE_COLUMNS}",
                    conversation_id,
                    phone_e164,
                    kind,
                    order_needed,
                    order_gid,
                    order_name,
                    now,
                )
                if row is not None:
                    return _intake_from_row(row), True
                existing = await conn.fetchrow(
                    f"SELECT {_INTAKE_COLUMNS} FROM complaint_intakes "
                    "WHERE conversation_id = $1 AND status = 'collecting'",
                    conversation_id,
                )
                if existing is not None:
                    return _intake_from_row(existing), False
        raise RuntimeError("complaint intake kept vanishing during start")

    async def get(self, intake_id: int) -> ComplaintIntake | None:
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                f"SELECT {_INTAKE_COLUMNS} FROM complaint_intakes WHERE id = $1", intake_id
            )
        return _intake_from_row(row) if row is not None else None

    async def get_collecting(self, conversation_id: int) -> ComplaintIntake | None:
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                f"SELECT {_INTAKE_COLUMNS} FROM complaint_intakes "
                "WHERE conversation_id = $1 AND status = 'collecting'",
                conversation_id,
            )
        return _intake_from_row(row) if row is not None else None

    async def save_progress(self, intake: ComplaintIntake) -> bool:
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "UPDATE complaint_intakes SET order_gid = $2, order_name = $3, "
                "product_text = $4, photo_count = $5, video_count = $6, order_asks = $7, "
                "product_asks = $8, photo_asks = $9, video_asks = $10, "
                "last_customer_msg_at = $11, declined_items = $12 "
                "WHERE id = $1 AND status = 'collecting' RETURNING id",
                intake.id,
                intake.order_gid,
                intake.order_name,
                intake.product_text,
                intake.photo_count,
                intake.video_count,
                intake.order_asks,
                intake.product_asks,
                intake.photo_asks,
                intake.video_asks,
                intake.last_customer_msg_at,
                list(intake.declined),
            )
        return row is not None

    async def mark_handed_over(self, intake_id: int, reason: HandOverReason) -> bool:
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "UPDATE complaint_intakes SET status = 'handed_over', handed_over_reason = $2 "
                "WHERE id = $1 AND status = 'collecting' RETURNING id",
                intake_id,
                reason,
            )
        return row is not None

    async def reopen(self, intake_id: int) -> None:
        async with self._pool.acquire() as conn:
            await conn.execute(
                "UPDATE complaint_intakes AS i SET status = 'collecting', "
                "handed_over_reason = NULL "
                "WHERE i.id = $1 AND i.status = 'handed_over' AND i.case_id IS NULL "
                "AND NOT EXISTS (SELECT 1 FROM complaint_intakes o "
                "WHERE o.conversation_id = i.conversation_id AND o.status = 'collecting')",
                intake_id,
            )

    async def abandon(self, intake_id: int) -> None:
        async with self._pool.acquire() as conn:
            await conn.execute(
                "UPDATE complaint_intakes SET status = 'abandoned' "
                "WHERE id = $1 AND status = 'collecting'",
                intake_id,
            )

    async def link_case(self, intake_id: int, case_id: int) -> None:
        async with self._pool.acquire() as conn:
            await conn.execute(
                "UPDATE complaint_intakes SET case_id = $2 WHERE id = $1", intake_id, case_id
            )

    async def list_stalled(self, last_msg_before: datetime) -> list[ComplaintIntake]:
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT {_INTAKE_COLUMNS} FROM complaint_intakes "
                "WHERE status = 'collecting' AND last_customer_msg_at <= $1 ORDER BY id LIMIT 50",
                last_msg_before,
            )
        return [_intake_from_row(r) for r in rows]

    async def latest_for_conversation(self, conversation_id: int) -> ComplaintIntake | None:
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                f"SELECT {_INTAKE_COLUMNS} FROM complaint_intakes "
                "WHERE conversation_id = $1 ORDER BY id DESC LIMIT 1",
                conversation_id,
            )
        return _intake_from_row(row) if row is not None else None

    async def delete_by_phone(self, phone_e164: str) -> int:
        validate_e164(phone_e164)  # reject "" / non-E.164 before matching (defence in depth)
        async with self._pool.acquire() as conn:
            result = await conn.execute(
                "DELETE FROM complaint_intakes WHERE phone_e164 = ANY(ARRAY[$1, ltrim($1, '+')]) "
                f"OR conversation_id IN {_OWNED_CONVERSATIONS}",
                phone_e164,
            )
        return _rows_affected(result)


class PostgresMediaStore:
    def __init__(self, pool: LazyPool) -> None:
        self._pool = pool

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
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "INSERT INTO complaint_media (conversation_id, phone_e164, intake_id, kind, "
                "wa_media_id, mime, created_at) VALUES ($1, $2, $3, $4, $5, $6, $7) "
                "ON CONFLICT (wa_media_id) DO NOTHING RETURNING id",
                conversation_id,
                phone_e164,
                intake_id,
                kind,
                wa_media_id,
                mime,
                now,
            )
        return int(row["id"]) if row is not None else None

    async def get(self, media_id: int) -> ComplaintMedia | None:
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                f"SELECT {_MEDIA_COLUMNS} FROM complaint_media WHERE id = $1", media_id
            )
        return _media_from_row(row) if row is not None else None

    async def list_for_conversation(self, conversation_id: int) -> list[ComplaintMedia]:
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT {_MEDIA_COLUMNS} FROM complaint_media WHERE conversation_id = $1 "
                "ORDER BY created_at, id",
                conversation_id,
            )
        return [_media_from_row(r) for r in rows]

    async def delete_by_phone(self, phone_e164: str) -> int:
        validate_e164(phone_e164)  # reject "" / non-E.164 before matching (defence in depth)
        async with self._pool.acquire() as conn:
            result = await conn.execute(
                "DELETE FROM complaint_media WHERE phone_e164 = ANY(ARRAY[$1, ltrim($1, '+')]) "
                f"OR conversation_id IN {_OWNED_CONVERSATIONS}",
                phone_e164,
            )
        return _rows_affected(result)
