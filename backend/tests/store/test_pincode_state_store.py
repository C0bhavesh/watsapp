from datetime import UTC, datetime, timedelta

from app.store.base import MappingUpsert
from app.store.memory import InMemoryIngestStore

NOW = datetime(2026, 12, 21, 10, 0, tzinfo=UTC)
PHONE = "+919664290413"


def _mapping(gid: str, phone: str | None = PHONE) -> MappingUpsert:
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


async def _store(*gids: str, phone: str | None = PHONE) -> InMemoryIngestStore:
    store = InMemoryIngestStore()
    for i, gid in enumerate(gids):
        await store.ingest_order_created(f"w{i}", "orders/create", _mapping(gid, phone), None)
    return store


async def test_unchecked_newest_first_and_checked_excluded() -> None:
    store = await _store("g1", "g2", "g3")
    store._mapping_created_at["g1"] = NOW - timedelta(hours=3)
    store._mapping_created_at["g2"] = NOW - timedelta(hours=2)
    store._mapping_created_at["g3"] = NOW - timedelta(hours=1)
    found = await store.find_unchecked_pincode(None, None)
    assert [u.order_gid for u in found] == ["g3", "g2", "g1"]
    assert found[0].created_at == NOW - timedelta(hours=1)
    await store.record_pincode_check("g2", "ok", NOW, None)
    assert [u.order_gid for u in await store.find_unchecked_pincode(None, None)] == ["g3", "g1"]
    assert [u.order_gid for u in await store.find_unchecked_pincode(None, None, limit=1)] == ["g3"]


async def test_unchecked_window_is_inclusive_after_exclusive_before() -> None:
    store = await _store("g1", "g2", "g3")
    store._mapping_created_at["g1"] = NOW - timedelta(hours=3)
    store._mapping_created_at["g2"] = NOW - timedelta(hours=2)
    store._mapping_created_at["g3"] = NOW - timedelta(hours=1)
    found = await store.find_unchecked_pincode(NOW - timedelta(hours=2), NOW - timedelta(hours=1))
    assert [u.order_gid for u in found] == ["g2"]


async def test_record_check_stamps_status_and_never_touches_updated_at() -> None:
    store = await _store("g1")
    before = store._mapping_updated_at["g1"]
    await store.record_pincode_check("g1", "ok", NOW, None)
    assert store._mapping_updated_at["g1"] == before
    assert await store.find_unchecked_pincode(None, None) == []


async def test_hard_status_sets_due_and_recheck_keeps_the_existing_one() -> None:
    store = await _store("g1")
    due = NOW + timedelta(hours=2)
    await store.record_pincode_check("g1", "invalid", NOW, due)
    await store.record_pincode_check("g1", "state_mismatch", NOW, due + timedelta(hours=5))
    assert [d.due_at for d in await store.find_due_pincode_warnings(due)] == [due]
    assert await store.find_due_pincode_warnings(due - timedelta(seconds=1)) == []


async def test_non_hard_status_clears_the_due_time() -> None:
    for status in ("ok", "city_mismatch", "unlisted", "skipped", "gave_up"):
        store = await _store("g1")
        await store.record_pincode_check("g1", "invalid", NOW, NOW)
        await store.record_pincode_check("g1", status, NOW, NOW)
        assert await store.find_due_pincode_warnings(NOW + timedelta(days=1)) == []


async def test_alert_claim_is_first_wins_and_release_reopens() -> None:
    store = await _store("g1")
    assert await store.claim_pincode_alert("g1", NOW) is True
    assert await store.claim_pincode_alert("g1", NOW) is False
    await store.release_pincode_alert("g1")
    assert await store.claim_pincode_alert("g1", NOW) is True


async def test_address_failed_claim_is_first_wins_and_release_reopens() -> None:
    store = await _store("g1")
    assert await store.claim_address_failed_alert("g1", NOW) is True
    assert await store.claim_address_failed_alert("g1", NOW) is False
    await store.release_address_failed_alert("g1")
    assert await store.claim_address_failed_alert("g1", NOW) is True


async def test_claims_on_unknown_order_return_false() -> None:
    store = await _store()
    assert await store.claim_pincode_alert("nope", NOW) is False
    assert await store.claim_address_failed_alert("nope", NOW) is False


async def test_pincode_and_address_claims_are_independent() -> None:
    store = await _store("g1")
    assert await store.claim_pincode_alert("g1", NOW) is True
    assert await store.claim_address_failed_alert("g1", NOW) is True


async def test_due_warnings_oldest_first_with_phone_and_limit() -> None:
    store = await _store("g1", "g2")
    await store.record_pincode_check("g1", "invalid", NOW, NOW - timedelta(minutes=1))
    await store.record_pincode_check("g2", "invalid", NOW, NOW - timedelta(minutes=5))
    due = await store.find_due_pincode_warnings(NOW)
    assert [(d.order_gid, d.phone_e164) for d in due] == [("g2", PHONE), ("g1", PHONE)]
    assert [d.order_gid for d in await store.find_due_pincode_warnings(NOW, limit=1)] == ["g2"]


async def test_due_warning_requires_a_phone() -> None:
    store = await _store("g1", phone=None)
    await store.record_pincode_check("g1", "invalid", NOW, NOW)
    assert await store.find_due_pincode_warnings(NOW) == []


async def test_finish_warning_sent_is_terminal() -> None:
    store = await _store("g1")
    await store.record_pincode_check("g1", "invalid", NOW, NOW)
    await store.finish_pincode_warning("g1", None)
    assert await store.find_due_pincode_warnings(NOW) == []
    await store.record_pincode_check("g1", "invalid", NOW, NOW)
    assert await store.find_due_pincode_warnings(NOW) == []


async def test_finish_warning_skip_reason_is_terminal() -> None:
    store = await _store("g1")
    await store.record_pincode_check("g1", "invalid", NOW, NOW)
    await store.finish_pincode_warning("g1", "cancelled")
    assert await store.find_due_pincode_warnings(NOW) == []


async def test_review_removes_from_due_and_is_set_once() -> None:
    store = await _store("g1")
    await store.record_pincode_check("g1", "invalid", NOW, NOW)
    await store.mark_pincode_review("g1", NOW)
    assert await store.find_due_pincode_warnings(NOW) == []
    await store.mark_pincode_review("g1", NOW + timedelta(hours=1))
    assert store._pincode["g1"].review_at == NOW


async def test_unknown_order_calls_are_inert() -> None:
    store = await _store()
    await store.record_pincode_check("nope", "invalid", NOW, NOW)
    await store.finish_pincode_warning("nope", None)
    await store.mark_pincode_review("nope", NOW)
    await store.release_pincode_alert("nope")
    await store.release_address_failed_alert("nope")
    assert await store.find_due_pincode_warnings(NOW) == []
