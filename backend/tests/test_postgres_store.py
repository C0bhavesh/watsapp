import os
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import pytest

from app.store.base import MappingUpsert, OutboundDraft
from app.store.pg_factory import LazyPool
from app.store.postgres import (
    PostgresCaseStore,
    PostgresConfigRepo,
    PostgresConversationStore,
    PostgresIngestStore,
)
from tests.pg_cleanup import cleanup_pg

DSN = os.environ.get("TEST_DATABASE_URL", "")
pytestmark = pytest.mark.skipif(not DSN, reason="TEST_DATABASE_URL not set")


@pytest.fixture
async def pool() -> AsyncIterator[LazyPool]:
    p = LazyPool(DSN)
    yield p
    await p.close()


@dataclass
class _Keys:
    """Per-run keys a test created, deleted (scoped to exactly these) when the fixture tears down.

    ``order_gids`` covers order_mappings / orders (+ cascaded fulfillments /
    pending_delivery_confirmations) and the derived ``order_created:<gid>`` outbound rows;
    ``user_ids`` covers conversations (+ cascaded support_cases) and their messages."""

    order_gids: list[str] = field(default_factory=list)
    webhook_ids: list[str] = field(default_factory=list)
    user_ids: list[str] = field(default_factory=list)
    config_keys: list[str] = field(default_factory=list)


@pytest.fixture
async def keys(pool: LazyPool) -> AsyncIterator[_Keys]:
    k = _Keys()
    try:
        yield k
    finally:
        await cleanup_pg(
            pool,
            order_gids=k.order_gids,
            webhook_ids=k.webhook_ids,
            user_ids=k.user_ids,
            config_keys=k.config_keys,
        )


def mapping(gid: str) -> MappingUpsert:
    return MappingUpsert(
        order_gid=gid,
        order_name="tavas1",
        order_number_int=1,
        phone_e164="+911111111111",
        customer_name="A",
        email="a@b.c",
        language="en",
        financial_status_at_create="PENDING",
        is_cod=True,
    )


async def test_config_repo_roundtrip_upsert(pool: LazyPool, keys: _Keys) -> None:
    repo = PostgresConfigRepo(pool)
    key = f"test:{uuid.uuid4()}"
    keys.config_keys.append(key)
    assert await repo.get(key) is None
    await repo.set(key, "v1")
    await repo.set(key, "v2")
    assert await repo.get(key) == "v2"


async def test_ingest_atomic_and_idempotent(pool: LazyPool, keys: _Keys) -> None:
    store = PostgresIngestStore(pool)
    gid = f"gid://shopify/Order/{uuid.uuid4()}"
    wh = f"wh-{uuid.uuid4()}"
    other_wh = f"wh-{uuid.uuid4()}"
    keys.order_gids.append(gid)
    keys.webhook_ids.extend([wh, other_wh])
    draft = OutboundDraft(
        dedupe_key=f"order_created:{gid}",
        kind="order_confirmation",
        phone_e164="+911111111111",
        payload_json="{}",
    )
    first = await store.ingest_order_created(wh, "orders/create", mapping(gid), draft)
    assert (first.duplicate, first.queued) == (False, True)
    again = await store.ingest_order_created(wh, "orders/create", mapping(gid), draft)
    assert (again.duplicate, again.queued) == (True, False)
    other = await store.ingest_order_created(other_wh, "orders/create", mapping(gid), draft)
    assert (other.duplicate, other.queued) == (False, False)  # dedupe_key already used


