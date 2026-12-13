from datetime import UTC, datetime, timedelta

from app.store.base import MappingUpsert, OutboundClaim, OutboundDraft
from app.store.memory import InMemoryIngestStore


def _mapping(gid: str, phone: str = "+911111111111") -> MappingUpsert:
    return MappingUpsert(
        order_gid=gid,
        order_name="tavas1",
        order_number_int=1,
        phone_e164=phone,
        customer_name="A B",
        email="a@b.c",
        language="en",
        financial_status_at_create="PENDING",
        is_cod=True,
    )


def _draft(gid: str, phone: str = "+911111111111") -> OutboundDraft:
    return OutboundDraft(
        dedupe_key=f"order_created:{gid}",
        kind="order_confirmation",
        phone_e164=phone,
        payload_json="{}",
    )


async def _seed(store: InMemoryIngestStore, n: int) -> None:
    for i in range(1, n + 1):
        gid = f"gid://shopify/Order/{i}"
        await store.ingest_order_created(f"wh{i}", "orders/create", _mapping(gid), _draft(gid))


async def test_claim_returns_only_queued_oldest_first() -> None:
    store = InMemoryIngestStore()
    await _seed(store, 3)
    claims = await store.claim_queued_outbound(limit=10)
    assert all(isinstance(c, OutboundClaim) for c in claims)
    assert [c.dedupe_key for c in claims] == [
        "order_created:gid://shopify/Order/1",
        "order_created:gid://shopify/Order/2",
        "order_created:gid://shopify/Order/3",
    ]
    assert all(c.attempts == 0 for c in claims)
    assert all(c.phone_e164 == "+911111111111" for c in claims)


async def test_claim_respects_limit() -> None:
    store = InMemoryIngestStore()
    await _seed(store, 3)
    claims = await store.claim_queued_outbound(limit=2)
    assert len(claims) == 2


async def test_claim_fails_stale_processing_row_not_reclaim() -> None:
    # Owner decision (2026-12-11): a row stranded in 'processing' by an invocation killed mid-send
    # has an UNKNOWN outcome (Meta may already have accepted it), so once it is older than the
    # staleness threshold a claim run marks it TERMINAL 'failed'/'stale_processing' -- it is NEVER
    # re-queued and never resent (the previous reclaim-to-queued could duplicate an accepted send).
    store = InMemoryIngestStore()
    await _seed(store, 1)
    key = "order_created:gid://shopify/Order/1"
    claim = (await store.claim_queued_outbound())[0]
    assert claim.dedupe_key == key
    meta = store._outbound_meta[key]
    assert meta.state == "processing"
    # Backdate its updated_at well past the staleness threshold (simulating a dead invocation).
    meta.updated_at = datetime.now(UTC) - timedelta(minutes=15)

    reclaimed = await store.claim_queued_outbound()

    assert reclaimed == []  # NOT reclaimed
    assert meta.state == "failed"
    assert meta.last_error_code == "stale_processing"


async def test_claim_does_not_touch_recent_processing_row() -> None:
    # A genuinely-in-flight row (just claimed moments ago, recent updated_at) must NOT be claimed
    # (that would double-send) and must NOT be failed either (it may still complete) -- it stays
    # 'processing' until it either finishes or crosses the staleness threshold.
    store = InMemoryIngestStore()
    await _seed(store, 1)
    claim = (await store.claim_queued_outbound())[0]
    meta = store._outbound_meta[claim.dedupe_key]
    assert meta.state == "processing"

    assert await store.claim_queued_outbound() == []
    assert meta.state == "processing"  # untouched, not failed
    assert meta.last_error_code is None


async def test_ingest_returns_the_new_outbound_row_id() -> None:
    # The inline send path needs the freshly-queued row's id to claim exactly it.
    store = InMemoryIngestStore()
    gid = "gid://shopify/Order/1"
    result = await store.ingest_order_created("wh1", "orders/create", _mapping(gid), _draft(gid))
    assert result.queued is True
    assert result.outbound_id is not None
    claim = await store.claim_outbound_by_id(result.outbound_id)
    assert claim is not None
    assert claim.dedupe_key == f"order_created:{gid}"


async def test_ingest_outbound_id_none_when_nothing_queued() -> None:
    store = InMemoryIngestStore()
    gid = "gid://shopify/Order/1"
    # No draft -> nothing queued.
    r1 = await store.ingest_order_created("wh1", "orders/create", _mapping(gid), None)
    assert r1.queued is False
    assert r1.outbound_id is None
    # Duplicate dedupe_key -> ON CONFLICT DO NOTHING -> no fresh row (fresh webhook_id so it is
    # not a webhook-level duplicate; the outbox row already exists from a prior order).
    await store.ingest_order_created("wh2", "orders/create", _mapping(gid), _draft(gid))
    r3 = await store.ingest_order_created("wh3", "orders/create", _mapping(gid), _draft(gid))
    assert r3.outbound_id is None  # dedupe_key collided -> nothing re-queued


