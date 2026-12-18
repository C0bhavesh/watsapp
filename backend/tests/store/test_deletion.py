"""DPDP erasure/retention on the in-memory ingest store (delete_by_phone / purge_older_than).

Also exercises the Postgres SQL surface via a fake connection that records executed
statements — proving delete_by_phone / purge_older_than reach every phone-bearing table
(order_mappings, outbound_messages, conversations, messages, pending_actions, order_actions,
plus the age-only processed_messages purge) without needing a live database.
"""

from dataclasses import replace
from datetime import UTC, datetime

from app.shopify.models import Customer, LineItem, Order
from app.store.base import DeletionResult, MappingUpsert, OutboundDraft
from app.store.memory import (
    InMemoryCaseStore,
    InMemoryExchangeStore,
    InMemoryIngestStore,
    InMemoryIntakeStore,
    InMemoryMediaStore,
)
from app.store.postgres import (
    PostgresCaseStore,
    PostgresExchangeStore,
    PostgresIngestStore,
    PostgresIntakeStore,
    PostgresMediaStore,
)


def _mapping(gid: str, phone: str) -> MappingUpsert:
    return MappingUpsert(
        order_gid=gid,
        order_name="tavas1",
        order_number_int=1,
        phone_e164=phone,
        customer_name="A",
        email="a@b.c",
        language="en",
        financial_status_at_create="PENDING",
        is_cod=True,
    )


def _draft(gid: str, phone: str) -> OutboundDraft:
    return OutboundDraft(
        dedupe_key=f"order_created:{gid}",
        kind="order_confirmation",
        phone_e164=phone,
        payload_json="{}",
    )


async def _seed(store: InMemoryIngestStore, gid: str, phone: str) -> None:
    await store.ingest_order_created(
        f"wh-{gid}", "orders/create", _mapping(gid, phone), _draft(gid, phone)
    )


async def test_delete_by_phone_removes_only_that_number() -> None:
    store = InMemoryIngestStore()
    await _seed(store, "gid://shopify/Order/1", "+919111111111")
    await _seed(store, "gid://shopify/Order/2", "+919111111111")
    await _seed(store, "gid://shopify/Order/3", "+919222222222")

    result = await store.delete_by_phone("+919111111111")

    assert isinstance(result, DeletionResult)
    assert result.order_mappings == 2
    assert result.outbound_messages == 2
    # No conversation/action layer writes to the in-memory store yet.
    assert result.conversations == 0
    assert result.messages == 0
    assert result.pending_actions == 0
    assert result.order_actions == 0
    # The other number's rows survive.
    assert set(store.mappings) == {"gid://shopify/Order/3"}
    assert set(store.outbound) == {"order_created:gid://shopify/Order/3"}


async def test_delete_by_phone_erases_raw_keyed_order_actions() -> None:
    """order_actions.actor_wa_id is stored RAW (no leading +, from event.wa_id), while erasure
    binds the normalized +E.164. Match both forms or a customer's button-tap audit history
    (order gid, action, result, phone) survives a right-to-erasure request — error_learnings
    2026-12-18. The in-memory store also previously never deleted these rows at all and hardcoded
    the count to 0, a false completeness signal on a legal obligation.
    """
    store = InMemoryIngestStore()
    await store.record_order_action(
        "gid://shopify/Order/1", "confirm", "919111111111", "wamid.A", "ok", None
    )
    await store.record_order_action(
        "gid://shopify/Order/2", "cancel_requested", "919222222222", "wamid.B", "ok", None
    )

    result = await store.delete_by_phone("+919111111111")

    assert result.order_actions == 1
    # The erased customer's audit rows are gone; the other number's survive.
    assert [r["actor_wa_id"] for r in store.order_actions] == ["919222222222"]


async def test_delete_by_phone_erases_order_actions_stored_normalized() -> None:
    """The dual-form match must also cover a row whose actor_wa_id was stored WITH the leading +
    (the normalized E.164), so the fix is a superset and never regresses the already-matching form.
    Survivor rows prove the match is targeted: another customer's raw row AND a non-phone 'system'
    actor row must both outlive the erasure.
    """
    store = InMemoryIngestStore()
    await store.record_order_action(
        "gid://shopify/Order/1", "confirm", "+919111111111", "wamid.A", "ok", None
    )
    await store.record_order_action(
        "gid://shopify/Order/2", "confirm", "919222222222", "wamid.B", "ok", None
    )
    await store.record_order_action(
        "gid://shopify/Order/3", "cancel_requested", "system", "wamid.C", "ok", None
    )

    result = await store.delete_by_phone("+919111111111")

    assert result.order_actions == 1
    assert [r["actor_wa_id"] for r in store.order_actions] == ["919222222222", "system"]


