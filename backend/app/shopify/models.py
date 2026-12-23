from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from app.core.phone import normalize_phone


@dataclass(frozen=True)
class Money:
    amount: str
    currency: str


def parse_amount(raw: str | None) -> str | None:
    """Validate a Shopify money amount string, returning the trimmed amount when it parses to a
    finite, non-negative ``Decimal`` and ``None`` otherwise, so a caller can fall back to the order
    total. Surrounding whitespace is tolerated; NaN, Infinity and negative values are rejected -- a
    corrupt outstanding figure must never surface to a customer as an amount to pay. ``"0.00"`` is a
    valid amount and is returned unchanged (what a zero balance should DISPLAY is a separate open
    owner decision, deliberately not handled here)."""
    if raw is None:
        return None
    amount = raw.strip()
    try:
        value = Decimal(amount)
    except InvalidOperation:
        return None
    if not (value.is_finite() and value >= 0):
        return None
    return amount


def is_zero_amount(raw: str | None) -> bool:
    """True only when ``raw`` parses to a finite zero amount ("0", "0.00"); any missing,
    unparseable, non-finite or non-zero value is False. Lets COD callers treat a zero OUTSTANDING
    balance (an order fully paid in advance yet COD-charged/tagged) as non-COD-due -- it then shows
    the prepaid "already paid" wording and its full order total, never a "keep ₹0 cash ready" prompt
    (owner decision 2026-12-22). Surrounding whitespace is tolerated."""
    if raw is None:
        return False
    try:
        value = Decimal(raw.strip())
    except (InvalidOperation, AttributeError):
        return False
    return value.is_finite() and value == 0


def order_confirmation_amount(
    total: str, outstanding: str | None, *, is_cod_by_gateway: bool
) -> str:
    """The raw rupee amount an order-confirmation / reminder message should show.

    A COD-by-gateway order with a finite, non-zero ``total_outstanding`` shows that OUTSTANDING
    balance -- a partially-prepaid COD order where an advance was paid online shows the balance
    still due on delivery (e.g. ₹950 on a ₹1,049 order with a ₹99 advance). Every other case shows
    the full ``total``: a prepaid order (the message states that figure as already paid), or a COD
    order whose outstanding is missing, unparseable, non-finite, negative or exactly zero (fully
    paid in advance yet COD-charged -- never surfaced as "₹0", owner decision 2026-12-22). Returned
    UNFORMATTED; the caller applies ``format_amount``. The ONE rule shared by the order_created push
    (``channels.shopify_webhook._order_confirmation_amount``) and the Q17 recompute-at-send reminder
    (``jobs.reminders``) so both apply it identically.
    """
    if not is_cod_by_gateway:
        return total
    parsed = parse_amount(outstanding)
    if parsed is None or is_zero_amount(parsed):
        return total
    return parsed


@dataclass(frozen=True)
class LineItem:
    title: str
    quantity: int
    variant_title: str | None
    price: Money | None
    sku: str | None = None
    # Shopify unique ids, appended with None defaults so the webhook/mirror parsers and every
    # existing LineItem(...) construction keep working. Populated only on the live GraphQL order
    # read; the pre-dispatch size-change flow identifies the line and its variant by these gids.
    gid: str | None = None
    variant_gid: str | None = None
    product_gid: str | None = None
    # Shopify's `currentQuantity`: the quantity STILL on the order after any committed edit
    # (`quantity` keeps the ORIGINAL ordered amount, used for display everywhere else). A removed
    # line reads current_quantity 0 while quantity stays 1, so the size-change flow must gate on
    # the live amount (`live_quantity`), never on `quantity`, to avoid re-offering a dead line.
    # None on the webhook/mirror parsers (no currentQuantity field there) -> falls back to quantity.
    current_quantity: int | None = None

    @property
    def live_quantity(self) -> int:
        """The quantity still on the order right now: ``current_quantity`` when the live read
        supplied it, else the original ``quantity`` (webhook/mirror rows lack currentQuantity)."""
        return self.current_quantity if self.current_quantity is not None else self.quantity


