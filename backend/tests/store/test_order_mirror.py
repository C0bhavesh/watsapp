import os
import uuid
from datetime import UTC, datetime

import pytest

from app.shopify.models import Customer, Fulfillment, LineItem, Money, Order
from app.store.memory import InMemoryIngestStore
from app.store.pg_factory import LazyPool
from app.store.postgres import (
    MAX_MIRROR_LINE_ITEMS,
    PostgresIngestStore,
    _order_number_from_name,
)

DSN = os.environ.get("TEST_DATABASE_URL", "")


def test_order_number_from_name_extracts_digits() -> None:
    assert _order_number_from_name("tavas3733") == 3733


def test_order_number_from_name_no_digits_is_none() -> None:
    assert _order_number_from_name("tavas") is None


def test_order_number_from_name_rejects_overlong_digit_runs() -> None:
    """orders.order_number is a Postgres `integer`; an oversized value raises at the DB layer.

    A date-prefixed or otherwise unusual order name is not a Tavas order number — return None
    rather than binding a value the column cannot hold.
    """
    assert _order_number_from_name("TV20260811-3733") is None
    assert _order_number_from_name("tavas123456789012345") is None
    # Nine digits still fits an int4 and is honoured.
    assert _order_number_from_name("tavas123456789") == 123456789


def test_order_number_from_name_ignores_unicode_digits() -> None:
    # `"²".isdigit()` is True but `int("²")` raises — an unguarded conversion would 500 the
    # signed webhook (same class as the push_staleness_hours ASCII-digit gate).
    assert _order_number_from_name("tavas²") is None
    assert _order_number_from_name("tavas٣٠") is None


def _customer(gid: str = "gid://shopify/Customer/1", **overrides: object) -> Customer:
    base = dict(
        gid=gid,
        first_name="Suman",
        last_name="Bayala",
        email="c@example.com",
        phone="+919999999999",
        address_line1="12 MG Road",
        address_line2=None,
        city="Bengaluru",
        state="Karnataka",
        postal_code="560001",
        country="India",
    )
    base.update(overrides)
    return Customer(**base)  # type: ignore[arg-type]


def _order(gid: str = "gid://shopify/Order/1", **overrides: object) -> Order:
    base = dict(
        gid=gid,
        name="tavas3733",
        email="c@example.com",
        phone=None,
        shipping_phone="+919999999999",
        billing_phone=None,
        financial_status="PENDING",
        fulfillment_status="UNFULFILLED",
        cancelled_at=None,
        tags=("COD",),
        payment_gateway_names=("Cash on Delivery (COD)",),
        total=Money("949.00", "INR"),
        customer_locale="en",
        line_items=(
            LineItem(
                title="Blue Kurti",
                quantity=1,
                variant_title="Blue / M",
                price=Money("999.00", "INR"),
            ),
        ),
        customer=_customer(),
    )
    base.update(overrides)
    return Order(**base)  # type: ignore[arg-type]


def _fulfillment(gid: str = "gid://shopify/Fulfillment/1", **overrides: object) -> Fulfillment:
    base = dict(
        gid=gid,
        status="success",
        tracking_company="Delhivery",
        tracking_number="AWB123",
        tracking_url="https://track/AWB123",
        created_at="2026-08-14T00:00:00+00:00",
    )
    base.update(overrides)
    return Fulfillment(**base)  # type: ignore[arg-type]


async def test_upsert_fulfillment_attaches_to_get_mirrored_order() -> None:
    store = InMemoryIngestStore()
    await store.upsert_order_mirror(_order())
    await store.upsert_fulfillment("gid://shopify/Order/1", _fulfillment())
    result = await store.get_mirrored_order("gid://shopify/Order/1")
    assert result is not None
    assert len(result.fulfillments) == 1
    assert result.fulfillments[0].tracking_number == "AWB123"


async def test_upsert_fulfillment_replaces_by_fulfillment_gid() -> None:
    store = InMemoryIngestStore()
    await store.upsert_order_mirror(_order())
    await store.upsert_fulfillment("gid://shopify/Order/1", _fulfillment(tracking_number="OLD"))
    await store.upsert_fulfillment("gid://shopify/Order/1", _fulfillment(tracking_number="NEW"))
    result = await store.get_mirrored_order("gid://shopify/Order/1")
    assert result is not None
    assert len(result.fulfillments) == 1
    assert result.fulfillments[0].tracking_number == "NEW"


async def test_upsert_fulfillment_supports_split_shipments() -> None:
    # A single order can have MULTIPLE fulfillments (split shipments) -- modelled as a list.
    store = InMemoryIngestStore()
    await store.upsert_order_mirror(_order())
    await store.upsert_fulfillment(
        "gid://shopify/Order/1", _fulfillment(gid="gid://f/1", tracking_number="AWB1")
    )
    await store.upsert_fulfillment(
        "gid://shopify/Order/1", _fulfillment(gid="gid://f/2", tracking_number="AWB2")
    )
    result = await store.get_mirrored_order("gid://shopify/Order/1")
    assert result is not None
    assert {f.tracking_number for f in result.fulfillments} == {"AWB1", "AWB2"}


async def test_upsert_fulfillment_skips_when_order_not_mirrored() -> None:
    # Parity with the Postgres FK (order_gid REFERENCES orders(gid)): a fulfillment for an order
    # we have not mirrored is skipped, not stored, and never raises.
    store = InMemoryIngestStore()
    await store.upsert_fulfillment("gid://shopify/Order/unknown", _fulfillment())
    assert await store.get_mirrored_order("gid://shopify/Order/unknown") is None


async def test_upsert_fulfillment_memory_rejects_stale_shopify_update() -> None:
    # Newer tracking arrives first; a replayed OLDER fulfillments/create with empty tracking must
    # NOT revert it (mirrors the Postgres shopify_updated_at guard).
    store = InMemoryIngestStore()
    await store.upsert_order_mirror(_order())
    await store.upsert_fulfillment(
        "gid://shopify/Order/1",
        _fulfillment(tracking_number="GOOD", updated_at="2026-08-14T05:00:00+00:00"),
    )
    await store.upsert_fulfillment(
        "gid://shopify/Order/1",
        _fulfillment(tracking_number=None, updated_at="2026-08-14T04:00:00+00:00"),
    )
    result = await store.get_mirrored_order("gid://shopify/Order/1")
    assert result is not None
    assert result.fulfillments[0].tracking_number == "GOOD"