async def test_delete_by_phone_purges_that_number(pool: LazyPool, keys: _Keys) -> None:
    store = PostgresIngestStore(pool)
    phone = f"+91{uuid.uuid4().int % 10**10:010d}"
    keep_phone = f"+91{uuid.uuid4().int % 10**10:010d}"
    gid = f"gid://shopify/Order/{uuid.uuid4()}"
    keep_gid = f"gid://shopify/Order/{uuid.uuid4()}"
    # delete_by_phone removes the erased number's rows, but the kept order's mapping and BOTH
    # processed_webhooks rows (an age-only dedupe table erasure never touches) survive.
    keys.order_gids.extend([gid, keep_gid])
    m = MappingUpsert(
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
    keep = MappingUpsert(
        order_gid=keep_gid,
        order_name="tavas2",
        order_number_int=2,
        phone_e164=keep_phone,
        customer_name="B",
        email="b@b.c",
        language="en",
        financial_status_at_create="PENDING",
        is_cod=True,
    )
    draft = OutboundDraft(
        dedupe_key=f"order_created:{gid}",
        kind="order_confirmation",
        phone_e164=phone,
        payload_json="{}",
    )
    wh = f"wh-{uuid.uuid4()}"
    keep_wh = f"wh-{uuid.uuid4()}"
    keys.webhook_ids.extend([wh, keep_wh])
    await store.ingest_order_created(wh, "orders/create", m, draft)
    await store.ingest_order_created(keep_wh, "orders/create", keep, None)
    # Seed the two additional phone-bearing tables for this number.
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO pending_actions (wa_id, order_gid, action, expires_at) "
            "VALUES ($1, $2, 'cancel', now() + interval '1 hour')",
            phone,
            gid,
        )
        await conn.execute(
            "INSERT INTO order_actions (order_gid, action, actor_wa_id, result) "
            "VALUES ($1, 'cancel', $2, 'ok')",
            gid,
            phone,
        )

    result = await store.delete_by_phone(phone)

    assert result.order_mappings == 1
    assert result.outbound_messages == 1
    assert result.pending_actions == 1
    assert result.order_actions == 1
    async with pool.acquire() as conn:
        gone = await conn.fetchval("SELECT 1 FROM order_mappings WHERE order_gid = $1", gid)
        kept = await conn.fetchval("SELECT 1 FROM order_mappings WHERE order_gid = $1", keep_gid)
        pa = await conn.fetchval("SELECT 1 FROM pending_actions WHERE wa_id = $1", phone)
        oa = await conn.fetchval("SELECT 1 FROM order_actions WHERE actor_wa_id = $1", phone)
    assert gone is None and kept == 1
    assert pa is None and oa is None


async def test_delete_by_phone_erases_support_cases_before_conversations(
    pool: LazyPool,
) -> None:
    phone = f"+91{uuid.uuid4().int % 10**10:010d}"
    conv_id = await PostgresConversationStore(pool).get_or_create(phone)
    cases = PostgresCaseStore(pool)
    await cases.open_case(conv_id, phone, "courier", "normal", datetime.now(UTC))

    await PostgresIngestStore(pool).delete_by_phone(phone)  # FK: cases must go first

    assert await cases.get_open(conv_id) is None
    async with pool.acquire() as conn:
        left = await conn.fetchval("SELECT 1 FROM support_cases WHERE phone_e164 = $1", phone)
    assert left is None


async def test_delete_by_phone_erases_a_case_whose_phone_differs_from_the_conversation(
    pool: LazyPool,
) -> None:
    phone = f"+91{uuid.uuid4().int % 10**10:010d}"
    other = f"+91{uuid.uuid4().int % 10**10:010d}"
    conv_id = await PostgresConversationStore(pool).get_or_create(phone)
    cases = PostgresCaseStore(pool)
    await cases.open_case(conv_id, other, "courier", "normal", datetime.now(UTC))

    await PostgresIngestStore(pool).delete_by_phone(phone)  # must not FK-abort

    async with pool.acquire() as conn:
        left = await conn.fetchval(
            "SELECT 1 FROM support_cases WHERE conversation_id = $1", conv_id
        )
        convs = await conn.fetchval("SELECT 1 FROM conversations WHERE id = $1", conv_id)
    assert left is None and convs is None


async def test_purge_older_than_deletes_an_aged_conversation_with_its_case(
    pool: LazyPool,
) -> None:
    phone = f"+91{uuid.uuid4().int % 10**10:010d}"
    conv_id = await PostgresConversationStore(pool).get_or_create(phone)
    await PostgresCaseStore(pool).open_case(conv_id, phone, "courier", "normal", datetime.now(UTC))
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE conversations SET last_active_at = $1 WHERE id = $2",
            datetime.now(UTC) - timedelta(days=400),
            conv_id,
        )

    await PostgresIngestStore(pool).purge_older_than(datetime.now(UTC) - timedelta(days=365))

    async with pool.acquire() as conn:
        case_left = await conn.fetchval(
            "SELECT 1 FROM support_cases WHERE conversation_id = $1", conv_id
        )
        conv_left = await conn.fetchval("SELECT 1 FROM conversations WHERE id = $1", conv_id)
    assert case_left is None and conv_left is None