@dataclass(frozen=True)
class Customer:
    gid: str
    first_name: str | None
    last_name: str | None
    email: str | None
    phone: str | None
    address_line1: str | None
    address_line2: str | None
    city: str | None
    state: str | None
    postal_code: str | None
    country: str | None
    # Shopify's own last-modified stamp (raw ISO-8601). Defaulted because only the webhook
    # parsers carry it; the mirror uses it to reject an out-of-order (late retry) write.
    updated_at: str | None = None


@dataclass(frozen=True)
class FulfillmentEvent:
    """One entry in a fulfillment's Shopify tracking timeline (Admin GraphQL `FulfillmentEvent`).

    Live-read path only (`Fulfillment.events`). The RTO-aware "genuinely delivered?" rule scans
    these to tell a real delivery from an attempted/returned one. Both fields are stored raw --
    `status` is Shopify's own `FulfillmentEventStatus` enum, `happened_at` the raw ISO-8601 stamp.
    """

    status: str
    happened_at: str


@dataclass(frozen=True)
class Fulfillment:
    """One Shopify fulfillment (shipment) of an order, carrying its courier/tracking details.

    A single Order can have MULTIPLE fulfillments (split shipments), so orders hold these as a
    tuple. A single fulfillment can itself carry more than one tracking number (rare) -- we keep
    the first, matching the one-tracking-per-row mirror schema. Read-only Q&A enrichment for the
    order-tracking agent (Q10: share the Shopify tracking link when asked); never on a mutation
    path.
    """

    gid: str
    status: str | None
    tracking_company: str | None
    tracking_number: str | None
    tracking_url: str | None
    created_at: str | None = None
    # Shopify's own last-modified stamp (raw ISO-8601). The mirror's out-of-order-delivery guard:
    # a replayed fulfillments/create (label made, tracking empty) arriving AFTER a
    # fulfillments/update (tracking populated) must not revert good tracking. NULL = unknown,
    # which is always writable. Distinct from the mirror's own sync timestamp.
    updated_at: str | None = None
    # Shopify's own delivery timestamp (raw ISO-8601): the date the shipment was actually
    # delivered (Admin GraphQL `Fulfillment.deliveredAt`). None until delivered -- the common
    # case (most fulfillments are pending/in_transit). Populated ONLY on the live GraphQL read
    # path; the REST webhook payload carries no delivery-date field, so a webhook-parsed
    # Fulfillment always leaves this None. Capture-and-store only (no customer-facing use yet).
    delivered_at: str | None = None
    # Shopify's `FulfillmentDisplayStatus` (e.g. DELIVERED, ATTEMPTED_DELIVERY, OUT_FOR_DELIVERY).
    # Populated ONLY on the live GraphQL read path; the RTO-aware delivery rule reads it to decide
    # if a shipment is genuinely delivered vs attempted/returned. None on any webhook/mirror parse.
    display_status: str | None = None
    # The fulfillment's Shopify tracking timeline, oldest-first (ascending by HAPPENED_AT, per the
    # `sortKey: HAPPENED_AT` GraphQL query -- see FulfillmentEvent). GraphQL-read-path only; empty
    # on webhook/mirror parses. The delivery rule scans this for an ATTEMPTED/failure event AFTER a
    # DELIVERED to catch a marked-delivered-then-returned shipment.
    events: tuple[FulfillmentEvent, ...] = ()
    # Our OWN normalized delivery-state mirror column (populated from ad2ship/the events rule). Not
    # a Shopify field -- distinct from display_status. Left defaulted on every read path here; only
    # the mirror write path (IngestStore.set_fulfillment_shipment_status) sets it.
    shipment_status: str | None = None
    # Our OWN cached ad2ship tracking snapshot, written alongside shipment_status by
    # set_fulfillment_shipment_status (Task 7's agent enrichment reads them). Not Shopify fields.
    # Left defaulted on every read path here; only the mirror write path sets them.
    tracking_checked_at: str | None = None  # ISO-8601, when tracking_* was last refreshed
    tracking_city: str | None = None
    tracking_hub: str | None = None
    tracking_last_scan: str | None = None
    tracking_expected_date: str | None = None

    def has_tracking(self) -> bool:
        return bool(self.tracking_number or self.tracking_url)