async def test_upsert_fulfillment_memory_keeps_delivered_at_when_later_update_lacks_it() -> None:
    # delivered_at is supplied ONLY by the live GraphQL read; a later fulfillments/update webhook
    # (newer stamp, but REST carries no delivery date) legitimately wins the freshness guard yet
    # must NOT wipe the captured delivery date -- parity with the Postgres COALESCE.
    store = InMemoryIngestStore()
    await store.upsert_order_mirror(_order())
    await store.upsert_fulfillment(
        "gid://shopify/Order/1",
        _fulfillment(
            delivered_at="2026-08-15T11:30:00+00:00", updated_at="2026-08-14T05:00:00+00:00"
        ),
    )
    await store.upsert_fulfillment(
        "gid://shopify/Order/1",
        _fulfillment(delivered_at=None, updated_at="2026-08-14T06:00:00+00:00"),
    )
    result = await store.get_mirrored_order("gid://shopify/Order/1")
    assert result is not None
    assert result.fulfillments[0].delivered_at == "2026-08-15T11:30:00+00:00"


async def test_upsert_fulfillment_memory_newer_shopify_update_wins() -> None:
    store = InMemoryIngestStore()
    await store.upsert_order_mirror(_order())
    await store.upsert_fulfillment(
        "gid://shopify/Order/1",
        _fulfillment(tracking_number="OLD", updated_at="2026-08-14T04:00:00+00:00"),
    )
    await store.upsert_fulfillment(
        "gid://shopify/Order/1",
        _fulfillment(tracking_number="NEW", updated_at="2026-08-14T05:00:00+00:00"),
    )
    result = await store.get_mirrored_order("gid://shopify/Order/1")
    assert result is not None
    assert result.fulfillments[0].tracking_number == "NEW"


async def test_upsert_order_mirror_memory_persists_carried_fulfillments() -> None:
    store = InMemoryIngestStore()
    order = _order(fulfillments=(_fulfillment(gid="gid://f/1", tracking_number="AWB-BF"),))
    await store.upsert_order_mirror(order)
    result = await store.get_mirrored_order("gid://shopify/Order/1")
    assert result is not None
    assert [f.tracking_number for f in result.fulfillments] == ["AWB-BF"]


async def test_upsert_order_mirror_memory_round_trips_total_outstanding() -> None:
    store = InMemoryIngestStore()
    await store.upsert_order_mirror(_order(total_outstanding="950.00"))
    result = await store.get_mirrored_order("gid://shopify/Order/1")
    assert result is not None
    assert result.total_outstanding == "950.00"


async def test_delete_by_phone_memory_clears_fulfillments() -> None:
    # DPDP erasure must not leave courier/AWB data for an "erased" customer in the in-memory store
    # (Postgres is safe via ON DELETE CASCADE).
    store = InMemoryIngestStore()
    phone = "+919876500000"
    await store.upsert_order_mirror(
        _order(gid="gid://o1", phone=phone, shipping_phone=None, billing_phone=None, customer=None)
    )
    await store.upsert_fulfillment("gid://o1", _fulfillment(tracking_number="AWB-SECRET"))
    await store.delete_by_phone(phone)
    assert store.fulfillments == {}  # type: ignore[attr-defined]


async def test_get_mirrored_order_without_fulfillments_returns_empty_tuple() -> None:
    store = InMemoryIngestStore()
    await store.upsert_order_mirror(_order())
    result = await store.get_mirrored_order("gid://shopify/Order/1")
    assert result is not None
    assert result.fulfillments == ()


async def test_find_mirrored_orders_by_phone_attaches_fulfillments() -> None:
    store = InMemoryIngestStore()
    phone = "+919876500000"
    await store.upsert_order_mirror(
        _order(gid="gid://o1", phone=phone, shipping_phone=None, billing_phone=None, customer=None)
    )
    await store.upsert_fulfillment("gid://o1", _fulfillment(tracking_number="AWB-O1"))
    results = await store.find_mirrored_orders_by_phone(phone)
    assert len(results) == 1
    assert results[0].fulfillments[0].tracking_number == "AWB-O1"


async def test_upsert_customer_stores_a_new_row() -> None:
    store = InMemoryIngestStore()
    await store.upsert_customer(_customer())
    assert store.customers["gid://shopify/Customer/1"].city == "Bengaluru"  # type: ignore[attr-defined]


async def test_upsert_customer_updates_existing_row_in_place() -> None:
    store = InMemoryIngestStore()
    await store.upsert_customer(_customer())
    await store.upsert_customer(_customer(city="Mumbai"))
    assert len(store.customers) == 1  # type: ignore[attr-defined]
    assert store.customers["gid://shopify/Customer/1"].city == "Mumbai"  # type: ignore[attr-defined]


async def test_upsert_order_mirror_stores_order_and_items_and_customer() -> None:
    store = InMemoryIngestStore()
    await store.upsert_order_mirror(_order())
    assert store.orders["gid://shopify/Order/1"].name == "tavas3733"  # type: ignore[attr-defined]
    assert len(store.order_items["gid://shopify/Order/1"]) == 1  # type: ignore[attr-defined]
    assert store.customers["gid://shopify/Customer/1"].first_name == "Suman"  # type: ignore[attr-defined]


async def test_upsert_order_mirror_without_customer_leaves_no_customer_row() -> None:
    store = InMemoryIngestStore()
    await store.upsert_order_mirror(_order(customer=None))
    assert store.orders["gid://shopify/Order/1"].customer is None  # type: ignore[attr-defined]
    assert store.customers == {}  # type: ignore[attr-defined]


async def test_upsert_order_mirror_normalizes_phones_on_write() -> None:
    # The in-memory store must normalize phones the same way Postgres's `_e164` does on write, so
    # the two IngestStore impls no longer diverge (previously only Postgres normalized). An
    # unparseable value is kept verbatim (degrade, don't discard).
    store = InMemoryIngestStore()
    await store.upsert_order_mirror(
        _order(
            phone="+91 96642 90413",
            shipping_phone="09664290413",
            billing_phone=None,
            customer=_customer(phone="9664290413"),
        )
    )
    stored = store.orders["gid://shopify/Order/1"]
    assert stored.phone == "+919664290413"
    assert stored.shipping_phone == "+919664290413"
    assert stored.billing_phone is None
    assert store.customers["gid://shopify/Customer/1"].phone == "+919664290413"


async def test_upsert_order_mirror_keeps_an_unparseable_phone_verbatim_in_memory() -> None:
    store = InMemoryIngestStore()
    await store.upsert_order_mirror(_order(phone="not-a-phone", customer=None))
    assert store.orders["gid://shopify/Order/1"].phone == "not-a-phone"


async def test_upsert_order_mirror_replaces_items_not_appends() -> None:
    store = InMemoryIngestStore()
    await store.upsert_order_mirror(_order())
    updated = _order(
        line_items=(LineItem(title="New Item", quantity=2, variant_title=None, price=None),)
    )
    await store.upsert_order_mirror(updated)
    items = store.order_items["gid://shopify/Order/1"]  # type: ignore[attr-defined]
    assert len(items) == 1
    assert items[0].title == "New Item"


