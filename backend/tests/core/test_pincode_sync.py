from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from app.admin.controls import AdminControls
from app.core import pincode_alerts
from app.core.address_gate import pincode_gate
from app.core.pincode_alerts import (
    address_failed_alert_text,
    alert_owner_text,
    pincode_alert_text,
)
from app.core.pincode_check import PincodeResult, PincodeRow, name_key
from app.core.pincode_sync import apply_pincode_tags, check_address, sync_pincode_state
from app.shopify.models import AuthorizedOrder, Money, Order, ShippingAddress
from app.store.base import MappingUpsert
from app.store.memory import InMemoryIngestStore

GID = "gid://shopify/Order/1"
NOW = datetime(2026, 12, 21, 10, 0, tzinfo=UTC)
SURAT = [
    PincodeRow("395007", "Adajan S.O", "Surat", "GJ", "Gujarat"),
    PincodeRow("395007", "Pal H.O", "Surat", "GJ", "Gujarat"),
]
ADDRESS = ShippingAddress(
    "Suman", "Shah", "12 Ring Road", None, "Surat", "Gujarat", "GJ", "395007", "IN", None
)


def _order(**kw: object) -> Order:
    base: dict[str, object] = dict(
        gid=GID,
        name="tavas6220",
        email=None,
        phone="+919999999999",
        shipping_phone=None,
        billing_phone=None,
        financial_status="PENDING",
        fulfillment_status="UNFULFILLED",
        cancelled_at=None,
        tags=(),
        payment_gateway_names=("Cash on Delivery (COD)",),
        total=Money("1099.00", "INR"),
        customer_locale=None,
        line_items=(),
        shipping_address=ADDRESS,
    )
    base.update(kw)
    return Order(**base)  # type: ignore[arg-type]


def _auth(**kw: object) -> AuthorizedOrder:
    return AuthorizedOrder(order=_order(**kw), verified_phone="+919999999999")


class FakeShopify:
    def __init__(self) -> None:
        self.added: list[list[str]] = []
        self.removed: list[list[str]] = []

    async def add_tags(self, auth: AuthorizedOrder, tags: Sequence[str]) -> None:
        self.added.append(list(tags))

    async def remove_tags(self, auth: AuthorizedOrder, tags: Sequence[str]) -> None:
        self.removed.append(list(tags))


async def _store() -> InMemoryIngestStore:
    store = InMemoryIngestStore()
    await store.replace_pincode_directory(SURAT)
    return store


def _addr(**kw: object) -> ShippingAddress:
    return replace(ADDRESS, **kw)  # type: ignore[arg-type]


# --- check_address ---


async def test_check_address_ok() -> None:
    assert (await check_address(await _store(), ADDRESS)).status == "ok"


async def test_check_address_malformed_zip_skips_the_store() -> None:
    store = await _store()
    calls: list[str] = []
    original = store.pincode_rows

    async def spy(pincode: str) -> list[PincodeRow]:
        calls.append(pincode)
        return await original(pincode)

    store.pincode_rows = spy  # type: ignore[method-assign]
    assert (await check_address(store, _addr(zip="12"))).status == "invalid"
    assert calls == []


async def test_check_address_uses_a_district_alias() -> None:
    store = await _store()
    await store.add_pincode_alias("district", name_key("Surat"), "Katargam")
    assert (await check_address(store, _addr(city="Katargam"))).status == "ok"
    assert (await check_address(store, _addr(city="Nowhere"))).status == "city_mismatch"


# --- apply_pincode_tags ---


def _result(status: str) -> PincodeResult:
    return PincodeResult(status, "Gujarat", "Surat")  # type: ignore[arg-type]


async def test_invalid_adds_invalid_tag() -> None:
    shop = FakeShopify()
    await apply_pincode_tags(shop, _auth(), _result("invalid"))
    assert shop.added == [["pincode-invalid"]]
    assert shop.removed == []


@pytest.mark.parametrize("status", ["state_mismatch", "city_mismatch"])
async def test_mismatch_adds_mismatch_tag(status: str) -> None:
    shop = FakeShopify()
    await apply_pincode_tags(shop, _auth(), _result(status))
    assert shop.added == [["pincode-mismatch"]]