# The normalized `shipment_status` tokens past which no further movement is expected. Shared by the
# delivery sweep (`jobs/delivery_confirm.py`), the order-tracking agent (`agents/order_tracking.py`)
# and the tracking sweep's "settled" count. `"failure"` is currently unreachable (no writer produces
# it) but kept for forward-compat.
# NOTE: the STORE's forward-only ladder guard (memory.py + postgres.py) uses the WIDER
# LADDER_TERMINAL_STATES (every rank-4 state) instead -- see below -- so a stored
# `cancelled`/`undelivered` is also never regressed. Do not conflate the two sets.
TERMINAL_SHIPMENT_STATES = frozenset({"delivered", "failure", "rto"})

# Forward-only ladder for `shipment_status`. A write whose rank is LOWER than the stored rank is
# ignored (the tracking snapshot is still written). Unknown tokens rank 0, so they never displace
# a known status. `in_city` is derived by the sweep (scan city == delivery city), not an ad2ship
# value. NOTE: store/postgres.py builds its SQL CASE from this dict -- keep it the single source.
STATUS_RANK: dict[str, int] = {
    "in_transit": 1,
    "picked_up": 1,
    "in_city": 2,
    "out_for_delivery": 3,
    "attempted_delivery": 3,
    "delivered": 4,
    "rto": 4,
    "failure": 4,
    "cancelled": 4,
    "undelivered": 4,
}


def status_rank(status: str | None) -> int:
    return STATUS_RANK.get(status or "", 0)


# The ladder's terminal floor: every rank-4 state. Once one is stored it is NEVER overwritten by a
# later write (the forward-only guard uses a strict `>` on rank, so two rank-4 states -- e.g. a
# stored `cancelled` and an incoming `rto` -- are held by THIS set, not the rank compare). Derived
# from STATUS_RANK so adding a rank-4 token updates the in-memory guard and the Postgres SQL at
# once. Distinct from TERMINAL_SHIPMENT_STATES (the narrower delivered/failure/rto set other readers
# use); this one governs only the store's forward-only ladder.
LADDER_TERMINAL_STATES: frozenset[str] = frozenset(
    status for status, rank in STATUS_RANK.items() if rank == 4
)


@dataclass(frozen=True)
class ShippingAddress:
    """An order's shipping address as Shopify holds it (live read only; the DB mirror does not
    carry it). ``province_code`` and ``country_code`` are what ``orderUpdate`` writes back."""

    first_name: str | None
    last_name: str | None
    address1: str | None
    address2: str | None
    city: str | None
    province: str | None
    province_code: str | None
    zip: str | None
    country_code: str | None
    phone: str | None
    company: str | None = None


