"""The pincode flag sweep: tags, owner alert and the recorded check for unchecked orders."""

import asyncio
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from app.admin.controls import AdminControls, save_controls
from app.core.pincode_check import PincodeRow
from app.deps import Container, get_container, reset_container
from app.jobs.pincode_check import (
    CHECK_WINDOW,
    PINCODE_WARNING_DELAY,
    check_order,
    check_order_detail,
    run_pincode_sweep,
)
from app.shopify.errors import (
    ShopifyGraphQLError,
    ShopifyThrottled,
    ShopifyUnavailable,
    TokenGrantError,
)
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
        self,
        orders: dict[str, Order | Exception | list[Order]] | None = None,
        *,
        all_raise: bool = False,
        tag_errors: frozenset[str] = frozenset(),
    ) -> None:
        self.orders = orders or {}
        self.all_raise = all_raise
        self.tag_errors = tag_errors
        self.calls: list[str] = []
        self.added: list[tuple[str, list[str]]] = []
        self.removed: list[tuple[str, list[str]]] = []

    async def get_order(self, gid: str) -> Order | None:
        self.calls.append(gid)
        if self.all_raise:
            raise ShopifyUnavailable("down")
        found = self.orders.get(gid)
        if isinstance(found, list):  # successive snapshots, one per call
            return found.pop(0) if len(found) > 1 else found[0]
        if isinstance(found, Exception):
            raise found
        return found

    async def add_tags(self, auth: AuthorizedOrder, tags: Sequence[str]) -> None:
        if auth.order.gid in self.tag_errors:
            raise ShopifyUnavailable("tag write down")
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


def _counts(**kw: int) -> dict[str, int]:
    base = {"due": 0, "ok": 0, "flagged": 0, "skipped": 0, "retry": 0}
    return {**base, "alert_failed": 0, "unknown": 0, **kw}


def _state(c: Container, gid: str = GID):  # type: ignore[no-untyped-def]
    return c.ingest._pincode[gid]  # type: ignore[attr-defined]


async def test_good_address_is_ok_untagged_and_not_checked_twice(alerts: Alerts) -> None:
    shopify = FakeShopify({GID: _order()})
    c = await _seed(shopify=shopify)
    result = await run_pincode_sweep(c, NOW)
    assert result == {
        "due": 1,
        "ok": 1,
        "flagged": 0,
        "skipped": 0,
        "retry": 0,
        "alert_failed": 0,
        "unknown": 0,
    }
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
    assert result == {
        "due": 1,
        "ok": 0,
        "flagged": 0,
        "skipped": 1,
        "retry": 0,
        "alert_failed": 0,
        "unknown": 0,
    }
    assert shopify.added == [] and alerts.texts == []
    assert _state(c).status == "skipped"


async def test_shopify_outage_retries_and_never_gives_up(alerts: Alerts) -> None:
    c = await _seed(shopify=FakeShopify(all_raise=True))
    first = await run_pincode_sweep(c, NOW)
    assert first == _counts(due=1, retry=1)
    assert GID not in c.ingest._pincode  # type: ignore[attr-defined]
    assert (await run_pincode_sweep(c, NOW))["retry"] == 1  # still retried next tick
    c.ingest._mapping_created_at[GID] = NOW - timedelta(hours=7)  # type: ignore[attr-defined]
    for _ in range(2):  # past the give-up age: an outage still never abandons the row
        assert await run_pincode_sweep(c, NOW) == _counts(due=1, retry=1)
    assert GID not in c.ingest._pincode  # type: ignore[attr-defined]


async def test_a_transient_failure_stops_the_rest_of_the_tick(alerts: Alerts) -> None:
    shopify = FakeShopify({GID: ShopifyThrottled("throttled"), GID2: _order(GID2)})
    c = await _seed(GID, GID2, shopify=shopify)
    c.ingest._mapping_created_at[GID] = NOW  # type: ignore[attr-defined]
    c.ingest._mapping_created_at[GID2] = NOW - timedelta(minutes=5)  # type: ignore[attr-defined]
    result = await run_pincode_sweep(c, NOW)
    assert result == {
        "due": 1,
        "ok": 0,
        "flagged": 0,
        "skipped": 0,
        "retry": 1,
        "alert_failed": 0,
        "unknown": 0,
    }
    assert GID2 not in c.ingest._pincode  # type: ignore[attr-defined]