async def test_delete_by_phone_erases_exchange_requests() -> None:
    """exchange_requests holds phone + order + requested size + return/replacement tracking URLs
    and has NO FK cascade off any phone-keyed parent, so erasure must delete it explicitly or the
    data survives a right-to-erasure request (security-review follow-up, 2026-12-18). The in-memory
    ingest store deletes it through its wired exchange-store reference."""
    exchanges = InMemoryExchangeStore()
    store = InMemoryIngestStore(exchanges=exchanges)
    await exchanges.create("gid://shopify/Order/1", "tavas1", "+919111111111", "M")
    await exchanges.create("gid://shopify/Order/2", "tavas2", "+919222222222", "L")

    result = await store.delete_by_phone("+919111111111")

    assert result.exchange_requests == 1
    assert [r.phone_e164 for r in exchanges._rows.values()] == ["+919222222222"]


async def test_delete_by_phone_dual_keys_exchange_requests() -> None:
    """exchange_requests.phone_e164 is normally the +E.164, but match the raw (no-+) form too so a
    row written under a non-canonical phone is still erased — same dual key as the audit tables."""
    exchanges = InMemoryExchangeStore()
    store = InMemoryIngestStore(exchanges=exchanges)
    await exchanges.create("gid://shopify/Order/1", "tavas1", "919111111111", "M")  # raw
    await exchanges.create("gid://shopify/Order/2", "tavas2", "+919111111111", "L")  # normalized

    result = await store.delete_by_phone("+919111111111")

    assert result.exchange_requests == 2
    assert exchanges._rows == {}


async def test_inmemory_case_store_delete_by_phone_dual_keys() -> None:
    """support_cases.phone_e164 can hold a raw wa_id (no +) as well as the normalized +E.164;
    in-memory erasure must match both forms (DPDP gap a, 2026-12-18), leaving others intact."""
    now = datetime.now(UTC)
    store = InMemoryCaseStore()
    await store.open_case(1, "919111111111", "damaged", "normal", now)  # raw
    await store.open_case(2, "+919111111111", "damaged", "normal", now)  # normalized
    await store.open_case(3, "+919222222222", "damaged", "normal", now)  # other customer

    assert await store.delete_by_phone("+919111111111") == 2
    assert [c.phone_e164 for c in store._cases.values()] == ["+919222222222"]


async def test_inmemory_intake_store_delete_by_phone_dual_keys() -> None:
    now = datetime.now(UTC)
    store = InMemoryIntakeStore()
    await store.start(1, "919111111111", "damaged", False, None, None, now)  # raw
    await store.start(2, "+919111111111", "damaged", False, None, None, now)  # normalized
    await store.start(3, "+919222222222", "damaged", False, None, None, now)  # other

    assert await store.delete_by_phone("+919111111111") == 2
    assert [i.phone_e164 for i in store._rows.values()] == ["+919222222222"]


async def test_inmemory_media_store_delete_by_phone_dual_keys() -> None:
    now = datetime.now(UTC)
    store = InMemoryMediaStore()
    await store.record(1, "919111111111", None, "video", "M-raw", "video/mp4", now)  # raw
    await store.record(2, "+919111111111", None, "video", "M-norm", "video/mp4", now)  # normalized
    await store.record(3, "+919222222222", None, "video", "M-other", "video/mp4", now)  # other

    assert await store.delete_by_phone("+919111111111") == 2
    assert [m.phone_e164 for m in store._rows.values()] == ["+919222222222"]


async def test_delete_by_phone_without_exchange_store_reports_zero_exchanges() -> None:
    """A bare InMemoryIngestStore (no wired exchange store, as in most unit tests) has no exchange
    rows to reach, so the count is 0 — it must not raise."""
    store = InMemoryIngestStore()

    result = await store.delete_by_phone("+919111111111")

    assert result.exchange_requests == 0