@dataclass(frozen=True)
class Order:
    gid: str
    name: str
    email: str | None
    phone: str | None
    shipping_phone: str | None
    billing_phone: str | None
    financial_status: str | None
    fulfillment_status: str | None
    cancelled_at: str | None
    tags: tuple[str, ...]
    payment_gateway_names: tuple[str, ...]
    total: Money | None
    customer_locale: str | None
    # The amount still unpaid on the order (Shopify REST `total_outstanding` / GraphQL
    # `totalOutstandingSet.shopMoney.amount`), as a raw amount string in the order currency
    # (`total.currency`). A partial-COD order -- an advance paid online, the balance due on
    # delivery -- has this BELOW `total`. Defaulted None so every existing Order(...) construction
    # and the webhook/live/mirror parsers that do not supply it keep working (fall back to `total`).
    total_outstanding: str | None = None
    line_items: tuple[LineItem, ...] = ()
    customer: Customer | None = None
    # See Customer.updated_at — the mirror's out-of-order-delivery guard.
    updated_at: str | None = None
    # Shopify Order.createdAt, raw ISO-8601 -- the starting point for the delivery-date
    # estimate formula (app/core/delivery_estimate.py). None for orders synced before this
    # field existed; callers that need it must handle that (they do -- see delivery_estimate).
    created_at: str | None = None
    # Split shipments: an order can have several fulfillments, each with its own tracking. Empty
    # until the order is fulfilled. Populated on both read paths (live Shopify query + DB mirror).
    fulfillments: tuple[Fulfillment, ...] = ()
    # Live GraphQL read only (None on webhook/mirror parses). The address flow reads it.
    shipping_address: ShippingAddress | None = None
    # Shopify Order.note -- a free-text staff note. Live GraphQL read only (None on webhook/mirror
    # parses; not persisted in the mirror). The admin Cancel action appends a clearly delimited
    # customer-facing cancellation reason here (core/cancel_source stores + reads it); the bot
    # relays that line when a customer asks why their order was cancelled.
    note: str | None = None
    # Shopify Order.cancelReason (the OrderCancelReason enum: CUSTOMER/DECLINED/FRAUD/INVENTORY/
    # STAFF/OTHER), raw. Live GraphQL read only (None on webhook/mirror parses). None until the
    # order is cancelled. Mapped to a customer-safe phrase before it is ever shown.
    cancel_reason: str | None = None

    def best_phone(self) -> str | None:
        return self.phone or self.shipping_phone or self.billing_phone

    def cash_due_amount(self) -> str:
        """The rupee figure for the COD "cash ready" line on delivery messages: the amount still
        OUTSTANDING (a partial-COD order where an advance was paid online shows the balance -- e.g.
        ₹950 on a ₹1,049 order with a ₹99 advance), falling back to the full order total when
        Shopify supplied no finite, non-negative ``total_outstanding``. Fully-unpaid COD reports
        ``total_outstanding == total``, so its figure is unchanged. Returns "" when neither amount
        is known. Prepaid callers do not use this (their line states the order is already paid)."""
        for amount in (self.total_outstanding, self.total.amount if self.total else None):
            parsed = parse_amount(amount)
            if parsed is not None:
                return parsed
        return ""

    def cod_balance_due(self) -> str | None:
        """The still-outstanding COD balance to surface ALONGSIDE the order total in the admin
        panel's Amount line (e.g. "950.00" on a ₹1,049 COD order with a ₹99 advance already paid),
        or ``None`` when nothing extra should be shown. Deliberately narrower than
        ``cash_due_amount()`` (which always reports a figure, falling back to the total): this is
        the "is there a DISTINCT balance worth showing?" predicate. Returns ``None`` for a non-COD
        order, a missing/unparseable/non-finite/negative ``total_outstanding``, a zero balance, or
        an outstanding equal to the total (fully-unpaid COD) -- each of those keeps the plain
        "Amount: <total>" display. Compared as ``Decimal`` so "1049" and "1049.00" count equal."""
        if not self.is_cod():
            return None
        outstanding = parse_amount(self.total_outstanding)
        if outstanding is None or is_zero_amount(outstanding):
            return None
        total = parse_amount(self.total.amount) if self.total else None
        if total is None or Decimal(outstanding) == Decimal(total):
            return None
        return outstanding

    def is_cod(self) -> bool:
        if any("cash on delivery" in g.lower() for g in self.payment_gateway_names):
            return True
        return any(t.strip().lower() == "cod" for t in self.tags)

    def is_cod_by_gateway(self) -> bool:
        """COD by Shopify's OWN payment gateway only -- deliberately ignores the "cod" tag.

        Security-relevant: this gates the IRREVERSIBLE cancel mutation (and the admin resend of the
        cancel-button template). Unlike ``is_cod()``, it trusts ONLY ``payment_gateway_names``,
        which is Shopify-owned. The tag arm of ``is_cod()`` is written by this app's own
        ``add_tags`` calls (validated only for length/count, not content) and by any third-party
        app / Shopify Flow, so a stray "cod" tag on a genuinely prepaid order could otherwise flip
        it "cancellable". Only Shopify's gateway data may unlock a cancel; ``is_cod()`` stays as-is
        for lower-stakes display use (the "(Cash on Delivery)" note).
        """
        return any("cash on delivery" in g.lower() for g in self.payment_gateway_names)

    def is_cancelled(self) -> bool:
        return self.cancelled_at is not None

    def is_dispatched(self) -> bool:
        """True once Shopify shows any fulfillment state beyond unfulfilled (conservative)."""
        status = self.fulfillment_status
        normalized = status.upper() if isinstance(status, str) else status
        return normalized not in (None, "UNFULFILLED")