async def test_purge_older_than_keeps_orders_and_ages_out_conversations(
    pool: LazyPool,
    keys: _Keys,
) -> None:
    # Client Q15 (2026-08-06): order_mappings / outbound_messages are kept indefinitely.
    store = PostgresIngestStore(pool)
    old_gid = f"gid://shopify/Order/{uuid.uuid4()}"
    new_gid = f"gid://shopify/Order/{uuid.uuid4()}"
    keys.order_gids.extend([old_gid, new_gid])
    for gid in (old_gid, new_gid):
        webhook_id = f"wh-{uuid.uuid4()}"
        keys.webhook_ids.append(webhook_id)
        m = MappingUpsert(
            order_gid=gid,
            order_name="tavas1",
            order_number_int=1,
            phone_e164=f"+91{uuid.uuid4().int % 10**10:010d}",
            customer_name="A",
            email="a@b.c",
            language="en",
            financial_status_at_create="PENDING",
            is_cod=True,
        )
        await store.ingest_order_created(webhook_id, "orders/create", m, None)

    convs = PostgresConversationStore(pool)
    cases = PostgresCaseStore(pool)
    old_phone = f"+91{uuid.uuid4().int % 10**10:010d}"
    new_phone = f"+91{uuid.uuid4().int % 10**10:010d}"
    keys.user_ids.extend([old_phone, new_phone])
    old_conv = await convs.get_or_create(old_phone)
    new_conv = await convs.get_or_create(new_phone)
    await cases.open_case(old_conv, old_phone, "courier", "normal", datetime.now(UTC))
    await cases.open_case(new_conv, new_phone, "courier", "normal", datetime.now(UTC))
    async with pool.acquire() as conn:
        for cid in (old_conv, new_conv):
            await conn.execute(
                "INSERT INTO messages (conversation_id, role, content, answered) "
                "VALUES ($1, 'user', 'hi', true)",
                cid,
            )
        await conn.execute(
            "UPDATE order_mappings SET created_at = $1 WHERE order_gid = $2",
            datetime.now(UTC) - timedelta(days=400),
            old_gid,
        )
        await conn.execute(
            "UPDATE conversations SET last_active_at = $1 WHERE id = $2",
            datetime.now(UTC) - timedelta(days=400),
            old_conv,
        )

    result = await store.purge_older_than(datetime.now(UTC) - timedelta(days=365))

    assert result.order_mappings == 0
    assert result.outbound_messages == 0
    assert result.conversations >= 1
    assert result.messages >= 1
    async with pool.acquire() as conn:
        old_map = await conn.fetchval("SELECT 1 FROM order_mappings WHERE order_gid = $1", old_gid)
        new_map = await conn.fetchval("SELECT 1 FROM order_mappings WHERE order_gid = $1", new_gid)
        old_c = await conn.fetchval("SELECT 1 FROM conversations WHERE id = $1", old_conv)
        old_m = await conn.fetchval("SELECT 1 FROM messages WHERE conversation_id = $1", old_conv)
        old_case = await conn.fetchval(
            "SELECT 1 FROM support_cases WHERE conversation_id = $1", old_conv
        )
        new_c = await conn.fetchval("SELECT 1 FROM conversations WHERE id = $1", new_conv)
        new_case = await conn.fetchval(
            "SELECT 1 FROM support_cases WHERE conversation_id = $1", new_conv
        )
    assert old_map == 1 and new_map == 1
    assert old_c is None and old_m is None and old_case is None
    assert new_c == 1 and new_case == 1


# --- pending_delivery_confirmations + fulfillment shipment_status (RTO-aware delivery) ---

from app.shopify.models import Fulfillment, Order  # noqa: E402


def _pg_order(gid: str) -> Order:
    return Order(
        gid=gid,
        name=f"tavas{uuid.uuid4().int % 9000 + 1000}",
        email=None,
        phone="+911111111111",
        shipping_phone=None,
        billing_phone=None,
        financial_status="PENDING",
        fulfillment_status="FULFILLED",
        cancelled_at=None,
        tags=(),
        payment_gateway_names=(),
        total=None,
        customer_locale="en",
    )