async def test_a_give_up_does_not_stop_a_later_good_row(alerts: Alerts) -> None:
    foreign = _order(phone="+911111111111", shipping_phone=None)  # row-specific: not authorised
    shopify = FakeShopify({GID: foreign, GID2: _order(GID2)})
    c = await _seed(GID, GID2, shopify=shopify)
    c.ingest._mapping_created_at[GID] = NOW - timedelta(hours=7)  # type: ignore[attr-defined]
    c.ingest._mapping_created_at[GID2] = NOW - timedelta(hours=8)  # type: ignore[attr-defined]
    result = await run_pincode_sweep(c, NOW)
    assert result == {
        "due": 2,
        "ok": 1,
        "flagged": 0,
        "skipped": 1,
        "retry": 0,
        "alert_failed": 0,
        "unknown": 0,
    }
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
    assert await run_pincode_sweep(c, NOW) == _counts(due=1, flagged=1, alert_failed=1)
    assert _state(c).alerted_at is None
    assert _state(c).status == "invalid" and _state(c).checked_at == NOW
    assert _state(c).warn_due_at == NOW + PINCODE_WARNING_DELAY


async def test_failed_owner_alert_still_records_the_check_and_is_not_retried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = Alerts(["failed", "sent"])
    monkeypatch.setattr("app.jobs.pincode_check.alert_owner_text", fake)
    shopify = FakeShopify({GID: _order(shipping_address=_address(zip="123"))})
    c = await _seed(shopify=shopify)
    assert await run_pincode_sweep(c, NOW) == _counts(due=1, flagged=1, alert_failed=1)
    assert shopify.added == [(GID, ["pincode-invalid"])]
    assert _state(c).status == "invalid" and _state(c).alerted_at is None
    # The customer warning is scheduled even though the owner alert failed.
    assert _state(c).warn_due_at == NOW + PINCODE_WARNING_DELAY
    assert (await run_pincode_sweep(c, NOW))["due"] == 0  # accepted: no alert retry
    assert len(fake.texts) == 1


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


# --- F1: an empty directory is no evidence ---


async def test_an_empty_directory_flags_nothing_and_leaves_rows_unchecked(alerts: Alerts) -> None:
    bad = _order(shipping_address=_address(zip="999999"), tags=("pincode-mismatch",))
    shopify = FakeShopify({GID: bad})
    c = await _seed(shopify=shopify)
    await c.ingest.replace_pincode_directory([])
    for _ in range(2):  # no retry stall, no give-up: just left for after the directory loads
        assert await run_pincode_sweep(c, NOW) == _counts(unknown=1)
    assert shopify.added == [] and shopify.removed == [] and alerts.texts == []
    assert shopify.calls == []  # no Shopify call spent when there is nothing to check against
    assert GID not in c.ingest._pincode  # type: ignore[attr-defined]
    await c.ingest.replace_pincode_directory(SURAT)
    assert (await run_pincode_sweep(c, NOW))["flagged"] == 1  # re-checked once loaded


async def test_check_order_on_an_empty_directory_is_unknown_and_unrecorded(
    alerts: Alerts,
) -> None:
    shopify = FakeShopify({GID: _order(shipping_address=_address(zip="999999"))})
    c = await _seed(shopify=shopify)
    await c.ingest.replace_pincode_directory([])
    outcome = await check_order_detail(c, GID, NOW, warn=True, alert=True)
    assert outcome.status == "unknown" and outcome.alert_failed is False
    assert shopify.added == [] and alerts.texts == []
    assert GID not in c.ingest._pincode  # type: ignore[attr-defined]