@dataclass(frozen=True)
class AuthorizedOrder:
    """Only core.order_resolver may construct this in production code (ADR-004).

    The invariant is enforced at runtime, not just by convention: a value of this
    type guarantees ``verified_phone`` matches one of the order's phones.
    """

    order: Order
    verified_phone: str

    def __post_init__(self) -> None:
        # Normalize BOTH sides before comparing so the check is source-independent: live Shopify
        # supplies phones raw (customer free-text like "98765 43210"), the Postgres mirror stores
        # them E.164-normalized, and the in-memory store now matches. Two representations of the
        # same number are the same number for an ownership check. An unparseable verified_phone
        # (normalize -> None) is rejected, and a None never matches a None order phone, so this
        # never authorizes against an unverifiable number.
        verified = normalize_phone(self.verified_phone)
        order_phones = {
            normalize_phone(p)
            for p in (self.order.phone, self.order.shipping_phone, self.order.billing_phone)
        }
        if not self.verified_phone or verified is None or verified not in order_phones:
            raise ValueError("AuthorizedOrder: verified_phone does not match the order")


@dataclass(frozen=True)
class CancelRequested:
    job_id: str | None


@dataclass(frozen=True)
class FulfillmentOrderInfo:
    """One of an order's ``FulfillmentOrder`` records (the Admin API's unit of fulfillment).

    ``fulfillmentCreate`` fulfills by fulfillment-order id, not by order id, so the admin Dispatch
    action must read these first. ``status`` is Shopify's ``FulfillmentOrderStatus`` enum
    (OPEN / IN_PROGRESS / SCHEDULED / ON_HOLD / INCOMPLETE / CANCELLED / CLOSED); only a fulfillable
    one (``is_fulfillable``) is passed to ``create_fulfillment``.
    """

    gid: str
    status: str | None

    def is_fulfillable(self) -> bool:
        """True for a fulfillment order that still has items to dispatch."""
        return (self.status or "").upper() in ("OPEN", "IN_PROGRESS", "SCHEDULED")


# ------------------------------------------------------------------------- returns (sub-project C)
# The admin "Start return" action (records a Shopify return only -- no refund, no restock, no
# customer message). Reading returns needs the ``read_returns`` scope and creating one needs
# ``write_returns`` (GO-LIVE checklist). The ``ReturnStatus`` string tokens here are Shopify's own
# enum; a missing scope surfaces as ACCESS_DENIED, not as "no returns".

# ReturnStatus values that mean a return is still live (so a new return must NOT be started on top).
_OPEN_RETURN_STATUSES = frozenset({"OPEN", "REQUESTED"})


@dataclass(frozen=True)
class ReturnInfo:
    """One of an order's existing Shopify ``Return`` records (``id`` + ``status``).

    Read-only, used by the admin return/exchange gates to refuse starting work on an order that
    already has an open return. ``status`` is Shopify's ``ReturnStatus`` enum
    (OPEN / CLOSED / DECLINED / REQUESTED / CANCELED), stored raw.
    """

    gid: str
    status: str | None

    def is_open(self) -> bool:
        """True while the return is still live (OPEN/REQUESTED) -- blocks a new return/exchange."""
        return (self.status or "").upper() in _OPEN_RETURN_STATUSES