async def test_ok_adds_nothing() -> None:
    shop = FakeShopify()
    await apply_pincode_tags(shop, _auth(), _result("ok"))
    assert shop.added == [] and shop.removed == []


async def test_ok_removes_a_stale_mismatch_tag_case_insensitively() -> None:
    shop = FakeShopify()
    await apply_pincode_tags(shop, _auth(tags=("Pincode-Mismatch",)), _result("ok"))
    assert shop.removed == [["Pincode-Mismatch"]]
    assert shop.added == []


async def test_only_the_stale_tag_is_removed_in_its_original_case() -> None:
    shop = FakeShopify()
    auth = _auth(tags=("PINCODE-INVALID", "pincode-mismatch"))
    await apply_pincode_tags(shop, auth, _result("state_mismatch"))
    assert shop.removed == [["PINCODE-INVALID"]]
    assert shop.added == []


async def test_state_mismatch_swaps_invalid_for_mismatch() -> None:
    shop = FakeShopify()
    await apply_pincode_tags(shop, _auth(tags=("pincode-invalid",)), _result("state_mismatch"))
    assert shop.added == [["pincode-mismatch"]]
    assert shop.removed == [["pincode-invalid"]]


async def test_already_correct_tag_is_not_re_added() -> None:
    shop = FakeShopify()
    await apply_pincode_tags(shop, _auth(tags=("PINCODE-INVALID",)), _result("invalid"))
    assert shop.added == [] and shop.removed == []


# --- sync_pincode_state ---


async def _seeded(order: Order) -> InMemoryIngestStore:
    store = await _store()
    store.mappings[order.gid] = MappingUpsert(
        order_gid=order.gid,
        order_name=order.name,
        order_number_int=1,
        phone_e164="+919999999999",
        customer_name=None,
        email=None,
        language="en",
        financial_status_at_create="PENDING",
        is_cod=True,
    )
    return store


async def test_sync_records_warn_due_for_cod_hard_flag() -> None:
    auth = _auth()
    store = await _seeded(auth.order)
    due = NOW + timedelta(hours=2)
    result = await sync_pincode_state(
        FakeShopify(), store, auth, _addr(zip="999999"), NOW, warn_due_at=due
    )
    assert result.status == "invalid"
    assert store._pincode[GID].status == "invalid"
    assert store._pincode[GID].warn_due_at == due


async def test_sync_prepaid_hard_flag_has_no_warning() -> None:
    auth = _auth(payment_gateway_names=("razorpay",))
    store = await _seeded(auth.order)
    await sync_pincode_state(
        FakeShopify(), store, auth, _addr(zip="999999"), NOW, warn_due_at=NOW + timedelta(hours=2)
    )
    assert store._pincode[GID].status == "invalid"
    assert store._pincode[GID].warn_due_at is None


async def test_sync_soft_flag_has_no_warning() -> None:
    auth = _auth()
    store = await _seeded(auth.order)
    recorded: list[tuple[object, ...]] = []
    original = store.record_pincode_check

    async def spy(*args: object) -> None:
        recorded.append(args)
        await original(*args)  # type: ignore[arg-type]

    store.record_pincode_check = spy  # type: ignore[method-assign]
    await sync_pincode_state(
        FakeShopify(), store, auth, _addr(city="Nowhere"), NOW, warn_due_at=NOW
    )
    assert recorded == [(GID, "city_mismatch", NOW, None)]


# --- pincode_gate ---


@pytest.mark.parametrize(
    ("address", "expected"),
    [
        (_addr(zip="999999"), ("pincode",)),
        (_addr(province="Maharashtra", province_code="MH"), ("pincode",)),
        (_addr(city="Nowhere"), ()),
        (ADDRESS, ()),
    ],
)
async def test_pincode_gate(address: ShippingAddress, expected: tuple[str, ...]) -> None:
    assert await pincode_gate(await _store(), address) == expected


# --- alerts ---


class _Container:
    pass