async def test_pending_confirmation_idempotent_pg(pool: LazyPool, keys: _Keys) -> None:
    store = PostgresIngestStore(pool)
    gid = f"gid://shopify/Order/{uuid.uuid4()}"
    keys.order_gids.append(gid)
    fgid = f"gid://shopify/Fulfillment/{uuid.uuid4()}"
    await store.upsert_order_mirror(_pg_order(gid))
    now = datetime.now(UTC)
    await store.record_pending_delivery_confirmation(
        fulfillment_gid=fgid,
        order_gid=gid,
        phone_e164="+911111111111",
        due_at=now + timedelta(hours=1),
    )
    # Second record for the same fulfillment_gid must NOT reset due_at / phone.
    await store.record_pending_delivery_confirmation(
        fulfillment_gid=fgid,
        order_gid=gid,
        phone_e164="+912222222222",
        due_at=now + timedelta(hours=2),
    )
    due = await store.due_delivery_confirmations(now + timedelta(hours=3))
    mine = [r for r in due if r.fulfillment_gid == fgid]
    assert len(mine) == 1
    assert mine[0].phone_e164 == "+911111111111"
    assert mine[0].order_gid == gid


async def test_pending_confirmation_due_threshold_and_state_pg(pool: LazyPool, keys: _Keys) -> None:
    store = PostgresIngestStore(pool)
    gid = f"gid://shopify/Order/{uuid.uuid4()}"
    keys.order_gids.append(gid)
    fgid = f"gid://shopify/Fulfillment/{uuid.uuid4()}"
    await store.upsert_order_mirror(_pg_order(gid))
    now = datetime.now(UTC)
    await store.record_pending_delivery_confirmation(
        fulfillment_gid=fgid,
        order_gid=gid,
        phone_e164="+911111111111",
        due_at=now + timedelta(hours=2),
    )
    # Not yet due.
    early = await store.due_delivery_confirmations(now)
    assert fgid not in [r.fulfillment_gid for r in early]
    # Due at threshold.
    ready = await store.due_delivery_confirmations(now + timedelta(hours=2))
    assert fgid in [r.fulfillment_gid for r in ready]
    # After a state change it no longer appears.
    await store.set_delivery_confirmation_state(fgid, "sent")
    gone = await store.due_delivery_confirmations(now + timedelta(hours=5))
    assert fgid not in [r.fulfillment_gid for r in gone]


async def test_set_fulfillment_shipment_status_monotonic_pg(pool: LazyPool, keys: _Keys) -> None:
    store = PostgresIngestStore(pool)
    gid = f"gid://shopify/Order/{uuid.uuid4()}"
    keys.order_gids.append(gid)
    fgid = f"gid://shopify/Fulfillment/{uuid.uuid4()}"
    await store.upsert_order_mirror(_pg_order(gid))
    await store.upsert_fulfillment(
        gid,
        Fulfillment(
            gid=fgid,
            status="success",
            tracking_company="Delhivery",
            tracking_number="AWB",
            tracking_url="https://t/AWB",
        ),
    )
    await store.set_fulfillment_shipment_status(fgid, "rto")
    # A later non-terminal call must NOT regress shipment_status, but tracking_city still updates.
    await store.set_fulfillment_shipment_status(fgid, "in_transit", tracking_city="Pune")
    order = await store.get_mirrored_order(gid)
    assert order is not None
    match = next(f for f in order.fulfillments if f.gid == fgid)
    assert match.shipment_status == "rto"
    assert match.tracking_city == "Pune"


async def test_customer_language_roundtrip_and_last_v2_outbound_pg(pool: LazyPool) -> None:
    store = PostgresIngestStore(pool)
    phone = f"+9199{uuid.uuid4().int % 10**8:08d}"
    keys = [f"order_created:{uuid.uuid4()}", f"fulfillment_delivered:{uuid.uuid4()}"]
    try:
        assert await store.get_customer_language(phone) is None
        await store.set_customer_language(phone, "hi")
        await store.set_customer_language(phone, "en")
        assert await store.get_customer_language(phone) == "en"
        with pytest.raises(ValueError):
            await store.set_customer_language(phone, "gu")
        for key, template in zip(keys, ("v2_cod", "order_delivered"), strict=True):
            row_id = await store.enqueue_outbound(
                OutboundDraft(
                    dedupe_key=key,
                    kind=key.split(":", 1)[0],
                    phone_e164=phone,
                    payload_json=f'{{"template": "{template}"}}',
                )
            )
            assert row_id is not None
            await store.mark_outbound_sent(row_id, f"wamid.{row_id}")
        last = await store.find_last_v2_outbound(phone)
        assert last is not None and last.dedupe_key == keys[0]
    finally:
        await cleanup_pg(pool, dedupe_keys=keys)
        async with pool.acquire() as conn:
            await conn.execute("DELETE FROM customer_language WHERE phone_e164 = $1", phone)