@dataclass(frozen=True)
class ReturnableLineItem:
    """One still-returnable fulfillment line item (Shopify ``ReturnableFulfillmentLineItem``).

    ``fulfillment_line_item_gid`` is the id a return is recorded against; ``quantity`` is the
    REMAINING returnable amount Shopify reports (delivered quantity minus anything already
    returned/requested), so it is the authoritative upper bound for a new return of that line.
    ``title``/``variant_title`` are carried for the dialog only.
    """

    fulfillment_line_item_gid: str
    quantity: int
    title: str
    variant_title: str | None


@dataclass(frozen=True)
class ReturnContext:
    """An order's live return state: any existing returns plus every still-returnable line.

    Fetched together in one Shopify read so the admin return dialog and both the return and
    exchange gates share a single authoritative snapshot.
    """

    open_returns: tuple[ReturnInfo, ...]
    returnable_line_items: tuple[ReturnableLineItem, ...]

    def has_open_return(self) -> bool:
        return any(r.is_open() for r in self.open_returns)


@dataclass(frozen=True)
class ReturnLineItemInput:
    """One line of a ``returnCreate`` request (admin-validated before it reaches the client).

    ``reason`` is an admin ``ReturnReason`` enum value (e.g. ``DEFECTIVE``); the client maps it to a
    Shopify ``ReturnReasonDefinition`` handle and resolves that handle to a live id at request time
    (``returnReasonDefinitionId`` on the mutation input -- there is no ``returnReason`` enum field
    on ``ReturnLineItemInput``). ``note`` is the optional ``returnReasonNote`` (required by the
    caller for an OTHER reason; already sanitized/capped).
    """

    fulfillment_line_item_gid: str
    quantity: int
    reason: str
    note: str | None = None


@dataclass(frozen=True)
class LineEdit:
    """One change to an EXISTING order line in an admin items-edit session.

    The line is located in the order-edit calculated order by ``variant_gid`` (the variant
    currently on the line), mirroring ``ShopifyClient.edit_order_variant``'s matching. ``quantity``
    is the DESIRED final quantity for the line (``0`` removes it). ``new_variant_gid`` set (and
    different) means swap the line to that variant at ``quantity`` -- the admin size/colour change,
    with no stock check; ``None`` keeps the current variant and only changes the quantity.
    """

    variant_gid: str
    new_variant_gid: str | None
    quantity: int


@dataclass(frozen=True)
class LineAdd:
    """A brand-new line to add to the order in an admin items-edit session (a different product)."""

    variant_gid: str
    quantity: int


# Tavas order numbers are exactly this many digits today (confirmed live: tavas3898,
# tavas9652). Shopify order numbers are sequential, so this WILL need bumping once the store's
# order count crosses 9999 -- a "true today" fact, not a permanent assumption.
ORDER_NUMBER_DIGIT_LENGTH = 4


def normalize_order_name(raw: str, prefix: str = "tavas") -> str:
    name = raw.strip().lstrip("#").lower()
    if name.isdigit():
        return f"{prefix}{name}"
    return name


@dataclass(frozen=True)
class Product:
    gid: str
    title: str
    handle: str
    price: Money | None
    available: bool
    product_type: str | None
    tags: tuple[str, ...]


@dataclass(frozen=True)
class ProductVariantInfo:
    """One sellable variant of a product, read live for the pre-dispatch size change.

    The Thetavas catalog does not track stock in Shopify (every variant is `tracked = false`,
    `inventoryPolicy = DENY`, quantity 0 or negative), so there is no stock quantity to read
    (owner decision 2026-12-12): the only availability gate is `available_for_sale` -- a
    merchant-disabled variant is never offered. `price` is the Money amount string in the shop
    currency (no currency field; INR); `selected_options` is each (option name, value) pair.
    """

    gid: str
    title: str
    price: str
    selected_options: tuple[tuple[str, str], ...]
    available_for_sale: bool