async def test_delete_by_phone_removes_inbound_images() -> None:
    store = InMemoryIngestStore()
    await store.save_inbound_image("+919111111111", "wamid.A", "image/jpeg", b"x")
    await store.save_inbound_image("+919111111111", "wamid.B", "image/jpeg", b"y")
    await store.save_inbound_image("+919222222222", "wamid.C", "image/jpeg", b"z")

    result = await store.delete_by_phone("+919111111111")

    assert result.inbound_images == 2
    assert await store.find_inbound_images_by_phone("+919111111111") == []
    assert await store.find_inbound_images_by_phone("+919222222222") != []


async def test_delete_by_phone_no_match_returns_zeros() -> None:
    store = InMemoryIngestStore()
    await _seed(store, "gid://shopify/Order/1", "+919111111111")

    result = await store.delete_by_phone("+910000000000")

    assert result == DeletionResult(
        order_mappings=0,
        outbound_messages=0,
        conversations=0,
        messages=0,
        pending_actions=0,
        order_actions=0,
    )
    assert set(store.mappings) == {"gid://shopify/Order/1"}


def _mirror_order(gid: str, phone: str) -> Order:
    return Order(
        gid=gid,
        name="tavas1",
        email="a@b.c",
        phone=None,
        shipping_phone=phone,
        billing_phone=None,
        financial_status="PENDING",
        fulfillment_status="UNFULFILLED",
        cancelled_at=None,
        tags=(),
        payment_gateway_names=(),
        total=None,
        customer_locale="en",
        line_items=(LineItem(title="Blue Kurti", quantity=1, variant_title=None, price=None),),
        customer=Customer(
            gid=f"{gid}/customer",
            first_name="A",
            last_name="B",
            email="a@b.c",
            phone=phone,
            address_line1="12 MG Road",
            address_line2=None,
            city="Pune",
            state=None,
            postal_code=None,
            country="India",
        ),
    )


async def test_delete_by_phone_removes_the_mirrored_order_customer_and_items() -> None:
    """The mirror tables hold name/email/phone/postal address — DPDP erasure must reach them."""
    store = InMemoryIngestStore()
    await store.upsert_order_mirror(_mirror_order("gid://shopify/Order/1", "+919111111111"))
    await store.upsert_order_mirror(_mirror_order("gid://shopify/Order/2", "+919222222222"))

    result = await store.delete_by_phone("+919111111111")

    assert result.orders == 1
    assert result.customers == 1
    assert set(store.orders) == {"gid://shopify/Order/2"}
    assert set(store.customers) == {"gid://shopify/Order/2/customer"}
    # order_items follow their order (FK ON DELETE CASCADE in Postgres).
    assert set(store.order_items) == {"gid://shopify/Order/2"}


async def test_delete_by_phone_removes_a_customer_linked_only_through_the_order() -> None:
    """The NORMAL COD shape: the customer resource carries no phone, the shipping address does.

    Matching customers on their own `phone` alone left name/email/full postal address behind
    while POST /admin/erasure still reported ok -- a false completeness signal on a legal
    obligation. The link is followed through the order's customer_gid instead.
    """
    store = InMemoryIngestStore()
    order = _mirror_order("gid://shopify/Order/1", "+919111111111")
    assert order.customer is not None
    await store.upsert_order_mirror(replace(order, customer=replace(order.customer, phone=None)))

    result = await store.delete_by_phone("+919111111111")

    assert result.orders == 1
    assert result.customers == 1
    assert store.orders == {}
    assert store.customers == {}


async def test_purge_older_than_inmemory_is_noop_without_timestamps() -> None:
    # In-memory rows carry no created_at, so age-based purge deletes nothing; the real
    # age filter is exercised against Postgres. It must still honour the Protocol cleanly.
    store = InMemoryIngestStore()
    await _seed(store, "gid://shopify/Order/1", "+919111111111")

    result = await store.purge_older_than(datetime.now(UTC))

    assert result == DeletionResult(
        order_mappings=0,
        outbound_messages=0,
        conversations=0,
        messages=0,
        pending_actions=0,
        order_actions=0,
    )
    assert set(store.mappings) == {"gid://shopify/Order/1"}


class _FakeTx:
    async def __aenter__(self) -> "_FakeTx":
        return self

    async def __aexit__(self, *_: object) -> bool:
        return False


