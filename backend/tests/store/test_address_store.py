from datetime import UTC, datetime, timedelta

from app.store.base import MappingUpsert
from app.store.memory import InMemoryIngestStore

NOW = datetime(2026, 12, 20, 10, 0, tzinfo=UTC)
GID = "gid://shopify/Order/1"
PHONE = "+919664290413"


def _mapping(gid: str = GID, phone: str | None = PHONE) -> MappingUpsert:
    return MappingUpsert(
        order_gid=gid,
        order_name="tavas1",
        order_number_int=1,
        phone_e164=phone,
        customer_name="Suman",
        email=None,
        language="en",
        financial_status_at_create=None,
        is_cod=False,
    )


async def _store(gid: str = GID) -> InMemoryIngestStore:
    store = InMemoryIngestStore()
    await store.ingest_order_created("w1", "orders/create", _mapping(gid), None)
    return store


async def test_due_prompt_is_found_only_after_its_time() -> None:
    store = await _store()
    await store.set_address_due(GID, NOW + timedelta(minutes=10))
    assert await store.find_due_address_prompts(NOW) == []
    due = await store.find_due_address_prompts(NOW + timedelta(minutes=10))
    assert [(d.order_gid, d.phone_e164) for d in due] == [(GID, PHONE)]


async def test_earlier_due_time_wins_and_later_is_ignored() -> None:
    store = await _store()
    await store.set_address_due(GID, NOW + timedelta(minutes=10))
    await store.set_address_due(GID, NOW)  # the COD tap pulls it forward
    await store.set_address_due(GID, NOW + timedelta(minutes=30))  # never pushed back
    assert len(await store.find_due_address_prompts(NOW)) == 1


async def test_finished_prompt_is_never_due_again_and_cannot_be_rescheduled() -> None:
    store = await _store()
    await store.set_address_due(GID, NOW)
    await store.finish_address_prompt(GID, None)
    assert await store.find_due_address_prompts(NOW) == []
    await store.set_address_due(GID, NOW)
    assert await store.find_due_address_prompts(NOW) == []


async def test_skipped_prompt_is_terminal() -> None:
    store = await _store()
    await store.set_address_due(GID, NOW)
    await store.finish_address_prompt(GID, "cancelled")
    assert await store.find_due_address_prompts(NOW) == []


async def test_set_due_on_unknown_order_is_a_no_op() -> None:
    store = InMemoryIngestStore()
    await store.set_address_due("gid://shopify/Order/404", NOW)
    assert await store.find_due_address_prompts(NOW) == []


async def test_pending_address_is_consumed_exactly_once() -> None:
    store = await _store()
    pid = await store.create_pending_address(
        GID, PHONE, '{"a": 1}', NOW, NOW + timedelta(minutes=30)
    )
    first = await store.consume_pending_address(pid, GID, PHONE, NOW + timedelta(minutes=1))
    assert first is not None and first.address_json == '{"a": 1}' and first.phone_e164 == PHONE
    assert await store.consume_pending_address(pid, GID, PHONE, NOW + timedelta(minutes=2)) is None


async def test_expired_pending_address_is_refused() -> None:
    store = await _store()
    pid = await store.create_pending_address(GID, PHONE, "{}", NOW, NOW + timedelta(minutes=30))
    assert await store.consume_pending_address(pid, GID, PHONE, NOW + timedelta(minutes=31)) is None


async def test_pending_address_for_another_order_is_refused() -> None:
    store = await _store()
    pid = await store.create_pending_address(GID, PHONE, "{}", NOW, NOW + timedelta(minutes=30))
    assert await store.consume_pending_address(pid, "gid://shopify/Order/2", PHONE, NOW) is None


async def test_newer_pending_address_supersedes_the_older_one() -> None:
    store = await _store()
    old = await store.create_pending_address(
        GID, PHONE, '{"v": 1}', NOW, NOW + timedelta(minutes=30)
    )
    new = await store.create_pending_address(
        GID, PHONE, '{"v": 2}', NOW, NOW + timedelta(minutes=30)
    )
    assert await store.consume_pending_address(old, GID, PHONE, NOW) is None
    consumed = await store.consume_pending_address(new, GID, PHONE, NOW)
    assert consumed is not None and consumed.address_json == '{"v": 2}'


