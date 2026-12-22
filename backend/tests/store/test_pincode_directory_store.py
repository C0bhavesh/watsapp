"""Pincode directory + alias store (memory). The Postgres twin lives in
test_pincode_directory_store_pg.py (gated on TEST_DATABASE_URL)."""

import pytest

from app.core.pincode_check import PincodeRow
from app.store.memory import InMemoryIngestStore


def _row(pincode: str = "395007", office: str = "Adajan", district: str = "Surat") -> PincodeRow:
    return PincodeRow(pincode, office, district, "GJ", "Gujarat")


async def test_replace_returns_count_and_fully_replaces() -> None:
    store = InMemoryIngestStore()
    assert await store.replace_pincode_directory([_row(), _row("395009", "Vesu")]) == 2
    assert await store.replace_pincode_directory([_row("110001", "CP", "Delhi")]) == 1
    assert await store.pincode_rows("395007") == []
    assert len(await store.pincode_rows("110001")) == 1


async def test_pincode_rows_filters_by_pincode_and_unknown_is_empty() -> None:
    store = InMemoryIngestStore()
    await store.replace_pincode_directory([_row(), _row(office="Pal"), _row("395009", "Vesu")])
    rows = await store.pincode_rows("395007")
    assert {r.office_name for r in rows} == {"Adajan", "Pal"}
    assert await store.pincode_rows("999999") == []


async def test_add_alias_is_idempotent() -> None:
    store = InMemoryIngestStore()
    await store.add_pincode_alias("pincode", "395007", "Sunrise")
    await store.add_pincode_alias("pincode", "395007", "Sunrise")
    aliases = await store.list_pincode_aliases()
    assert [(a.scope, a.key, a.accepted_name) for a in aliases] == [
        ("pincode", "395007", "Sunrise")
    ]


async def test_alias_names_cover_pincode_and_district_scope_only() -> None:
    store = InMemoryIngestStore()
    await store.add_pincode_alias("pincode", "395007", "Sunrise")
    await store.add_pincode_alias("district", "surat", "Suryapur")
    await store.add_pincode_alias("pincode", "395009", "Other")
    await store.add_pincode_alias("district", "navsari", "Elsewhere")
    names = await store.pincode_alias_names("395007", ["surat"])
    assert sorted(names) == ["Sunrise", "Suryapur"]


async def test_delete_alias_true_once_then_false() -> None:
    store = InMemoryIngestStore()
    await store.add_pincode_alias("pincode", "395007", "Sunrise")
    alias_id = (await store.list_pincode_aliases())[0].id
    assert await store.delete_pincode_alias(alias_id) is True
    assert await store.delete_pincode_alias(alias_id) is False
    assert await store.list_pincode_aliases() == []


async def test_list_aliases_newest_first_and_limited() -> None:
    store = InMemoryIngestStore()
    for name in ("A", "B", "C"):
        await store.add_pincode_alias("pincode", "395007", name)
    listed = await store.list_pincode_aliases(limit=2)
    assert [a.accepted_name for a in listed] == ["C", "B"]


async def test_directory_loaded_is_false_when_empty_and_true_after_a_load() -> None:
    store = InMemoryIngestStore()
    assert await store.pincode_directory_loaded() is False
    await store.replace_pincode_directory([_row()])
    assert await store.pincode_directory_loaded() is True
    await store.replace_pincode_directory([])
    assert await store.pincode_directory_loaded() is False


async def test_prefix_state_codes_collect_every_state_sharing_the_first_three_digits() -> None:
    store = InMemoryIngestStore()
    await store.replace_pincode_directory(
        [
            _row("395007"),
            _row("395009", "Vesu"),
            PincodeRow("395999", "Odd", "Elsewhere", "MH", "Maharashtra"),
            PincodeRow("396210", "Silvassa S.O", "Silvassa", "DN", "Dadra And Nagar Haveli"),
        ]
    )
    assert await store.pincode_prefix_state_codes("395") == frozenset({"GJ", "MH"})
    assert await store.pincode_prefix_state_codes("396") == frozenset({"DN"})
    assert await store.pincode_prefix_state_codes("600") == frozenset()


@pytest.mark.parametrize("prefix", ["", "39", "3950", "39a", "३९५", "39%", "3_5"])
async def test_prefix_state_codes_reject_anything_but_three_ascii_digits(prefix: str) -> None:
    store = InMemoryIngestStore()
    await store.replace_pincode_directory([_row("395007")])
    assert await store.pincode_prefix_state_codes(prefix) == frozenset()
