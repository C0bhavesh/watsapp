"""The pincode flag sweep: tags, owner alert and the recorded check for unchecked orders."""

from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from app.admin.controls import AdminControls, save_controls
from app.core.pincode_check import PincodeRow
from app.deps import Container, get_container, reset_container
from app.jobs.pincode_check import PINCODE_WARNING_DELAY, check_order, run_pincode_sweep
from app.shopify.errors import ShopifyUnavailable
from app.shopify.models import AuthorizedOrder, Order, ShippingAddress
from app.store.base import MappingUpsert

NOW = datetime.now(UTC)
GID = "gid://shopify/Order/1"
GID2 = "gid://shopify/Order/2"
PHONE = "+919664290413"
OWNER = "+919999900000"
SURAT = [
    PincodeRow("395007", "Adajan S.O", "Surat", "GJ", "Gujarat"),
    PincodeRow("395007", "Pal H.O", "Surat", "GJ", "Gujarat"),
]


def _address(**overrides: object) -> ShippingAddress:
    base = ShippingAddress(
        "Suman", "Shah", "12 Ring Road", None, "Surat", "Gujarat", "GJ", "395007", "IN", PHONE
    )
    return replace(base, **overrides)  # type: ignore[arg-type]


def _order(gid: str = GID, **overrides: object) -> Order:
    base = Order(
        gid=gid,
        name="tavas1",
        email=None,
        phone=PHONE,
        shipping_phone=PHONE,
        billing_phone=None,
        financial_status=None,
        fulfillment_status=None,
        cancelled_at=None,
        tags=(),
        payment_gateway_names=("Cash on Delivery (COD)",),
        total=None,
        customer_locale=None,
        shipping_address=_address(),
    )
    return replace(base, **overrides)  # type: ignore[arg-type]


class FakeShopify:
    def __init__(
        self, orders: dict[str, Order | Exception] | None = None, *, all_raise: bool = False
    ) -> None:
        self.orders = orders or {}
        self.all_raise = all_raise
        self.added: list[tuple[str, list[str]]] = []
        self.removed: list[tuple[str, list[str]]] = []

    async def get_order(self, gid: str) -> Order | None:
        if self.all_raise:
            raise ShopifyUnavailable("down")
        found = self.orders.get(gid)
        if isinstance(found, Exception):
            raise found
        return found

    async def add_tags(self, auth: AuthorizedOrder, tags: Sequence[str]) -> None:
        self.added.append((auth.order.gid, list(tags)))

    async def remove_tags(self, auth: AuthorizedOrder, tags: Sequence[str]) -> None:
        self.removed.append((auth.order.gid, list(tags)))