class _FakeConn:
    """Records executed SQL (and its bound args) so we can assert what a purge touches."""

    def __init__(self) -> None:
        self.executed: list[str] = []
        self.calls: list[tuple[str, tuple[object, ...]]] = []

    def transaction(self) -> _FakeTx:
        return _FakeTx()

    async def execute(self, sql: str, *args: object) -> str:
        normalized = " ".join(sql.split())
        self.executed.append(normalized)
        self.calls.append((normalized, args))
        return "DELETE 0"

    async def fetch(self, sql: str, *args: object) -> list[dict[str, object]]:
        # The orders delete uses RETURNING customer_gid, so it goes through fetch, not execute.
        normalized = " ".join(sql.split())
        self.executed.append(normalized)
        self.calls.append((normalized, args))
        return []


class _FakeAcquire:
    def __init__(self, conn: _FakeConn) -> None:
        self._conn = conn

    async def __aenter__(self) -> _FakeConn:
        return self._conn

    async def __aexit__(self, *_: object) -> bool:
        return False


class _FakePool:
    def __init__(self, conn: _FakeConn) -> None:
        self._conn = conn

    def acquire(self) -> _FakeAcquire:
        return _FakeAcquire(self._conn)


def _targets(conn: _FakeConn) -> set[str]:
    return {sql.split("DELETE FROM ", 1)[1].split(" ", 1)[0] for sql in conn.executed}


async def test_pg_delete_by_phone_targets_every_phone_bearing_table() -> None:
    conn = _FakeConn()
    store = PostgresIngestStore(_FakePool(conn))  # type: ignore[arg-type]

    await store.delete_by_phone("+919111111111")

    tables = _targets(conn)
    assert "order_mappings" in tables
    assert "outbound_messages" in tables
    assert "conversations" in tables
    assert "messages" in tables
    assert "pending_actions" in tables
    assert "order_actions" in tables
    # pending_actions is phone-scoped on wa_id; order_actions on actor_wa_id. Both columns can
    # hold the RAW wa_id (no leading +, from event.wa_id) as well as the normalized +E.164, so
    # erasure must match BOTH forms or raw-keyed button-tap audit rows survive (DPDP gap).
    joined = " ".join(conn.executed)
    assert "DELETE FROM pending_actions WHERE wa_id = ANY(ARRAY[$1, ltrim($1, '+')])" in joined
    assert (
        "DELETE FROM order_actions WHERE actor_wa_id = ANY(ARRAY[$1, ltrim($1, '+')])" in joined
    )


async def test_pg_delete_by_phone_dual_keys_the_raw_and_normalized_wa_id() -> None:
    """order_actions.actor_wa_id / pending_actions.wa_id can hold the RAW wa_id or the +E.164;
    the single bound arg is the +E.164 and ltrim() derives the raw form in-SQL, so both match."""
    conn = _FakeConn()
    store = PostgresIngestStore(_FakePool(conn))  # type: ignore[arg-type]

    await store.delete_by_phone("+919111111111")

    bound = {sql: args for sql, args in conn.calls}
    assert bound[
        "DELETE FROM pending_actions WHERE wa_id = ANY(ARRAY[$1, ltrim($1, '+')])"
    ] == ("+919111111111",)
    assert bound[
        "DELETE FROM order_actions WHERE actor_wa_id = ANY(ARRAY[$1, ltrim($1, '+')])"
    ] == ("+919111111111",)


async def test_pg_delete_by_phone_erases_exchange_requests_dual_key() -> None:
    """exchange_requests has no FK cascade, so the erasure transaction must delete it directly;
    dual-keyed like the audit tables and bound to the +E.164."""
    conn = _FakeConn()
    store = PostgresIngestStore(_FakePool(conn))  # type: ignore[arg-type]

    await store.delete_by_phone("+919111111111")

    tables = _targets(conn)
    assert "exchange_requests" in tables
    bound = {sql: args for sql, args in conn.calls}
    assert bound[
        "DELETE FROM exchange_requests WHERE phone_e164 = ANY(ARRAY[$1, ltrim($1, '+')])"
    ] == ("+919111111111",)


async def test_pg_delete_by_phone_targets_inbound_images() -> None:
    conn = _FakeConn()
    store = PostgresIngestStore(_FakePool(conn))  # type: ignore[arg-type]

    await store.delete_by_phone("+919111111111")

    tables = _targets(conn)
    assert "inbound_images" in tables
    bound = {sql: args for sql, args in conn.calls}
    assert bound["DELETE FROM inbound_images WHERE phone_e164 = $1"] == ("+919111111111",)