async def test_a_tap_from_another_phone_consumes_nothing() -> None:
    store = await _store()
    pid = await store.create_pending_address(GID, PHONE, "{}", NOW, NOW + timedelta(minutes=30))
    assert await store.consume_pending_address(pid, GID, "+919000000001", NOW) is None
    # Not burnt by the foreign tap: the owner can still claim it.
    assert await store.consume_pending_address(pid, GID, PHONE, NOW) is not None


async def test_purge_older_than_drops_pending_rows_expired_before_the_cutoff() -> None:
    store = await _store()
    old = await store.create_pending_address(GID, PHONE, "{}", NOW, NOW + timedelta(minutes=30))
    live = await store.create_pending_address(
        GID, PHONE, "{}", NOW + timedelta(days=400), NOW + timedelta(days=400, minutes=30)
    )
    await store.purge_older_than(NOW + timedelta(days=365))
    assert old not in store._pending_addresses
    assert live in store._pending_addresses


async def test_erasure_removes_pending_addresses() -> None:
    store = await _store()
    pid = await store.create_pending_address(GID, PHONE, "{}", NOW, NOW + timedelta(minutes=30))
    await store.delete_by_phone(PHONE)
    assert await store.consume_pending_address(pid, GID, PHONE, NOW) is None


# --- additions beyond the brief: pin rules the brief's tests leave unproven ---


async def test_oldest_due_prompt_is_returned_first_and_limit_applies() -> None:
    store = InMemoryIngestStore()
    for n, minutes in ((1, 5), (2, 1), (3, 3)):
        gid = f"gid://shopify/Order/{n}"
        await store.ingest_order_created(f"w{n}", "orders/create", _mapping(gid), None)
        await store.set_address_due(gid, NOW - timedelta(minutes=minutes))
    due = await store.find_due_address_prompts(NOW)
    assert [d.order_gid for d in due] == [
        "gid://shopify/Order/1",
        "gid://shopify/Order/3",
        "gid://shopify/Order/2",
    ]
    limited = await store.find_due_address_prompts(NOW, limit=2)
    assert [d.order_gid for d in limited] == ["gid://shopify/Order/1", "gid://shopify/Order/3"]


async def test_expired_rows_of_the_same_phone_are_deleted_on_create() -> None:
    store = await _store()
    stale = await store.create_pending_address(GID, PHONE, "{}", NOW, NOW + timedelta(minutes=30))
    later = NOW + timedelta(hours=2)
    await store.create_pending_address(GID, PHONE, "{}", later, later + timedelta(minutes=30))
    assert stale not in store._pending_addresses


async def test_expired_rows_of_another_phone_are_also_deleted_on_create() -> None:
    store = await _store()
    other = await store.create_pending_address(
        GID, "+919000000001", "{}", NOW, NOW + timedelta(minutes=30)
    )
    later = NOW + timedelta(hours=2)
    await store.create_pending_address(GID, PHONE, "{}", later, later + timedelta(minutes=30))
    assert other not in store._pending_addresses


async def test_erasure_leaves_another_phones_pending_address() -> None:
    store = await _store()
    keep = await store.create_pending_address(
        GID, "+919000000001", "{}", NOW, NOW + timedelta(minutes=30)
    )
    await store.delete_by_phone(PHONE)
    assert await store.consume_pending_address(keep, GID, "+919000000001", NOW) is not None


async def test_erasure_drops_due_and_finished_state_of_the_removed_mapping() -> None:
    store = await _store()
    await store.set_address_due(GID, NOW)
    await store.finish_address_prompt(GID, None)
    await store.delete_by_phone(PHONE)
    assert GID not in store._address_due
    assert GID not in store._address_finished


async def test_set_due_does_not_touch_updated_at() -> None:
    store = await _store()
    stamp = store._mapping_updated_at[GID]
    await store.set_address_due(GID, NOW)
    assert store._mapping_updated_at[GID] == stamp


async def test_pending_address_expires_exactly_at_its_expiry_instant() -> None:
    store = await _store()
    expires = NOW + timedelta(minutes=30)
    pid = await store.create_pending_address(GID, PHONE, "{}", NOW, expires)
    assert await store.consume_pending_address(pid, GID, PHONE, expires) is None


async def test_finished_prompt_records_no_new_due_time() -> None:
    store = await _store()
    await store.finish_address_prompt(GID, "cancelled")
    await store.set_address_due(GID, NOW)
    assert GID not in store._address_due