async def test_customer_exists_reports_only_known_customers() -> None:
    store = InMemoryIngestStore()
    assert await store.customer_exists("gid://shopify/Customer/1") is False
    await store.upsert_customer(_customer())
    assert await store.customer_exists("gid://shopify/Customer/1") is True


class _FakeTx:
    async def __aenter__(self) -> "_FakeTx":
        return self

    async def __aexit__(self, *_: object) -> bool:
        return False


class _RecordingConn:
    """Captures the SQL a mirror upsert runs, without needing a live Postgres."""

    def __init__(self, order_upsert_applied: bool = True) -> None:
        self.executed: list[tuple[str, tuple[object, ...]]] = []
        self.many: list[tuple[str, list[tuple[object, ...]]]] = []
        self._order_upsert_applied = order_upsert_applied

    def transaction(self) -> _FakeTx:
        return _FakeTx()

    async def execute(self, sql: str, *args: object) -> str:
        self.executed.append((" ".join(sql.split()), args))
        return "INSERT 0 1"

    async def executemany(self, sql: str, args: list[tuple[object, ...]]) -> None:
        self.many.append((" ".join(sql.split()), list(args)))

    async def fetchval(self, sql: str, *args: object) -> object:
        self.executed.append((" ".join(sql.split()), args))
        return "gid" if self._order_upsert_applied else None

    @property
    def sql(self) -> str:
        return " ".join(sql for sql, _ in self.executed)


class _FakeAcquire:
    def __init__(self, conn: _RecordingConn) -> None:
        self._conn = conn

    async def __aenter__(self) -> _RecordingConn:
        return self._conn

    async def __aexit__(self, *_: object) -> bool:
        return False


class _FakePool:
    def __init__(self, conn: _RecordingConn) -> None:
        self._conn = conn

    def acquire(self) -> _FakeAcquire:
        return _FakeAcquire(self._conn)


def _pg(conn: _RecordingConn) -> PostgresIngestStore:
    return PostgresIngestStore(_FakePool(conn))  # type: ignore[arg-type]


async def test_pg_mirror_upserts_carry_an_out_of_order_delivery_guard() -> None:
    """Shopify does not guarantee webhook ordering, and a retry can arrive after a newer
    update — without this guard a late replay silently reverts fulfillment_status/cancelled_at.
    A NULL on either side still writes (backfill/payloads without the field)."""
    conn = _RecordingConn()
    await _pg(conn).upsert_order_mirror(_order())

    assert (
        "WHERE orders.updated_at IS NULL OR EXCLUDED.updated_at IS NULL "
        "OR EXCLUDED.updated_at >= orders.updated_at"
    ) in conn.sql
    assert (
        "WHERE customers.updated_at IS NULL OR EXCLUDED.updated_at IS NULL "
        "OR EXCLUDED.updated_at >= customers.updated_at"
    ) in conn.sql


async def test_pg_order_embedded_customer_is_guarded_by_the_orders_updated_at() -> None:
    """The customer row's address is a SNAPSHOT of the ORDER's shipping address.

    Two orders/updated deliveries for the same order can carry an identical customer
    `updated_at` (the customer resource itself did not change) but different addresses, so
    guarding that write on the customer's own stamp lets an older delivery revert the address.
    The order's freshness is the right comparison for order-derived data.
    """
    conn = _RecordingConn()
    await _pg(conn).upsert_order_mirror(
        _order(
            updated_at="2026-08-11T12:00:00+00:00",
            customer=_customer(updated_at="2026-01-01T00:00:00+00:00"),
        )
    )

    customer_sql = [
        (sql, args) for sql, args in conn.executed if sql.startswith("INSERT INTO customers")
    ]
    assert len(customer_sql) == 1
    # $12 is the bound updated_at: the ORDER's stamp, not the customer's own.
    assert customer_sql[0][1][11] == datetime.fromisoformat("2026-08-11T12:00:00+00:00")


async def test_pg_standalone_customer_upsert_keeps_the_customers_own_updated_at() -> None:
    # customers/update IS a genuine customer-resource change, so that path must keep comparing
    # against the customer's own stamp.
    conn = _RecordingConn()
    await _pg(conn).upsert_customer(_customer(updated_at="2026-01-01T00:00:00+00:00"))

    sql, args = conn.executed[0]
    assert sql.startswith("INSERT INTO customers")
    assert args[11] == datetime.fromisoformat("2026-01-01T00:00:00+00:00")


async def test_pg_mirror_normalizes_phones_at_the_write_choke_point() -> None:
    """delete_by_phone matches E.164 exactly, so an unnormalized row survives erasure.

    The webhook parser normalizes; the GraphQL/backfill path stores Shopify's raw string. The
    upsert is the one place both writers pass through, so it normalizes there.
    """
    conn = _RecordingConn()
    await _pg(conn).upsert_order_mirror(
        _order(
            phone="+91 96642 90413",
            shipping_phone="09664290413",
            billing_phone=None,
            customer=_customer(phone="9664290413"),
        )
    )

    orders_sql = [args for sql, args in conn.executed if sql.startswith("INSERT INTO orders")]
    assert orders_sql[0][5] == "+919664290413"  # $6  phone
    assert orders_sql[0][6] == "+919664290413"  # $7  shipping_phone
    assert orders_sql[0][7] is None  # $8  billing_phone stays None
    customers_sql = [args for sql, args in conn.executed if sql.startswith("INSERT INTO customers")]
    assert customers_sql[0][4] == "+919664290413"  # $5  customer phone


async def test_pg_mirror_keeps_an_unparseable_phone_verbatim() -> None:
    # Degrade, don't crash / don't discard: an unparseable value is stored as-is rather than
    # becoming NULL, matching this codebase's phone-handling convention.
    conn = _RecordingConn()
    await _pg(conn).upsert_order_mirror(_order(phone="not-a-phone", customer=None))

    orders_sql = [args for sql, args in conn.executed if sql.startswith("INSERT INTO orders")]
    assert orders_sql[0][5] == "not-a-phone"


async def test_pg_stale_order_upsert_leaves_the_existing_line_items_alone() -> None:
    # The guarded upsert returned no row => this delivery is older than what is stored, so the
    # DELETE+re-INSERT of order_items must not run either (it would install stale items).
    conn = _RecordingConn(order_upsert_applied=False)
    await _pg(conn).upsert_order_mirror(_order())

    assert "DELETE FROM order_items" not in conn.sql
    assert conn.many == []