async def test_alert_suppressed_without_owner_number(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[str] = []

    async def fake(*a: object) -> bool:
        sent.append("x")
        return True

    monkeypatch.setattr(pincode_alerts, "send_owner_text", fake)
    controls = AdminControls(send_mode="live", owner_alert_number="")
    assert await alert_owner_text(_Container(), object(), controls, "t") == "suppressed"  # type: ignore[arg-type]
    assert sent == []


async def test_alert_suppressed_by_send_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[str] = []

    async def fake(*a: object) -> bool:
        sent.append("x")
        return True

    monkeypatch.setattr(pincode_alerts, "send_owner_text", fake)
    controls = AdminControls(send_mode="off", owner_alert_number="+919664290413")
    assert await alert_owner_text(_Container(), object(), controls, "t") == "suppressed"  # type: ignore[arg-type]
    assert sent == []


@pytest.mark.parametrize(("ok", "expected"), [(True, "sent"), (False, "failed")])
async def test_alert_sent_or_failed(
    monkeypatch: pytest.MonkeyPatch, ok: bool, expected: str
) -> None:
    async def fake(*a: object) -> bool:
        return ok

    monkeypatch.setattr(pincode_alerts, "send_owner_text", fake)
    controls = AdminControls(send_mode="live", owner_alert_number="+919664290413")
    assert await alert_owner_text(_Container(), object(), controls, "t") == expected  # type: ignore[arg-type]


@pytest.mark.parametrize("status", ["invalid", "state_mismatch", "city_mismatch"])
def test_pincode_alert_text_is_minimal(status: str) -> None:
    text = pincode_alert_text("tavas6220", _result(status), "395007")
    assert "tavas6220" in text and "395007" in text
    expected = {
        "invalid": "is not a valid or known pincode",
        "state_mismatch": "belongs to Gujarat, not the state on the order",
        "city_mismatch": "not among the places for pincode 395007 (Surat, Gujarat)",
    }[status]
    assert expected in text
    assert "\n" not in text
    assert "Ring Road" not in text and "Suman" not in text and "+91" not in text


def test_address_failed_alert_text_is_minimal() -> None:
    text = address_failed_alert_text("tavas6220")
    assert "tavas6220" in text and "\n" not in text


# --- empty / unloaded directory (no evidence: never flag) ---


@pytest.mark.parametrize("zip_code", ["395007", "999999", "12"])
async def test_check_address_on_an_empty_directory_is_unknown(zip_code: str) -> None:
    result = await check_address(InMemoryIngestStore(), _addr(zip=zip_code))
    assert result == PincodeResult("unknown", None, None)


async def test_unknown_leaves_existing_pincode_tags_alone() -> None:
    shop = FakeShopify()
    auth = _auth(tags=("pincode-invalid", "pincode-mismatch"))
    await apply_pincode_tags(shop, auth, PincodeResult("unknown", None, None))
    assert shop.added == [] and shop.removed == []


async def test_sync_on_an_empty_directory_neither_tags_nor_records() -> None:
    auth = _auth(tags=("pincode-invalid",))
    store = InMemoryIngestStore()
    shop = FakeShopify()
    result = await sync_pincode_state(shop, store, auth, _addr(zip="999999"), NOW, warn_due_at=NOW)
    assert result.status == "unknown"
    assert shop.added == [] and shop.removed == []
    assert GID not in store._pincode


async def test_pincode_gate_on_an_empty_directory_passes() -> None:
    assert await pincode_gate(InMemoryIngestStore(), _addr(zip="999999")) == ()


async def test_pincode_gate_fails_open_on_a_store_error(caplog: pytest.LogCaptureFixture) -> None:
    store = await _store()

    async def boom(pincode: str) -> list[PincodeRow]:
        raise RuntimeError("relation pincode_directory does not exist +919999999999")

    store.pincode_rows = boom  # type: ignore[method-assign]
    assert await pincode_gate(store, _addr(zip="999999")) == ()
    assert "RuntimeError" in caplog.text
    assert "+919999999999" not in caplog.text and "does not exist" not in caplog.text


def test_pincode_alert_text_sanitises_a_hostile_invalid_zip() -> None:
    raw = "http://evil.example/x\n+91 98765 43210"
    text = pincode_alert_text("tavas6220", PincodeResult("invalid", None, None), raw)
    assert "pincode httpevilex is not a valid or known pincode" in text
    assert "\n" not in text and "://" not in text and "98765" not in text and "+91" not in text


# --- unlisted: absent pincode whose 3-digit prefix is the customer's own state (#13) ---

UNLISTED_ADDRESS = _addr(zip="395099")  # absent, but 395xxx is a Gujarat prefix (SURAT rows)


async def test_check_address_absent_pincode_with_own_state_prefix_is_unlisted() -> None:
    result = await check_address(await _store(), UNLISTED_ADDRESS)
    assert result == PincodeResult("unlisted", None, None)


async def test_check_address_absent_pincode_with_other_state_prefix_is_invalid() -> None:
    other = _addr(zip="395099", province="Maharashtra", province_code="MH")
    assert (await check_address(await _store(), other)).status == "invalid"


async def test_check_address_found_pincode_never_runs_the_prefix_query() -> None:
    store = await _store()
    calls: list[str] = []

    async def spy(prefix: str) -> frozenset[str]:
        calls.append(prefix)
        return frozenset()

    store.pincode_prefix_state_codes = spy  # type: ignore[method-assign]
    assert (await check_address(store, ADDRESS)).status == "ok"
    assert (await check_address(store, _addr(zip="12"))).status == "invalid"
    assert calls == []
    assert (await check_address(store, UNLISTED_ADDRESS)).status == "invalid"
    assert calls == ["395"]


async def test_check_address_empty_directory_stays_unknown_without_a_prefix_query() -> None:
    store = InMemoryIngestStore()
    calls: list[str] = []

    async def spy(prefix: str) -> frozenset[str]:
        calls.append(prefix)
        return frozenset({"GJ"})

    store.pincode_prefix_state_codes = spy  # type: ignore[method-assign]
    assert (await check_address(store, UNLISTED_ADDRESS)).status == "unknown"
    assert calls == []


async def test_unlisted_adds_the_unlisted_tag() -> None:
    shop = FakeShopify()
    await apply_pincode_tags(shop, _auth(), PincodeResult("unlisted", None, None))
    assert shop.added == [["pincode-unlisted"]]
    assert shop.removed == []


async def test_unlisted_swaps_out_a_stale_invalid_tag() -> None:
    shop = FakeShopify()
    await apply_pincode_tags(
        shop, _auth(tags=("Pincode-Invalid",)), PincodeResult("unlisted", None, None)
    )
    assert shop.added == [["pincode-unlisted"]]
    assert shop.removed == [["Pincode-Invalid"]]


async def test_invalid_swaps_out_a_stale_unlisted_tag() -> None:
    shop = FakeShopify()
    await apply_pincode_tags(shop, _auth(tags=("pincode-unlisted",)), _result("invalid"))
    assert shop.added == [["pincode-invalid"]]
    assert shop.removed == [["pincode-unlisted"]]


async def test_ok_removes_a_stale_unlisted_tag() -> None:
    shop = FakeShopify()
    await apply_pincode_tags(shop, _auth(tags=("pincode-unlisted",)), _result("ok"))
    assert shop.added == []
    assert shop.removed == [["pincode-unlisted"]]


async def test_sync_unlisted_cod_order_gets_no_warning() -> None:
    auth = _auth()
    store = await _seeded(auth.order)
    shop = FakeShopify()
    result = await sync_pincode_state(
        shop, store, auth, UNLISTED_ADDRESS, NOW, warn_due_at=NOW + timedelta(hours=2)
    )
    assert result.status == "unlisted"
    assert shop.added == [["pincode-unlisted"]]
    assert store._pincode[GID].status == "unlisted"
    assert store._pincode[GID].warn_due_at is None


async def test_store_records_unlisted_without_a_warn_due_time() -> None:
    auth = _auth()
    store = await _seeded(auth.order)
    await store.record_pincode_check(GID, "invalid", NOW, NOW + timedelta(hours=2))
    await store.record_pincode_check(GID, "unlisted", NOW, NOW + timedelta(hours=2))
    assert store._pincode[GID].warn_due_at is None


async def test_pincode_gate_lets_an_unlisted_pincode_through() -> None:
    assert await pincode_gate(await _store(), UNLISTED_ADDRESS) == ()


def test_pincode_alert_text_for_unlisted() -> None:
    raw = "600079\n+91 98765"
    text = pincode_alert_text("tavas6220", PincodeResult("unlisted", None, None), raw)
    assert "order tavas6220 flagged, pincode 6000799198 is not in the postal directory" in text
    assert "check the address" in text
    assert "\n" not in text and "98765" not in text and "+91" not in text