async def test_pg_delete_by_phone_covers_the_order_mirror_tables() -> None:
    """The mirror's customers/orders rows hold personal data keyed to a phone number."""
    conn = _FakeConn()
    store = PostgresIngestStore(_FakePool(conn))  # type: ignore[arg-type]

    await store.delete_by_phone("+919111111111")

    tables = _targets(conn)
    assert "customers" in tables
    assert "orders" in tables
    joined = " ".join(conn.executed)
    # An order can carry the number in any of three columns; order_items cascade off orders.
    assert (
        "DELETE FROM orders WHERE phone = $1 OR shipping_phone = $1 OR billing_phone = $1 "
        "RETURNING customer_gid"
    ) in joined
    # ...and the customers it pointed at go too, even when the customer resource itself
    # carries no phone (the usual COD shape: the phone lives on the shipping address).
    assert "DELETE FROM customers WHERE phone = $1 OR gid = ANY($2::text[])" in joined


async def test_pg_delete_by_phone_binds_the_e164_phone_to_conversations_user_id() -> None:
    """The other half of the DPDP key match (see tests/admin/test_erasure.py).

    `core.conversation` stores a conversation under the customer's normalized E.164 phone; this
    pins the erasure delete to binding that exact same string to `conversations.user_id`. If
    either side drifts again, the delete silently matches zero rows and chat history survives an
    apparently-successful erasure.
    """
    conn = _FakeConn()
    store = PostgresIngestStore(_FakePool(conn))  # type: ignore[arg-type]

    await store.delete_by_phone("+919111111111")

    bound = {sql: args for sql, args in conn.calls}
    # conversations.user_id can hold the RAW wa_id (no +) when normalize_phone returned None at
    # write time, as well as the normalized +E.164; erasure must match BOTH forms (DPDP gap a,
    # 2026-12-18) or raw-keyed chat history survives an apparently-successful erasure.
    assert bound[
        "DELETE FROM conversations WHERE user_id = ANY(ARRAY[$1, ltrim($1, '+')])"
    ] == ("+919111111111",)
    assert bound[
        "DELETE FROM messages WHERE conversation_id IN "
        "(SELECT id FROM conversations WHERE user_id = ANY(ARRAY[$1, ltrim($1, '+')]))"
    ] == ("+919111111111",)


async def test_pg_delete_by_phone_erases_cases_by_phone_or_conversation_owner() -> None:
    """A case whose phone string differs from its conversation's user_id must not block the
    conversation delete (FK) and abort the whole erasure transaction. Both the phone and the
    conversation-owner key are dual-keyed (raw wa_id + normalized +E.164), DPDP gap a."""
    conn = _FakeConn()
    store = PostgresIngestStore(_FakePool(conn))  # type: ignore[arg-type]

    await store.delete_by_phone("+919111111111")

    bound = {sql: args for sql, args in conn.calls}
    assert bound[
        "DELETE FROM support_cases WHERE phone_e164 = ANY(ARRAY[$1, ltrim($1, '+')]) "
        "OR conversation_id IN "
        "(SELECT id FROM conversations WHERE user_id = ANY(ARRAY[$1, ltrim($1, '+')]))"
    ] == ("+919111111111",)
    cases_at = next(i for i, s in enumerate(conn.executed) if "FROM support_cases" in s)
    convs_at = conn.executed.index(
        "DELETE FROM conversations WHERE user_id = ANY(ARRAY[$1, ltrim($1, '+')])"
    )
    assert cases_at < convs_at


async def test_pg_case_store_delete_by_phone_also_matches_conversation_owner() -> None:
    conn = _FakeConn()
    store = PostgresCaseStore(_FakePool(conn))  # type: ignore[arg-type]

    await store.delete_by_phone("+919111111111")

    assert conn.calls == [
        (
            "DELETE FROM support_cases WHERE phone_e164 = ANY(ARRAY[$1, ltrim($1, '+')]) "
            "OR conversation_id IN "
            "(SELECT id FROM conversations WHERE user_id = ANY(ARRAY[$1, ltrim($1, '+')]))",
            ("+919111111111",),
        )
    ]