async def test_pg_line_items_are_capped_and_inserted_in_one_batch() -> None:
    # One INSERT per item, unbounded, inside a transaction holding a row lock on a 5-connection
    # pool shared with the WhatsApp reply path: a huge order could stall live replies.
    conn = _RecordingConn()
    items = tuple(
        LineItem(title=f"Item {i}", quantity=1, variant_title=None, price=None)
        for i in range(MAX_MIRROR_LINE_ITEMS + 10)
    )
    await _pg(conn).upsert_order_mirror(_order(line_items=items))

    assert len(conn.many) == 1
    sql, rows = conn.many[0]
    assert sql.startswith("INSERT INTO order_items")
    assert len(rows) == MAX_MIRROR_LINE_ITEMS


async def test_pg_mirror_upsert_writes_created_at() -> None:
    conn = _RecordingConn()
    await _pg(conn).upsert_order_mirror(_order(created_at="2026-07-28T03:14:46-04:00"))
    orders_sql = [
        (sql, args) for sql, args in conn.executed if sql.startswith("INSERT INTO orders")
    ]
    assert len(orders_sql) == 1
    sql, args = orders_sql[0]
    assert "order_created_at" in sql
    assert args[17] == datetime.fromisoformat("2026-07-28T03:14:46-04:00")  # $18


async def test_pg_mirror_select_reads_order_created_at() -> None:
    # The read query must SELECT the column, not just the write side populate it.
    # PostgresIngestStore.get_mirrored_order uses conn.fetchrow, but find_mirrored_orders_by_phone
    # uses conn.fetch, which _FakeReadConn implements -- use that path to inspect the query text.
    conn = _FakeReadConn([_fake_order_row("gid://a")], [])
    store = PostgresIngestStore(_FakePool(conn))  # type: ignore[arg-type]
    await store.find_mirrored_orders_by_phone("+919876500000")
    assert "o.order_created_at" in conn.fetch_calls[0][0]


async def test_get_mirrored_order_returns_stored_order() -> None:
    store = InMemoryIngestStore()
    await store.upsert_order_mirror(_order())
    result = await store.get_mirrored_order("gid://shopify/Order/1")
    assert result is not None
    assert result.name == "tavas3733"


async def test_upsert_order_mirror_memory_round_trips_created_at() -> None:
    store = InMemoryIngestStore()
    await store.upsert_order_mirror(_order(created_at="2026-07-28T03:14:46-04:00"))
    result = await store.get_mirrored_order("gid://shopify/Order/1")
    assert result is not None
    assert result.created_at == "2026-07-28T03:14:46-04:00"


async def test_get_mirrored_order_missing_returns_none() -> None:
    store = InMemoryIngestStore()
    result = await store.get_mirrored_order("gid://shopify/Order/missing")
    assert result is None


async def test_find_mirrored_order_by_name_normalizes_bare_digits() -> None:
    store = InMemoryIngestStore()
    await store.upsert_order_mirror(_order(name="tavas3733"))
    result = await store.find_mirrored_order_by_name("3733")
    assert result is not None
    assert result.gid == "gid://shopify/Order/1"


async def test_find_mirrored_order_by_name_miss_returns_none() -> None:
    store = InMemoryIngestStore()
    result = await store.find_mirrored_order_by_name("tavas000000000")
    assert result is None


async def test_find_mirrored_orders_by_phone_matches_buyer_or_shipping_phone() -> None:
    # Q16 (docs/FR/client-decisions-all.md, ANSWERED 2026-08-12): the chat-Q&A lookup matches the
    # order's own `o.phone` OR its `o.shipping_phone`. Shopflo checkout frequently leaves the
    # buyer's own top-level phone empty while the shipping contact number is reliably present, so a
    # buyer + a shipping-only order must BOTH surface. Still narrower than delete_by_phone's
    # three-column erasure predicate (billing stays excluded -- see the billing-only negative case).
    store = InMemoryIngestStore()
    phone = "+919876500000"
    await store.upsert_order_mirror(
        _order(
            gid="gid://buyer", phone=phone, shipping_phone=None, billing_phone=None, customer=None
        )
    )
    await store.upsert_order_mirror(
        _order(
            gid="gid://ship-only",
            phone=None,
            shipping_phone=phone,
            billing_phone=None,
            customer=None,
        )
    )
    results = await store.find_mirrored_orders_by_phone(phone)
    assert {o.gid for o in results} == {"gid://buyer", "gid://ship-only"}


async def test_find_mirrored_orders_by_phone_ignores_a_billing_only_match() -> None:
    # Explicit negative case for Q16: billing is still out of scope (never asked for). An order
    # where the number is ONLY the billing contact must NOT come back from the chat-Q&A lookup.
    store = InMemoryIngestStore()
    phone = "+919876500000"
    await store.upsert_order_mirror(
        _order(
            gid="gid://bill-only",
            phone=None,
            shipping_phone=None,
            billing_phone=phone,
            customer=None,
        )
    )
    assert await store.find_mirrored_orders_by_phone(phone) == []


async def test_find_mirrored_orders_by_phone_no_match_returns_empty() -> None:
    store = InMemoryIngestStore()
    results = await store.find_mirrored_orders_by_phone("+919000000000")
    assert results == []


async def test_find_mirrored_orders_by_phone_caps_at_ten() -> None:
    # A backfilled customer with a long order history must not return an unbounded list on the
    # 5-connection pool shared with the live reply path -- cap it at 10 (matching the Shopify
    # fallback's `first: 10`). In-memory mirrors the Postgres cap so the two do not diverge.
    store = InMemoryIngestStore()
    phone = "+919876500000"
    for i in range(15):
        await store.upsert_order_mirror(
            _order(
                gid=f"gid://{i}",
                name=f"tavas{i}",
                phone=phone,
                shipping_phone=None,
                billing_phone=None,
                customer=None,
            )
        )
    results = await store.find_mirrored_orders_by_phone(phone)
    assert len(results) == 10


def _fake_order_row(gid: str, name: str = "tavas1") -> dict[str, object]:
    """A minimal `orders LEFT JOIN customers` row (customer absent) for `_order_from_row`."""
    return {
        "gid": gid,
        "name": name,
        "email": None,
        "phone": None,
        "shipping_phone": None,
        "billing_phone": None,
        "financial_status": None,
        "fulfillment_status": None,
        "cancelled_at": None,
        "tags": None,
        "payment_gateway_names": None,
        "total_amount": None,
        "total_currency": None,
        "customer_locale": None,
        "updated_at": None,
        "order_created_at": None,
        "c_gid": None,
    }


class _FakeReadConn:
    """Serves the reads `find_mirrored_orders_by_phone` makes, recording every SQL sent."""

    def __init__(
        self,
        order_rows: list[dict[str, object]],
        item_rows: list[dict[str, object]],
        fulfillment_rows: list[dict[str, object]] | None = None,
    ) -> None:
        self._order_rows = order_rows
        self._item_rows = item_rows
        self._fulfillment_rows = fulfillment_rows or []
        self.fetch_calls: list[tuple[str, tuple[object, ...]]] = []

    async def fetch(self, sql: str, *args: object) -> list[dict[str, object]]:
        self.fetch_calls.append((" ".join(sql.split()), args))
        if "order_items" in sql:
            return self._item_rows
        if "fulfillments" in sql:
            return self._fulfillment_rows
        return self._order_rows