async def test_directory_emptied_mid_sweep_stops_without_recording(
    alerts: Alerts, monkeypatch: pytest.MonkeyPatch
) -> None:
    shopify = FakeShopify(
        {GID: _order(shipping_address=_address(zip="999999")), GID2: _order(GID2)}
    )
    c = await _seed(GID, GID2, shopify=shopify)
    c.ingest._mapping_created_at[GID2] = NOW - timedelta(minutes=5)  # type: ignore[attr-defined]
    answers = [True, False]  # loaded at the sweep's start, gone by the first row

    async def loaded() -> bool:
        return answers.pop(0) if answers else False

    monkeypatch.setattr(c.ingest, "pincode_directory_loaded", loaded)
    monkeypatch.setattr(c.ingest, "pincode_rows", _no_rows)
    assert await run_pincode_sweep(c, NOW) == _counts(due=1, unknown=1)
    assert GID not in c.ingest._pincode and GID2 not in c.ingest._pincode  # type: ignore[attr-defined]


async def _no_rows(pincode: str) -> list[PincodeRow]:
    return []


# --- F2: the owner alert never gates the customer warning ---


async def test_a_raising_alert_load_releases_the_claim_and_still_records(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def boom(store: object) -> object:
        raise RuntimeError("config store down")

    monkeypatch.setattr("app.jobs.pincode_check.load_controls", boom)
    shopify = FakeShopify({GID: _order(shipping_address=_address(zip="123"))})
    c = await _seed(shopify=shopify)
    outcome = await check_order_detail(c, GID, NOW, warn=True, alert=True)
    assert outcome.status == "invalid" and outcome.alert_failed is True
    assert _state(c).alerted_at is None and _state(c).status == "invalid"


async def test_backfill_mode_never_reports_an_alert_failure(alerts: Alerts) -> None:
    shopify = FakeShopify({GID: _order(shipping_address=_address(zip="123"))})
    c = await _seed(shopify=shopify)
    outcome = await check_order_detail(c, GID, NOW, warn=False, alert=False)
    assert outcome.alert_failed is False and alerts.texts == []


# --- F3: stop rules and give-up only on row-specific failures ---


def _two_rows(c: Container) -> None:
    c.ingest._mapping_created_at[GID] = NOW  # type: ignore[attr-defined]
    c.ingest._mapping_created_at[GID2] = NOW - timedelta(minutes=5)  # type: ignore[attr-defined]


async def test_an_outage_on_an_old_row_stops_the_tick_and_never_gives_up(alerts: Alerts) -> None:
    shopify = FakeShopify({GID: ShopifyUnavailable("down"), GID2: _order(GID2)})
    c = await _seed(GID, GID2, shopify=shopify)
    _two_rows(c)
    c.ingest._mapping_created_at[GID] = NOW - timedelta(hours=7)  # type: ignore[attr-defined]
    c.ingest._mapping_created_at[GID2] = NOW - timedelta(hours=8)  # type: ignore[attr-defined]
    for _ in range(2):
        assert await run_pincode_sweep(c, NOW) == _counts(due=1, retry=1)
    assert shopify.calls == [GID, GID]  # the second row was never attempted
    assert GID not in c.ingest._pincode and GID2 not in c.ingest._pincode  # type: ignore[attr-defined]


async def test_a_failed_alert_stops_the_tick_and_the_next_tick_continues(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = Alerts(["failed", "sent"])
    monkeypatch.setattr("app.jobs.pincode_check.alert_owner_text", fake)
    bad = {"shipping_address": _address(zip="123")}
    shopify = FakeShopify({GID: _order(**bad), GID2: _order(GID2, **bad)})
    c = await _seed(GID, GID2, shopify=shopify)
    _two_rows(c)
    assert await run_pincode_sweep(c, NOW) == _counts(due=1, flagged=1, alert_failed=1)
    assert GID2 not in c.ingest._pincode  # type: ignore[attr-defined]
    assert await run_pincode_sweep(c, NOW) == _counts(due=1, flagged=1)
    assert await run_pincode_sweep(c, NOW) == _counts()  # no loop
    assert len(fake.texts) == 2


async def test_an_unauthorised_row_does_not_stop_the_next_row(alerts: Alerts) -> None:
    foreign = _order(phone="+911111111111", shipping_phone=None)
    shopify = FakeShopify({GID: foreign, GID2: _order(GID2)})
    c = await _seed(GID, GID2, shopify=shopify)
    _two_rows(c)
    assert await run_pincode_sweep(c, NOW) == _counts(due=2, ok=1, retry=1)
    assert await run_pincode_sweep(c, NOW) == _counts(due=1, retry=1)  # only the stuck row


async def test_a_tag_error_on_one_row_does_not_stop_the_next_row(alerts: Alerts) -> None:
    bad = {"shipping_address": _address(zip="123")}
    shopify = FakeShopify(
        {GID: _order(**bad), GID2: _order(GID2, **bad)}, tag_errors=frozenset({GID})
    )
    c = await _seed(GID, GID2, shopify=shopify)
    _two_rows(c)
    assert await run_pincode_sweep(c, NOW) == _counts(due=2, flagged=1, retry=1)
    assert shopify.added == [(GID2, ["pincode-invalid"])]
    c.ingest._mapping_created_at[GID] = NOW - timedelta(hours=7)  # type: ignore[attr-defined]
    assert await run_pincode_sweep(c, NOW) == _counts(due=1, skipped=1)  # row-specific give-up
    assert _state(c).status == "gave_up"
    assert await run_pincode_sweep(c, NOW) == _counts()


async def test_a_store_error_on_one_row_does_not_stop_the_next_row(
    alerts: Alerts, monkeypatch: pytest.MonkeyPatch
) -> None:
    shopify = FakeShopify({GID: _order(), GID2: _order(GID2)})
    c = await _seed(GID, GID2, shopify=shopify)
    _two_rows(c)
    real = c.ingest.record_pincode_check

    async def flaky(gid: str, status: str, now: datetime, due: datetime | None) -> None:
        if gid == GID:
            raise OSError("db blip")
        await real(gid, status, now, due)

    monkeypatch.setattr(c.ingest, "record_pincode_check", flaky)
    assert await run_pincode_sweep(c, NOW) == _counts(due=2, ok=1, retry=1)
    assert _state(c, GID2).status == "ok"


# --- F4: wall-clock guard ---


async def test_a_spent_deadline_attempts_no_row(alerts: Alerts) -> None:
    shopify = FakeShopify({GID: _order()})
    c = await _seed(shopify=shopify)
    spent = asyncio.get_running_loop().time() - 1
    assert await run_pincode_sweep(c, NOW, deadline=spent) == _counts()
    assert shopify.calls == []
    assert (await run_pincode_sweep(c, NOW))["ok"] == 1  # left for the next tick


async def test_the_deadline_is_checked_before_every_row(
    alerts: Alerts, monkeypatch: pytest.MonkeyPatch
) -> None:
    shopify = FakeShopify({GID: _order(), GID2: _order(GID2)})
    c = await _seed(GID, GID2, shopify=shopify)
    _two_rows(c)
    clock = iter([0.0, 10.0])
    monkeypatch.setattr("app.jobs.pincode_check._now_mono", lambda: next(clock))
    assert await run_pincode_sweep(c, NOW, deadline=5.0) == _counts(due=1, ok=1)
    assert shopify.calls.count(GID2) == 0


# --- F10: tags and address come from the same (authorised) snapshot ---


async def test_the_address_is_read_from_the_authorised_snapshot(alerts: Alerts) -> None:
    first = _order()  # good address on the first fetch
    second = _order(shipping_address=_address(zip="123"))  # changed by the authorised fetch
    shopify = FakeShopify({GID: [first, second]})
    c = await _seed(shopify=shopify)
    assert await check_order(c, GID, NOW, warn=True, alert=True) == "invalid"
    assert shopify.added == [(GID, ["pincode-invalid"])]


async def test_an_authorised_snapshot_without_an_address_is_skipped(alerts: Alerts) -> None:
    shopify = FakeShopify({GID: [_order(), _order(shipping_address=None)]})
    c = await _seed(shopify=shopify)
    assert await check_order(c, GID, NOW, warn=True, alert=True) == "skipped"
    assert shopify.added == []


def test_check_window_is_public_and_48_hours() -> None:
    assert CHECK_WINDOW == timedelta(hours=48)


# --- N1: only transport/auth/token errors from get_order count as an outage ---


@pytest.mark.parametrize("error", [ShopifyGraphQLError(["bad id"]), ValueError("unparseable")])
async def test_a_row_specific_fetch_error_does_not_stop_the_next_row_and_is_given_up(
    alerts: Alerts, error: Exception
) -> None:
    shopify = FakeShopify({GID: error, GID2: _order(GID2)})
    c = await _seed(GID, GID2, shopify=shopify)
    _two_rows(c)
    assert await run_pincode_sweep(c, NOW) == _counts(due=2, ok=1, retry=1)
    assert _state(c, GID2).status == "ok"
    assert await run_pincode_sweep(c, NOW) == _counts(due=1, retry=1)
    c.ingest._mapping_created_at[GID] = NOW - timedelta(hours=7)  # type: ignore[attr-defined]
    assert await run_pincode_sweep(c, NOW) == _counts(due=1, skipped=1)
    assert _state(c).status == "gave_up"
    assert await run_pincode_sweep(c, NOW) == _counts()


@pytest.mark.parametrize(
    "error", [ShopifyUnavailable("down"), ShopifyThrottled("slow"), TokenGrantError("grant")]
)
async def test_a_transport_fetch_error_stops_the_tick_and_never_gives_up(
    alerts: Alerts, error: Exception
) -> None:
    shopify = FakeShopify({GID: error, GID2: _order(GID2)})
    c = await _seed(GID, GID2, shopify=shopify)
    _two_rows(c)
    c.ingest._mapping_created_at[GID] = NOW - timedelta(hours=7)  # type: ignore[attr-defined]
    c.ingest._mapping_created_at[GID2] = NOW - timedelta(hours=8)  # type: ignore[attr-defined]
    for _ in range(2):
        assert await run_pincode_sweep(c, NOW) == _counts(due=1, retry=1)
    assert GID not in c.ingest._pincode and GID2 not in c.ingest._pincode  # type: ignore[attr-defined]


async def test_unlisted_cod_pincode_tags_alerts_once_and_never_schedules_a_warning(
    alerts: Alerts,
) -> None:
    # 395099 is absent from the directory but 395xxx is a Gujarat prefix: soft, owner-only.
    shopify = FakeShopify({GID: _order(shipping_address=_address(zip="395099"))})
    c = await _seed(shopify=shopify)
    result = await run_pincode_sweep(c, NOW)
    assert result == _counts(due=1, flagged=1)
    assert shopify.added == [(GID, ["pincode-unlisted"])]
    assert len(alerts.texts) == 1
    assert "tavas1" in alerts.texts[0] and "395099" in alerts.texts[0]
    assert "not in the postal directory" in alerts.texts[0]
    assert _state(c).status == "unlisted"
    assert _state(c).warn_due_at is None
    assert await c.ingest.find_due_pincode_warnings(NOW + timedelta(days=1)) == []
    assert (await run_pincode_sweep(c, NOW))["due"] == 0  # checked once, alerted once
    assert len(alerts.texts) == 1


async def test_absent_pincode_with_another_states_prefix_stays_invalid(alerts: Alerts) -> None:
    shopify = FakeShopify({GID: _order(shipping_address=_address(zip="600079"))})
    c = await _seed(shopify=shopify)
    await run_pincode_sweep(c, NOW)
    assert shopify.added == [(GID, ["pincode-invalid"])]
    assert _state(c).status == "invalid"
    assert _state(c).warn_due_at == NOW + PINCODE_WARNING_DELAY