async def test_claim_outbound_by_id_claims_only_that_row() -> None:
    # The inline path must touch ONLY the row it created, never other queued rows (which the
    # backstop drain owns) — proving no shared-claim interaction.
    store = InMemoryIngestStore()
    await _seed(store, 2)
    one = "order_created:gid://shopify/Order/1"
    two = "order_created:gid://shopify/Order/2"
    target_id = store._outbound_meta[one].id

    claim = await store.claim_outbound_by_id(target_id)

    assert claim is not None
    assert claim.dedupe_key == one
    assert store._outbound_meta[one].state == "processing"
    assert store._outbound_meta[two].state == "queued"  # untouched


async def test_claim_outbound_by_id_returns_none_when_already_claimed() -> None:
    # A second claim of the same row (e.g. a racing backstop drain) must get None -> no double-send.
    store = InMemoryIngestStore()
    await _seed(store, 1)
    key = "order_created:gid://shopify/Order/1"
    target_id = store._outbound_meta[key].id
    assert await store.claim_outbound_by_id(target_id) is not None
    assert await store.claim_outbound_by_id(target_id) is None


async def test_claim_outbound_by_id_unknown_id_returns_none() -> None:
    store = InMemoryIngestStore()
    assert await store.claim_outbound_by_id(999) is None


async def test_mark_sent_transitions_and_leaves_queue() -> None:
    store = InMemoryIngestStore()
    await _seed(store, 2)
    first = (await store.claim_queued_outbound())[0]
    await store.mark_outbound_sent(first.id, "wamid.123")
    remaining = await store.claim_queued_outbound()
    assert first.dedupe_key not in {c.dedupe_key for c in remaining}
    views = {v.dedupe_key: v for v in await store.recent_outbound(10)}
    assert views[first.dedupe_key].state == "sent"


async def test_mark_suppressed_transitions_state() -> None:
    store = InMemoryIngestStore()
    await _seed(store, 1)
    claim = (await store.claim_queued_outbound())[0]
    await store.mark_outbound_suppressed(claim.id)
    assert not await store.claim_queued_outbound()
    views = {v.dedupe_key: v for v in await store.recent_outbound(10)}
    assert views[claim.dedupe_key].state == "suppressed"


async def test_mark_undeliverable_records_code() -> None:
    store = InMemoryIngestStore()
    await _seed(store, 1)
    claim = (await store.claim_queued_outbound())[0]
    await store.mark_outbound_undeliverable(claim.id, "131026")
    views = {v.dedupe_key: v for v in await store.recent_outbound(10)}
    view = views[claim.dedupe_key]
    assert view.state == "undeliverable"
    assert view.last_error_code == "131026"


async def test_bump_stays_queued_until_cap_then_fails() -> None:
    store = InMemoryIngestStore()
    await _seed(store, 1)
    claim = (await store.claim_queued_outbound())[0]
    for _ in range(4):
        assert await store.bump_outbound_attempt(claim.id, "500", max_attempts=5) == "queued"
    assert await store.bump_outbound_attempt(claim.id, "500", max_attempts=5) == "failed"
    assert not await store.claim_queued_outbound()
    views = {v.dedupe_key: v for v in await store.recent_outbound(10)}
    view = views[claim.dedupe_key]
    assert view.state == "failed"
    assert view.attempts == 5
    assert view.last_error_code == "500"


async def test_reconcile_claim_flips_status_and_is_not_double_claimed() -> None:
    store = InMemoryIngestStore()
    await _seed(store, 2)
    gid1 = "gid://shopify/Order/1"
    await store.set_mapping_status(gid1, "cancel_requested")
    # The claim returns the row AND flips it out of 'cancel_requested' so a second overlapping
    # reconcile run can never re-claim (and thus re-send cod_cancel for) the same order.
    assert await store.orders_awaiting_cancel_reconcile() == [gid1]
    assert store._mapping_status[gid1] == "cancel_reconciling"
    assert await store.orders_awaiting_cancel_reconcile() == []
    # A different status is never surfaced by the reconcile claim.
    await store.set_mapping_status("gid://shopify/Order/2", "confirmed")
    assert await store.orders_awaiting_cancel_reconcile() == []