async def test_find_mirrored_orders_by_phone_pg_caps_and_orders_the_query() -> None:
    conn = _FakeReadConn([_fake_order_row("gid://a")], [])
    store = PostgresIngestStore(_FakePool(conn))  # type: ignore[arg-type]

    await store.find_mirrored_orders_by_phone("+919876500000")

    order_sql = conn.fetch_calls[0][0]
    # Q16 (ANSWERED 2026-08-12): the WHERE clause matches the buyer's own o.phone OR
    # o.shipping_phone (billing stays excluded), the single $1 reused for both columns; NULLS LAST
    # so recent orders are not pushed out of the LIMIT by NULL updated_at rows sorting first; o.gid
    # DESC is a deterministic tiebreaker. (billing_phone still appears in the SELECT list -- so
    # assert on the WHERE..LIMIT span, not raw substrings.)
    assert (
        "WHERE o.phone = $1 OR o.shipping_phone = $1 "
        "ORDER BY o.updated_at DESC NULLS LAST, o.gid DESC LIMIT 10"
    ) in order_sql


async def test_find_mirrored_orders_by_phone_pg_batch_fetches_items_without_n_plus_one() -> None:
    # One SELECT for the orders, then ONE batched SELECT each for every order's items and
    # fulfillments via `= ANY($1)` -- not one round-trip per order (the N+1 the review flagged).
    order_rows = [_fake_order_row("gid://a"), _fake_order_row("gid://b")]
    item_rows = [
        {
            "order_gid": "gid://a",
            "title": "A-item",
            "sku": None,
            "quantity": 1,
            "variant_title": None,
            "price_amount": None,
            "price_currency": None,
        },
        {
            "order_gid": "gid://b",
            "title": "B-item",
            "sku": None,
            "quantity": 2,
            "variant_title": None,
            "price_amount": "10.00",
            "price_currency": "INR",
        },
    ]
    fulfillment_rows = [
        {
            "order_gid": "gid://a",
            "gid": "gid://f/a",
            "status": "success",
            "tracking_company": "Delhivery",
            "tracking_number": "AWB-A",
            "tracking_url": "https://track/AWB-A",
            "created_at": None,
            "shopify_updated_at": datetime(2026, 8, 14, 3, 20, tzinfo=UTC),
            "delivered_at": datetime(2026, 8, 15, 11, 30, tzinfo=UTC),
            "shipment_status": None,
            "tracking_checked_at": None,
            "tracking_city": None,
            "tracking_hub": None,
            "tracking_last_scan": None,
            "tracking_expected_date": None,
        },
    ]
    conn = _FakeReadConn(order_rows, item_rows, fulfillment_rows)
    store = PostgresIngestStore(_FakePool(conn))  # type: ignore[arg-type]

    results = await store.find_mirrored_orders_by_phone("+919876500000")

    # orders + ONE batched items query + ONE batched fulfillments query, not 1 + N
    assert len(conn.fetch_calls) == 3
    assert "order_items" in conn.fetch_calls[1][0] and "= ANY($1)" in conn.fetch_calls[1][0]
    assert "fulfillments" in conn.fetch_calls[2][0] and "= ANY($1)" in conn.fetch_calls[2][0]
    by_gid = {o.gid: o for o in results}
    # Items + fulfillments land on the right order -- no cross-contamination between orders.
    assert [li.title for li in by_gid["gid://a"].line_items] == ["A-item"]
    assert [li.title for li in by_gid["gid://b"].line_items] == ["B-item"]
    assert [f.tracking_number for f in by_gid["gid://a"].fulfillments] == ["AWB-A"]
    # shopify_updated_at is selected and round-trips onto Fulfillment.updated_at (a mirror read no
    # longer drops the freshness stamp the in-memory store returns).
    assert by_gid["gid://a"].fulfillments[0].updated_at == "2026-08-14T03:20:00+00:00"
    # delivered_at round-trips through the batched read too (capture-and-store).
    assert by_gid["gid://a"].fulfillments[0].delivered_at == "2026-08-15T11:30:00+00:00"
    assert by_gid["gid://b"].fulfillments == ()


async def test_find_mirrored_orders_by_phone_pg_skips_child_queries_when_no_orders() -> None:
    conn = _FakeReadConn([], [])
    store = PostgresIngestStore(_FakePool(conn))  # type: ignore[arg-type]

    results = await store.find_mirrored_orders_by_phone("+919000000000")

    assert results == []
    assert len(conn.fetch_calls) == 1  # no orders => no wasted batch child round-trips


async def test_find_mirrored_order_by_name_pg_rejects_invalid_name_without_querying() -> None:
    # Parity with ShopifyClient.find_order_by_name's `re.fullmatch(r"[a-z0-9]+", name)` guard: a
    # normalized name that is not a valid lookup key returns None early, never touching the pool.
    class _ExplodingPool:
        def acquire(self) -> object:
            raise AssertionError("pool must not be acquired for an invalid lookup name")

    store = PostgresIngestStore(_ExplodingPool())  # type: ignore[arg-type]
    assert await store.find_mirrored_order_by_name("bad name!") is None


async def test_upsert_fulfillment_pg_checks_order_exists_then_upserts() -> None:
    conn = _RecordingConn()  # fetchval returns "gid" => order exists
    await _pg(conn).upsert_fulfillment("gid://shopify/Order/1", _fulfillment())

    # First: the order-existence guard (mirrors the customers/update "known only" decision and
    # avoids a bare FK-violation exception on a signed delivery); then the fulfillment upsert.
    assert conn.executed[0][0].startswith("SELECT 1 FROM orders WHERE gid")
    insert_sql = [sql for sql, _ in conn.executed if sql.startswith("INSERT INTO fulfillments")]
    assert len(insert_sql) == 1
    assert "ON CONFLICT (gid) DO UPDATE" in insert_sql[0]


async def test_upsert_fulfillment_pg_skips_when_order_not_mirrored() -> None:
    conn = _RecordingConn(order_upsert_applied=False)  # fetchval returns None => order absent
    await _pg(conn).upsert_fulfillment("gid://shopify/Order/missing", _fulfillment())

    assert "INSERT INTO fulfillments" not in conn.sql