async def test_pg_intake_store_delete_by_phone_dual_keys_phone_and_owner() -> None:
    """complaint_intakes.phone_e164 (and the conversation owner key) can hold a raw wa_id when
    normalize_phone returned None at write time; erasure must match both forms (DPDP gap a)."""
    conn = _FakeConn()
    store = PostgresIntakeStore(_FakePool(conn))  # type: ignore[arg-type]

    await store.delete_by_phone("+919111111111")

    assert conn.calls == [
        (
            "DELETE FROM complaint_intakes WHERE phone_e164 = ANY(ARRAY[$1, ltrim($1, '+')]) "
            "OR conversation_id IN "
            "(SELECT id FROM conversations WHERE user_id = ANY(ARRAY[$1, ltrim($1, '+')]))",
            ("+919111111111",),
        )
    ]


async def test_pg_media_store_delete_by_phone_dual_keys_phone_and_owner() -> None:
    """complaint_media.phone_e164 (and the conversation owner key) dual-keyed, DPDP gap a."""
    conn = _FakeConn()
    store = PostgresMediaStore(_FakePool(conn))  # type: ignore[arg-type]

    await store.delete_by_phone("+919111111111")

    assert conn.calls == [
        (
            "DELETE FROM complaint_media WHERE phone_e164 = ANY(ARRAY[$1, ltrim($1, '+')]) "
            "OR conversation_id IN "
            "(SELECT id FROM conversations WHERE user_id = ANY(ARRAY[$1, ltrim($1, '+')]))",
            ("+919111111111",),
        )
    ]


async def test_pg_delete_by_phone_rejects_non_e164_input() -> None:
    """Defence in depth (DPDP gap c): delete_by_phone validates its own argument and raises on a
    non-E.164 string BEFORE touching the connection, so a future caller that bypasses the router's
    ErasureRequest regex cannot run a wildcard/empty erasure."""
    import pytest

    conn = _FakeConn()
    store = PostgresIngestStore(_FakePool(conn))  # type: ignore[arg-type]

    # The trailing-newline case ("+919111111111\n") is the regression a `$`/`.match` guard would
    # let through (`$` matches before a final \n) -- validate_e164 must use fullmatch and reject it.
    bad_values = (
        "",
        "919111111111",
        "+91",
        "+9191111111111111",
        "'; DROP",
        "+91abc1111111",
        "+919111111111\n",
    )
    for bad in bad_values:
        with pytest.raises(ValueError):
            await store.delete_by_phone(bad)
    # Nothing ran against the DB for any rejected value.
    assert conn.calls == []


async def test_inmemory_delete_by_phone_rejects_non_e164_input() -> None:
    import pytest

    store = InMemoryIngestStore()
    for bad in ("", "919111111111", "+91", "not-a-phone", "+919111111111\n"):
        with pytest.raises(ValueError):
            await store.delete_by_phone(bad)


async def test_pg_substores_delete_by_phone_reject_non_e164_input() -> None:
    """Defence in depth (security-review follow-up): the sub-stores' delete_by_phone validate too,
    so a bypassing caller can never pass "" (which would match empty-phone rows) or a
    trailing-newline string. Each must raise BEFORE touching the connection."""
    import pytest

    for cls in (PostgresExchangeStore, PostgresCaseStore, PostgresIntakeStore, PostgresMediaStore):
        conn = _FakeConn()
        store = cls(_FakePool(conn))  # type: ignore[arg-type]
        for bad in ("", "not-a-phone", "+919111111111\n"):
            with pytest.raises(ValueError):
                await store.delete_by_phone(bad)
        assert conn.calls == []


async def test_inmemory_substores_delete_by_phone_reject_non_e164_input() -> None:
    import pytest

    for store in (
        InMemoryExchangeStore(),
        InMemoryCaseStore(),
        InMemoryIntakeStore(),
        InMemoryMediaStore(),
    ):
        for bad in ("", "not-a-phone", "+919111111111\n"):
            with pytest.raises(ValueError):
                await store.delete_by_phone(bad)


async def test_pg_delete_by_phone_returns_new_counts() -> None:
    conn = _FakeConn()
    store = PostgresIngestStore(_FakePool(conn))  # type: ignore[arg-type]

    result = await store.delete_by_phone("+919111111111")

    assert result.pending_actions == 0
    assert result.order_actions == 0