async def test_reconcile_claim_reclaims_stale_reconciling_row() -> None:
    # A row a killed reconcile invocation flipped to 'cancel_reconciling' but never finalized or
    # reverted would otherwise be stranded forever (nothing else re-queues it). Once older than the
    # staleness threshold it MUST be reclaimed -- mirroring claim_queued_outbound's stale-processing
    # reclaim -- while a freshly-claimed row is NOT (that would double-send).
    store = InMemoryIngestStore()
    await _seed(store, 1)
    gid = "gid://shopify/Order/1"
    await store.set_mapping_status(gid, "cancel_requested")
    assert await store.orders_awaiting_cancel_reconcile() == [gid]
    assert await store.orders_awaiting_cancel_reconcile() == []  # fresh -> not reclaimed
    store._mapping_updated_at[gid] = datetime.now(UTC) - timedelta(minutes=15)
    assert await store.orders_awaiting_cancel_reconcile() == [gid]  # stale -> reclaimed


def test_never_sent_max_age_constant_is_60_minutes() -> None:
    from app.store.base import NEVER_SENT_MAX_AGE_MINUTES

    assert NEVER_SENT_MAX_AGE_MINUTES == 60


async def test_claim_expires_ancient_queued_row_without_sending() -> None:
    # Age ceiling backstop: a 'queued' row older than the never-sent ceiling (by created_at) must
    # NEVER be claimed/sent — a drain run expires it to 'failed'/'never_sent_expired' so an ancient
    # message can never be resurfaced and delivered stale.
    from app.store.base import NEVER_SENT_MAX_AGE_MINUTES

    store = InMemoryIngestStore()
    await _seed(store, 1)
    key = "order_created:gid://shopify/Order/1"
    meta = store._outbound_meta[key]
    meta.created_at = datetime.now(UTC) - timedelta(minutes=NEVER_SENT_MAX_AGE_MINUTES + 1)

    claims = await store.claim_queued_outbound()

    assert claims == []
    assert meta.state == "failed"
    assert meta.last_error_code == "never_sent_expired"


async def test_claim_expires_ancient_processing_row_not_reclaim() -> None:
    # An abandoned 'processing' row older than the ceiling is likewise expired, NOT reclaimed —
    # stale-processing reclaim (10-minute threshold) must not resurrect an hour-old send.
    from app.store.base import NEVER_SENT_MAX_AGE_MINUTES

    store = InMemoryIngestStore()
    await _seed(store, 1)
    key = "order_created:gid://shopify/Order/1"
    claim = (await store.claim_queued_outbound())[0]
    assert claim.dedupe_key == key
    meta = store._outbound_meta[key]
    meta.created_at = datetime.now(UTC) - timedelta(minutes=NEVER_SENT_MAX_AGE_MINUTES + 1)
    meta.updated_at = datetime.now(UTC) - timedelta(minutes=15)

    claims = await store.claim_queued_outbound()

    assert claims == []
    assert meta.state == "failed"
    assert meta.last_error_code == "never_sent_expired"


async def test_fail_outbound_if_processing_only_acts_on_processing() -> None:
    # The inline terminal-failure write: it flips a 'processing' row to 'failed' with the given
    # code, but is a strict no-op on any other state — so a Meta-accepted send already marked 'sent'
    # can never be clobbered to 'failed', and a 'queued' row is never terminally killed.
    store = InMemoryIngestStore()
    await _seed(store, 2)
    k1 = "order_created:gid://shopify/Order/1"
    k2 = "order_created:gid://shopify/Order/2"
    id1 = store._outbound_meta[k1].id
    id2 = store._outbound_meta[k2].id

    await store.claim_outbound_by_id(id1)  # k1 -> processing
    await store.fail_outbound_if_processing(id1, "inline_timeout")
    assert store._outbound_meta[k1].state == "failed"
    assert store._outbound_meta[k1].last_error_code == "inline_timeout"

    # k2 is still 'queued' -> no-op.
    await store.fail_outbound_if_processing(id2, "inline_timeout")
    assert store._outbound_meta[k2].state == "queued"

    # An already-'sent' row is never clobbered.
    await store.mark_outbound_sent(id2, "w")
    await store.fail_outbound_if_processing(id2, "inline_error")
    assert store._outbound_meta[k2].state == "sent"


async def test_record_order_action_persists() -> None:
    store = InMemoryIngestStore()
    await store.record_order_action(
        "gid://shopify/Order/1", "confirm", "+919999999999", "wamid.1", "ok", None
    )
    assert len(store.order_actions) == 1
    row = store.order_actions[0]
    assert row["order_gid"] == "gid://shopify/Order/1"
    assert row["action"] == "confirm"
    assert row["actor_wa_id"] == "+919999999999"
    assert row["result"] == "ok"