async def test_upsert_fulfillment_pg_carries_out_of_order_delivery_guard() -> None:
    # A replayed fulfillments/create (empty tracking) arriving after a fulfillments/update
    # (tracking populated) must not revert good tracking -- the DO UPDATE is guarded on the
    # fulfillment's OWN Shopify updated_at (shopify_updated_at), like the orders/customers guards.
    conn = _RecordingConn()
    await _pg(conn).upsert_fulfillment("gid://shopify/Order/1", _fulfillment())

    insert_sql = [sql for sql, _ in conn.executed if sql.startswith("INSERT INTO fulfillments")]
    assert len(insert_sql) == 1
    assert "shopify_updated_at" in insert_sql[0]
    assert (
        "WHERE fulfillments.shopify_updated_at IS NULL "
        "OR EXCLUDED.shopify_updated_at >= fulfillments.shopify_updated_at"
    ) in insert_sql[0]


async def test_upsert_fulfillment_pg_persists_delivered_at_stickily() -> None:
    # Shopify's deliveredAt (live GraphQL only) is written; and the DO UPDATE COALESCEs it so a
    # later fulfillments/update webhook -- which under REST carries NO delivery date -- cannot wipe
    # a delivery date already captured. delivered_at is monotonic: once known it never reverts.
    conn = _RecordingConn()
    await _pg(conn).upsert_fulfillment(
        "gid://shopify/Order/1", _fulfillment(delivered_at="2026-08-15T11:30:00+00:00")
    )

    insert_sql = [sql for sql, _ in conn.executed if sql.startswith("INSERT INTO fulfillments")]
    assert len(insert_sql) == 1
    assert "delivered_at" in insert_sql[0]
    assert (
        "delivered_at = COALESCE(EXCLUDED.delivered_at, fulfillments.delivered_at)"
    ) in insert_sql[0]


async def test_upsert_order_mirror_pg_persists_carried_fulfillments() -> None:
    # A backfilled Order carries its fulfillments (attached from the separate live fetch); the
    # mirror write must persist them in the SAME transaction, not silently drop them -- otherwise
    # an already-shipped historical order keeps empty tracking forever.
    conn = _RecordingConn()
    order = _order(fulfillments=(_fulfillment(gid="gid://f/1", tracking_number="AWB-BF"),))
    await _pg(conn).upsert_order_mirror(order)

    fulfillment_inserts = [
        (sql, args) for sql, args in conn.executed if sql.startswith("INSERT INTO fulfillments")
    ]
    assert len(fulfillment_inserts) == 1
    assert "AWB-BF" in fulfillment_inserts[0][1]

    # Same-transaction ATOMICITY is the load-bearing correctness claim: the fulfillment INSERT must
    # run AFTER the orders INSERT (the standalone upsert_fulfillment's existence guard is skipped
    # here precisely because the order row is written first in this same transaction). Assert the
    # call-index ordering on the recording fake, not merely that both ran on the same connection.
    sqls = [sql for sql, _ in conn.executed]
    orders_idx = next(i for i, sql in enumerate(sqls) if sql.startswith("INSERT INTO orders"))
    fulfillment_idx = next(
        i for i, sql in enumerate(sqls) if sql.startswith("INSERT INTO fulfillments")
    )
    assert fulfillment_idx > orders_idx


@pytest.fixture
async def pool():
    p = LazyPool(DSN)
    yield p
    await p.close()


async def _cleanup_orders(
    pool: LazyPool, order_gids: list[str], customer_gids: list[str] | None = None
) -> None:
    """Delete exactly the rows a PG test created, matched by its own generated gids -- never a
    broad delete of the shared test DB. Deleting an order cascades to its order_items and
    fulfillments (schema ON DELETE CASCADE); customers are removed separately AFTER the orders
    (orders.customer_gid is ON DELETE SET NULL, so the order rows must go first)."""
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM orders WHERE gid = ANY($1::text[])", order_gids)
        if customer_gids:
            await conn.execute("DELETE FROM customers WHERE gid = ANY($1::text[])", customer_gids)


@pytest.mark.skipif(not DSN, reason="TEST_DATABASE_URL not set")
async def test_upsert_fulfillment_pg_round_trips_onto_get_mirrored_order(pool: LazyPool) -> None:
    store = PostgresIngestStore(pool)
    gid = f"gid://shopify/Order/{uuid.uuid4()}"
    try:
        await store.upsert_order_mirror(_order(gid=gid, customer=None))
        await store.upsert_fulfillment(gid, _fulfillment(gid=f"gid://f/{uuid.uuid4()}"))

        result = await store.get_mirrored_order(gid)

        assert result is not None
        assert len(result.fulfillments) == 1
        assert result.fulfillments[0].tracking_number == "AWB123"
        assert result.fulfillments[0].tracking_company == "Delhivery"
    finally:
        await _cleanup_orders(pool, [gid])


@pytest.mark.skipif(not DSN, reason="TEST_DATABASE_URL not set")
async def test_upsert_order_mirror_pg_created_at_round_trips(pool: LazyPool) -> None:
    store = PostgresIngestStore(pool)
    gid = f"gid://shopify/Order/{uuid.uuid4()}"
    try:
        await store.upsert_order_mirror(
            _order(gid=gid, customer=None, created_at="2026-07-28T03:14:46-04:00")
        )
        result = await store.get_mirrored_order(gid)
        assert result is not None
        assert result.created_at is not None
        # order_created_at is a Postgres timestamptz, which normalizes to UTC on read -- so the
        # round trip preserves the INSTANT, not Shopify's original offset string. Compare moments,
        # not text (the in-memory store keeps the verbatim offset; the two impls legitimately
        # differ in representation of the same instant).
        assert datetime.fromisoformat(result.created_at) == datetime.fromisoformat(
            "2026-07-28T03:14:46-04:00"
        )
    finally:
        await _cleanup_orders(pool, [gid])


@pytest.mark.skipif(not DSN, reason="TEST_DATABASE_URL not set")
async def test_upsert_order_mirror_pg_total_outstanding_round_trips(pool: LazyPool) -> None:
    store = PostgresIngestStore(pool)
    gid = f"gid://shopify/Order/{uuid.uuid4()}"
    try:
        await store.upsert_order_mirror(
            _order(gid=gid, customer=None, total_outstanding="950.00")
        )
        result = await store.get_mirrored_order(gid)
        assert result is not None
        assert result.total_outstanding == "950.00"
    finally:
        await _cleanup_orders(pool, [gid])