async def test_pg_purge_older_than_ages_actions_and_dedupe_tables() -> None:
    conn = _FakeConn()
    store = PostgresIngestStore(_FakePool(conn))  # type: ignore[arg-type]

    await store.purge_older_than(datetime.now(UTC))

    joined = " ".join(conn.executed)
    assert "DELETE FROM pending_actions WHERE created_at < $1" in joined
    assert "DELETE FROM order_actions WHERE created_at < $1" in joined
    # processed_messages is a dedupe table: not phone-scoped, aged on its own received_at.
    assert "DELETE FROM processed_messages WHERE received_at < $1" in joined


async def test_pg_purge_older_than_ages_inbound_images() -> None:
    conn = _FakeConn()
    store = PostgresIngestStore(_FakePool(conn))  # type: ignore[arg-type]

    await store.purge_older_than(datetime.now(UTC))

    joined = " ".join(conn.executed)
    assert "DELETE FROM inbound_images WHERE created_at < $1" in joined


class _PurgeOneConn(_FakeConn):
    """Every DELETE removes one row, so a table only shows a non-zero count if it was queried."""

    async def execute(self, sql: str, *_: object) -> str:
        self.executed.append(" ".join(sql.split()))
        return "DELETE 1"


async def test_pg_purge_older_than_never_deletes_order_or_outbound() -> None:
    """Client decision (round 3, 2026-08-06): order/customer data is kept INDEFINITELY.

    Seed conceptually collides an old conversation/message row and an old order row under one
    cutoff; the age-based purge must age out the conversation/operational tables while the
    order (order_mappings) and its outbound_messages survive untouched — those may only ever be
    removed by delete_by_phone (erasure-on-request), never by this automatic job.
    """
    conn = _PurgeOneConn()
    store = PostgresIngestStore(_FakePool(conn))  # type: ignore[arg-type]

    result = await store.purge_older_than(datetime.now(UTC))

    tables = _targets(conn)
    # Order/customer data survives the age-based job entirely — never even queried.
    assert "order_mappings" not in tables
    assert "outbound_messages" not in tables
    assert result.order_mappings == 0
    assert result.outbound_messages == 0
    # Conversation/operational rows still age out (purged, count reflects the deletion).
    assert "conversations" in tables
    assert "messages" in tables
    assert result.conversations == 1
    assert result.messages == 1
    joined = " ".join(conn.executed)
    assert "DELETE FROM conversations WHERE last_active_at < $1" in joined


async def test_delete_by_phone_removes_the_customer_language_row() -> None:
    """The stored Hindi/English preference is keyed to the phone: erasure must reach it."""
    store = InMemoryIngestStore()
    await store.set_customer_language("+919111111111", "hi")
    await store.set_customer_language("+919222222222", "hi")

    result = await store.delete_by_phone("+919111111111")

    assert result.customer_language == 1
    assert await store.get_customer_language("+919111111111") is None
    assert await store.get_customer_language("+919222222222") == "hi"


async def test_purge_older_than_ages_out_old_customer_language_rows() -> None:
    store = InMemoryIngestStore()
    await store.set_customer_language("+919111111111", "hi")
    await store.set_customer_language("+919222222222", "hi")
    store._customer_language_updated_at["+919111111111"] = datetime(2020, 1, 1, tzinfo=UTC)

    result = await store.purge_older_than(datetime(2025, 1, 1, tzinfo=UTC))

    assert result.customer_language == 1
    assert await store.get_customer_language("+919111111111") is None
    assert await store.get_customer_language("+919222222222") == "hi"


async def test_pg_delete_by_phone_targets_customer_language() -> None:
    conn = _FakeConn()
    store = PostgresIngestStore(_FakePool(conn))  # type: ignore[arg-type]

    await store.delete_by_phone("+919111111111")

    bound = {sql: args for sql, args in conn.calls}
    assert bound["DELETE FROM customer_language WHERE phone_e164 = $1"] == ("+919111111111",)


async def test_pg_purge_older_than_ages_customer_language_on_updated_at() -> None:
    conn = _FakeConn()
    store = PostgresIngestStore(_FakePool(conn))  # type: ignore[arg-type]
    cutoff = datetime.now(UTC)

    await store.purge_older_than(cutoff)

    bound = {sql: args for sql, args in conn.calls}
    assert bound["DELETE FROM customer_language WHERE updated_at < $1"] == (cutoff,)