@pytest.fixture(autouse=True)
async def _fresh(master_key: str, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("APP_MASTER_KEY", master_key)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    reset_container()
    yield
    reset_container()


class Alerts:
    def __init__(self, outcomes: list[str] | None = None) -> None:
        self.texts: list[str] = []
        self.outcomes = outcomes or []

    async def __call__(self, c: object, cfg: object, controls: object, text: str) -> str:
        self.texts.append(text)
        return self.outcomes.pop(0) if self.outcomes else "sent"


@pytest.fixture
def alerts(monkeypatch: pytest.MonkeyPatch) -> Alerts:
    fake = Alerts()
    monkeypatch.setattr("app.jobs.pincode_check.alert_owner_text", fake)
    return fake


async def _seed(*gids: str, shopify: FakeShopify | None = None) -> Container:
    c = get_container()
    await c.ingest.replace_pincode_directory(SURAT)
    await c.config.set_secret("whatsapp:access_token", "tok")
    await c.config.set_secret("whatsapp:app_secret", "sec")
    await c.config.set_secret("whatsapp:verify_token", "ver")
    await c.config.set_plain("whatsapp:phone_number_id", "1298805403309058")
    await c.config.set_plain("whatsapp:waba_id", "2454816495000045")
    await c.config.set_plain("whatsapp:api_version", "v23.0")
    await save_controls(c.config, AdminControls(send_mode="live", owner_alert_number=OWNER))
    for gid in gids or (GID,):
        await c.ingest.ingest_order_created(
            "w" + gid,
            "orders/create",
            MappingUpsert(gid, "tavas1", 1, PHONE, "Suman", None, "en", None, False),
            None,
        )
    if shopify is not None:
        c.shopify = shopify  # type: ignore[assignment]
    return c


def _state(c: Container, gid: str = GID):  # type: ignore[no-untyped-def]
    return c.ingest._pincode[gid]  # type: ignore[attr-defined]


async def test_good_address_is_ok_untagged_and_not_checked_twice(alerts: Alerts) -> None:
    shopify = FakeShopify({GID: _order()})
    c = await _seed(shopify=shopify)
    result = await run_pincode_sweep(c, NOW)
    assert result == {"due": 1, "ok": 1, "flagged": 0, "skipped": 0, "retry": 0}
    assert shopify.added == [] and alerts.texts == []
    assert _state(c).status == "ok" and _state(c).checked_at is not None
    assert (await run_pincode_sweep(c, NOW))["due"] == 0


async def test_wrong_state_cod_tags_alerts_once_and_schedules_the_warning(alerts: Alerts) -> None:
    shopify = FakeShopify(
        {GID: _order(shipping_address=_address(province="Maharashtra", province_code="MH"))}
    )
    c = await _seed(shopify=shopify)
    result = await run_pincode_sweep(c, NOW)
    assert result["flagged"] == 1
    assert shopify.added == [(GID, ["pincode-mismatch"])]
    assert len(alerts.texts) == 1 and "tavas1" in alerts.texts[0]
    assert _state(c).status == "state_mismatch"
    assert _state(c).warn_due_at == NOW + PINCODE_WARNING_DELAY
    assert PINCODE_WARNING_DELAY == timedelta(hours=2, minutes=10)


async def test_wrong_state_prepaid_tags_and_alerts_without_a_warning(alerts: Alerts) -> None:
    order = _order(
        shipping_address=_address(province="Maharashtra", province_code="MH"),
        payment_gateway_names=("razorpay",),
    )
    shopify = FakeShopify({GID: order})
    c = await _seed(shopify=shopify)
    await run_pincode_sweep(c, NOW)
    assert shopify.added == [(GID, ["pincode-mismatch"])]
    assert len(alerts.texts) == 1
    assert _state(c).warn_due_at is None


async def test_soft_city_mismatch_cod_tags_and_alerts_without_a_warning(alerts: Alerts) -> None:
    shopify = FakeShopify({GID: _order(shipping_address=_address(city="Mumbai"))})
    c = await _seed(shopify=shopify)
    await run_pincode_sweep(c, NOW)
    assert _state(c).status == "city_mismatch"
    assert shopify.added == [(GID, ["pincode-mismatch"])]
    assert len(alerts.texts) == 1
    assert _state(c).warn_due_at is None


async def test_invalid_pincode_gets_the_invalid_tag(alerts: Alerts) -> None:
    shopify = FakeShopify({GID: _order(shipping_address=_address(zip="123"))})
    c = await _seed(shopify=shopify)
    await run_pincode_sweep(c, NOW)
    assert shopify.added == [(GID, ["pincode-invalid"])]
    assert _state(c).status == "invalid"


@pytest.mark.parametrize(
    "overrides", [{"cancelled_at": "2026-12-20T00:00:00Z"}, {"fulfillment_status": "FULFILLED"}]
)
async def test_cancelled_and_dispatched_orders_are_skipped(
    alerts: Alerts, overrides: dict[str, object]
) -> None:
    bad = _order(shipping_address=_address(province="Maharashtra", province_code="MH"), **overrides)
    shopify = FakeShopify({GID: bad})
    c = await _seed(shopify=shopify)
    result = await run_pincode_sweep(c, NOW)
    assert result == {"due": 1, "ok": 0, "flagged": 0, "skipped": 1, "retry": 0}
    assert shopify.added == [] and alerts.texts == []
    assert _state(c).status == "skipped"


async def test_shopify_outage_retries_then_gives_up_after_six_hours(alerts: Alerts) -> None:
    c = await _seed(shopify=FakeShopify(all_raise=True))
    first = await run_pincode_sweep(c, NOW)
    assert first == {"due": 1, "ok": 0, "flagged": 0, "skipped": 0, "retry": 1}
    assert GID not in c.ingest._pincode  # type: ignore[attr-defined]
    assert (await run_pincode_sweep(c, NOW))["retry"] == 1  # still retried next tick
    c.ingest._mapping_created_at[GID] = NOW - timedelta(hours=7)  # type: ignore[attr-defined]
    last = await run_pincode_sweep(c, NOW)
    assert last["skipped"] == 1 and last["retry"] == 0
    assert _state(c).status == "gave_up"


async def test_a_transient_failure_stops_the_rest_of_the_tick(alerts: Alerts) -> None:
    shopify = FakeShopify({GID: ValueError("bad"), GID2: _order(GID2)})
    c = await _seed(GID, GID2, shopify=shopify)
    c.ingest._mapping_created_at[GID] = NOW  # type: ignore[attr-defined]
    c.ingest._mapping_created_at[GID2] = NOW - timedelta(minutes=5)  # type: ignore[attr-defined]
    result = await run_pincode_sweep(c, NOW)
    assert result == {"due": 1, "ok": 0, "flagged": 0, "skipped": 0, "retry": 1}
    assert GID2 not in c.ingest._pincode  # type: ignore[attr-defined]


async def test_a_give_up_does_not_stop_a_later_good_row(alerts: Alerts) -> None:
    shopify = FakeShopify({GID: ValueError("bad"), GID2: _order(GID2)})
    c = await _seed(GID, GID2, shopify=shopify)
    c.ingest._mapping_created_at[GID] = NOW - timedelta(hours=7)  # type: ignore[attr-defined]
    c.ingest._mapping_created_at[GID2] = NOW - timedelta(hours=8)  # type: ignore[attr-defined]
    result = await run_pincode_sweep(c, NOW)
    assert result == {"due": 2, "ok": 1, "flagged": 0, "skipped": 1, "retry": 0}
    assert _state(c).status == "gave_up" and _state(c, GID2).status == "ok"


async def test_no_shipping_address_is_skipped(alerts: Alerts) -> None:
    c = await _seed(shopify=FakeShopify({GID: _order(shipping_address=None)}))
    assert (await run_pincode_sweep(c, NOW))["skipped"] == 1
    assert _state(c).status == "skipped"


async def test_no_mapping_phone_is_skipped(alerts: Alerts) -> None:
    c = await _seed(shopify=FakeShopify({GID: _order()}))
    c.ingest.mappings[GID] = replace(c.ingest.mappings[GID], phone_e164=None)  # type: ignore[attr-defined]
    assert (await run_pincode_sweep(c, NOW))["skipped"] == 1
    assert _state(c).status == "skipped"


async def test_unauthorised_order_retries_and_is_not_recorded(alerts: Alerts) -> None:
    other = _order(phone="+911111111111", shipping_phone=None)
    c = await _seed(shopify=FakeShopify({GID: other}))
    assert (await run_pincode_sweep(c, NOW))["retry"] == 1
    assert GID not in c.ingest._pincode  # type: ignore[attr-defined]
    c.ingest._mapping_created_at[GID] = NOW - timedelta(hours=7)  # type: ignore[attr-defined]
    assert (await run_pincode_sweep(c, NOW))["skipped"] == 1
    assert _state(c).status == "gave_up"


async def test_backfill_claims_the_alert_but_does_not_send(alerts: Alerts) -> None:
    shopify = FakeShopify({GID: _order(shipping_address=_address(zip="123"))})
    c = await _seed(shopify=shopify)
    assert await check_order(c, GID, NOW, warn=True, alert=False) == "invalid"
    assert alerts.texts == []
    assert _state(c).alerted_at == NOW


async def test_warn_false_never_schedules_a_warning(alerts: Alerts) -> None:
    shopify = FakeShopify({GID: _order(shipping_address=_address(zip="123"))})
    c = await _seed(shopify=shopify)
    await check_order(c, GID, NOW, warn=False, alert=True)
    assert _state(c).warn_due_at is None


async def test_an_erroring_alert_send_releases_the_claim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def boom(*args: object) -> str:
        raise OSError("net")

    monkeypatch.setattr("app.jobs.pincode_check.alert_owner_text", boom)
    shopify = FakeShopify({GID: _order(shipping_address=_address(zip="123"))})
    c = await _seed(shopify=shopify)
    assert (await run_pincode_sweep(c, NOW))["retry"] == 1
    assert _state(c).alerted_at is None
    assert _state(c).checked_at is None


async def test_failed_owner_alert_is_retried_and_alerts_once_overall(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = Alerts(["failed", "sent"])
    monkeypatch.setattr("app.jobs.pincode_check.alert_owner_text", fake)
    shopify = FakeShopify({GID: _order(shipping_address=_address(zip="123"))})
    c = await _seed(shopify=shopify)
    assert (await run_pincode_sweep(c, NOW))["retry"] == 1
    assert GID not in c.ingest._pincode or _state(c).checked_at is None  # type: ignore[attr-defined]
    assert (await run_pincode_sweep(c, NOW))["flagged"] == 1
    assert len(fake.texts) == 2  # one failed attempt, one delivered
    assert (await run_pincode_sweep(c, NOW))["due"] == 0


async def test_unset_owner_number_suppresses_without_a_retry_loop() -> None:
    shopify = FakeShopify({GID: _order(shipping_address=_address(zip="123"))})
    c = await _seed(shopify=shopify)
    await save_controls(c.config, AdminControls(send_mode="live", owner_alert_number=""))
    result = await run_pincode_sweep(c, NOW)
    assert result["flagged"] == 1 and result["retry"] == 0
    assert _state(c).status == "invalid"
    assert (await run_pincode_sweep(c, NOW))["due"] == 0


async def test_send_mode_suppress_is_final_not_retried() -> None:
    shopify = FakeShopify({GID: _order(shipping_address=_address(zip="123"))})
    c = await _seed(shopify=shopify)
    await save_controls(c.config, AdminControls(send_mode="allowlist", owner_alert_number=OWNER))
    result = await run_pincode_sweep(c, NOW)
    assert result["flagged"] == 1 and result["retry"] == 0
    assert (await run_pincode_sweep(c, NOW))["due"] == 0


async def test_orders_older_than_48_hours_are_not_picked(alerts: Alerts) -> None:
    shopify = FakeShopify({GID: _order()})
    c = await _seed(shopify=shopify)
    c.ingest._mapping_created_at[GID] = NOW - timedelta(hours=49)  # type: ignore[attr-defined]
    assert (await run_pincode_sweep(c, NOW))["due"] == 0