@pytest.mark.skipif(not DSN, reason="TEST_DATABASE_URL not set")
async def test_upsert_fulfillment_pg_cascade_deletes_with_order(pool: LazyPool) -> None:
    store = PostgresIngestStore(pool)
    gid = f"gid://shopify/Order/{uuid.uuid4()}"
    phone = f"+9198{uuid.uuid4().int % 100000000:08d}"
    try:
        await store.upsert_order_mirror(
            _order(gid=gid, phone=phone, shipping_phone=None, billing_phone=None, customer=None)
        )
        await store.upsert_fulfillment(gid, _fulfillment(gid=f"gid://f/{uuid.uuid4()}"))
        await store.delete_by_phone(phone)
        async with pool.acquire() as conn:
            remaining = await conn.fetchval(
                "SELECT count(*) FROM fulfillments WHERE order_gid = $1", gid
            )
        assert remaining == 0
    finally:
        # delete_by_phone above already removes the row on the happy path; this is the safety net
        # for a mid-body failure before that call.
        await _cleanup_orders(pool, [gid])


@pytest.mark.skipif(not DSN, reason="TEST_DATABASE_URL not set")
async def test_upsert_order_mirror_pg_dedupes_customer_and_order_and_items(
    pool: LazyPool,
) -> None:
    store = PostgresIngestStore(pool)
    gid = f"gid://shopify/Order/{uuid.uuid4()}"
    customer_gid = f"gid://shopify/Customer/{uuid.uuid4()}"
    try:
        await store.upsert_order_mirror(_order(gid=gid, customer=_customer(gid=customer_gid)))
        await store.upsert_order_mirror(
            _order(
                gid=gid,
                customer=_customer(gid=customer_gid, city="Mumbai"),
                line_items=(
                    LineItem(title="New Item", quantity=2, variant_title=None, price=None),
                ),
            )
        )
        async with pool.acquire() as conn:
            customer_count = await conn.fetchval(
                "SELECT count(*) FROM customers WHERE gid = $1", customer_gid
            )
            order_count = await conn.fetchval("SELECT count(*) FROM orders WHERE gid = $1", gid)
            items = await conn.fetch("SELECT title FROM order_items WHERE order_gid = $1", gid)
        assert customer_count == 1
        assert order_count == 1
        assert [str(r["title"]) for r in items] == ["New Item"]
    finally:
        await _cleanup_orders(pool, [gid], [customer_gid])


@pytest.mark.skipif(not DSN, reason="TEST_DATABASE_URL not set")
async def test_upsert_order_mirror_pg_older_update_does_not_revert_the_row(
    pool: LazyPool,
) -> None:
    """A late-arriving RETRY of an older orders/updated must not undo a newer state.

    For a terminal order (cancelled/fulfilled, no further updates coming) the reverted value
    would otherwise stick permanently.
    """
    store = PostgresIngestStore(pool)
    gid = f"gid://shopify/Order/{uuid.uuid4()}"
    newer = "2026-08-11T12:00:00+00:00"
    older = "2026-08-11T09:00:00+00:00"
    try:
        await store.upsert_order_mirror(
            _order(gid=gid, customer=None, fulfillment_status="FULFILLED", updated_at=newer)
        )
        await store.upsert_order_mirror(
            _order(gid=gid, customer=None, fulfillment_status="UNFULFILLED", updated_at=older)
        )
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT fulfillment_status, updated_at FROM orders WHERE gid = $1", gid
            )
            items = await conn.fetch("SELECT title FROM order_items WHERE order_gid = $1", gid)
        assert row is not None
        assert str(row["fulfillment_status"]) == "FULFILLED"
        assert row["updated_at"] == datetime.fromisoformat(newer)
        # The stale delivery must not have replaced the items either (the DELETE + re-INSERT is
        # skipped when the guarded upsert returns no row).
        assert [str(r["title"]) for r in items] == ["Blue Kurti"]
    finally:
        await _cleanup_orders(pool, [gid])


@pytest.mark.skipif(not DSN, reason="TEST_DATABASE_URL not set")
async def test_upsert_order_mirror_pg_older_delivery_does_not_revert_the_address(
    pool: LazyPool,
) -> None:
    """Same order, same UNCHANGED customer stamp, different shipping address.

    Guarding the order-embedded customer write on the customer's own updated_at would let the
    older delivery win here; guarding it on the ORDER's updated_at keeps the newer address.
    """
    store = PostgresIngestStore(pool)
    gid = f"gid://shopify/Order/{uuid.uuid4()}"
    customer_gid = f"gid://shopify/Customer/{uuid.uuid4()}"
    unchanged = "2026-01-01T00:00:00+00:00"
    try:
        await store.upsert_order_mirror(
            _order(
                gid=gid,
                updated_at="2026-08-11T12:00:00+00:00",
                customer=_customer(gid=customer_gid, city="Pune", updated_at=unchanged),
            )
        )
        await store.upsert_order_mirror(
            _order(
                gid=gid,
                updated_at="2026-08-11T09:00:00+00:00",
                customer=_customer(gid=customer_gid, city="Mumbai", updated_at=unchanged),
            )
        )
        async with pool.acquire() as conn:
            city = await conn.fetchval("SELECT city FROM customers WHERE gid = $1", customer_gid)
        assert str(city) == "Pune"
    finally:
        await _cleanup_orders(pool, [gid], [customer_gid])


@pytest.mark.skipif(not DSN, reason="TEST_DATABASE_URL not set")
async def test_upsert_customer_pg_older_update_does_not_revert_the_row(pool: LazyPool) -> None:
    store = PostgresIngestStore(pool)
    gid = f"gid://shopify/Customer/{uuid.uuid4()}"
    try:
        await store.upsert_customer(
            _customer(gid=gid, city="Pune", updated_at="2026-08-11T12:00:00+00:00")
        )
        await store.upsert_customer(
            _customer(gid=gid, city="Mumbai", updated_at="2026-08-11T09:00:00+00:00")
        )
        async with pool.acquire() as conn:
            city = await conn.fetchval("SELECT city FROM customers WHERE gid = $1", gid)
        assert str(city) == "Pune"
    finally:
        await _cleanup_orders(pool, [], [gid])


@pytest.mark.skipif(not DSN, reason="TEST_DATABASE_URL not set")
async def test_upsert_order_mirror_pg_cancelled_at_round_trips(pool: LazyPool) -> None:
    # Order.cancelled_at is a raw ISO-8601 str from Shopify; the orders.cancelled_at column
    # is timestamptz, so asyncpg requires an actual datetime — this must not raise DataError.
    store = PostgresIngestStore(pool)
    gid = f"gid://shopify/Order/{uuid.uuid4()}"
    cancelled_at = "2026-07-28T00:00:00+00:00"
    try:
        await store.upsert_order_mirror(_order(gid=gid, customer=None, cancelled_at=cancelled_at))
        async with pool.acquire() as conn:
            row = await conn.fetchrow("SELECT cancelled_at FROM orders WHERE gid = $1", gid)
        assert row is not None
        assert row["cancelled_at"] == datetime.fromisoformat(cancelled_at)
    finally:
        await _cleanup_orders(pool, [gid])


@pytest.mark.skipif(not DSN, reason="TEST_DATABASE_URL not set")
async def test_get_mirrored_order_pg_returns_full_order_with_items_and_customer(
    pool: LazyPool,
) -> None:
    store = PostgresIngestStore(pool)
    gid = f"gid://shopify/Order/{uuid.uuid4()}"
    customer_gid = f"gid://shopify/Customer/{uuid.uuid4()}"
    try:
        await store.upsert_order_mirror(_order(gid=gid, customer=_customer(gid=customer_gid)))

        result = await store.get_mirrored_order(gid)

        assert result is not None
        assert result.gid == gid
        assert result.name == "tavas3733"
        assert len(result.line_items) == 1
        assert result.line_items[0].title == "Blue Kurti"
        assert result.customer is not None
        assert result.customer.first_name == "Suman"
    finally:
        await _cleanup_orders(pool, [gid], [customer_gid])


@pytest.mark.skipif(not DSN, reason="TEST_DATABASE_URL not set")
async def test_get_mirrored_order_pg_missing_gid_returns_none(pool: LazyPool) -> None:
    store = PostgresIngestStore(pool)
    result = await store.get_mirrored_order(f"gid://shopify/Order/{uuid.uuid4()}")
    assert result is None


@pytest.mark.skipif(not DSN, reason="TEST_DATABASE_URL not set")
async def test_get_mirrored_order_pg_no_customer_returns_none_customer(pool: LazyPool) -> None:
    store = PostgresIngestStore(pool)
    gid = f"gid://shopify/Order/{uuid.uuid4()}"
    try:
        await store.upsert_order_mirror(_order(gid=gid, customer=None))

        result = await store.get_mirrored_order(gid)

        assert result is not None
        assert result.customer is None
    finally:
        await _cleanup_orders(pool, [gid])


@pytest.mark.skipif(not DSN, reason="TEST_DATABASE_URL not set")
async def test_find_mirrored_order_by_name_pg_normalizes_bare_digits(pool: LazyPool) -> None:
    store = PostgresIngestStore(pool)
    gid = f"gid://shopify/Order/{uuid.uuid4()}"
    # A per-run unique order number keeps the bare-digit normalization exercised (search the bare
    # digits -> normalize_order_name prepends the "tavas" prefix -> match o.name) while guaranteeing
    # the lookup cannot collide with a stale "tavas3733" row left by an earlier run. 9 digits fit
    # the orders.order_number int4 column (see _order_number_from_name's digit-run cap).
    number = uuid.uuid4().int % 900_000_000 + 100_000_000
    try:
        await store.upsert_order_mirror(_order(gid=gid, name=f"tavas{number}", customer=None))

        result = await store.find_mirrored_order_by_name(str(number))

        assert result is not None
        assert result.gid == gid
    finally:
        await _cleanup_orders(pool, [gid])


@pytest.mark.skipif(not DSN, reason="TEST_DATABASE_URL not set")
async def test_find_mirrored_order_by_name_pg_miss_returns_none(pool: LazyPool) -> None:
    store = PostgresIngestStore(pool)
    # A per-run unique name this test never inserts -- robustly a miss even against leftover rows.
    result = await store.find_mirrored_order_by_name(f"tavasmiss{uuid.uuid4().hex}")
    assert result is None


@pytest.mark.skipif(not DSN, reason="TEST_DATABASE_URL not set")
async def test_find_mirrored_orders_by_phone_pg_matches_buyer_or_shipping_phone(
    pool: LazyPool,
) -> None:
    # Q16 (docs/FR/client-decisions-all.md, ANSWERED 2026-08-12): matches o.phone OR
    # o.shipping_phone (billing stays excluded), so both a buyer-phone order and a shipping-only
    # order surface, but a billing-only contact number does not.
    store = PostgresIngestStore(pool)
    # A per-run unique phone so the match set is exactly this test's three orders, never a stale
    # "+919876500000" row from an earlier run.
    phone = f"+91{uuid.uuid4().int % 10**10:010d}"
    gid_buyer = f"gid://shopify/Order/{uuid.uuid4()}"
    gid_ship = f"gid://shopify/Order/{uuid.uuid4()}"
    gid_bill = f"gid://shopify/Order/{uuid.uuid4()}"
    try:
        await store.upsert_order_mirror(
            _order(
                gid=gid_buyer, phone=phone, shipping_phone=None, billing_phone=None, customer=None
            )
        )
        await store.upsert_order_mirror(
            _order(
                gid=gid_ship, phone=None, shipping_phone=phone, billing_phone=None, customer=None
            )
        )
        await store.upsert_order_mirror(
            _order(
                gid=gid_bill, phone=None, shipping_phone=None, billing_phone=phone, customer=None
            )
        )

        results = await store.find_mirrored_orders_by_phone(phone)

        # buyer + shipping surface; billing-only order NOT returned
        assert {o.gid for o in results} == {gid_buyer, gid_ship}
    finally:
        await _cleanup_orders(pool, [gid_buyer, gid_ship, gid_bill])


@pytest.mark.skipif(not DSN, reason="TEST_DATABASE_URL not set")
async def test_find_mirrored_orders_by_phone_pg_no_match_returns_empty(pool: LazyPool) -> None:
    store = PostgresIngestStore(pool)
    # A per-run unique phone this test never inserts -- robustly empty even against leftover rows.
    results = await store.find_mirrored_orders_by_phone(f"+91{uuid.uuid4().int % 10**10:010d}")
    assert results == []


@pytest.mark.skipif(not DSN, reason="TEST_DATABASE_URL not set")
async def test_find_mirrored_orders_by_phone_pg_caps_at_ten_most_recent(pool: LazyPool) -> None:
    # A backfilled customer with >10 orders (the fast-path order_mappings table is empty for
    # backfilled history) must return only the 10 most-recently-updated, ordered DESC.
    store = PostgresIngestStore(pool)
    # A per-run unique phone so the 12 inserted orders are the ONLY matches -- otherwise stale rows
    # for a fixed phone would skew which ten (and in what order) come back.
    phone = f"+91{uuid.uuid4().int % 10**10:010d}"
    gids = [f"gid://shopify/Order/{uuid.uuid4()}" for _ in range(12)]
    try:
        for i, gid in enumerate(gids):
            await store.upsert_order_mirror(
                _order(
                    gid=gid,
                    phone=phone,
                    shipping_phone=None,
                    billing_phone=None,
                    customer=None,
                    updated_at=f"2026-08-{i + 1:02d}T00:00:00+00:00",
                )
            )

        results = await store.find_mirrored_orders_by_phone(phone)

        assert len(results) == 10
        returned = [o.updated_at for o in results]
        assert returned == sorted(returned, reverse=True)  # newest first
    finally:
        await _cleanup_orders(pool, gids)
