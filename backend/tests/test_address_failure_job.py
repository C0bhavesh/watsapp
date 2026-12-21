"""flag_address_failure: courier address-failure tag plus a once-only owner alert."""

from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime

import pytest

from app.admin.controls import AdminControls, save_controls
from app.deps import Container, get_container, reset_container
from app.jobs.address_failure import flag_address_failure
from app.shopify.errors import ShopifyUnavailable
from app.shopify.models import AuthorizedOrder, Order
from app.store.base import MappingUpsert

NOW = datetime.now(UTC)
GID = "gid://shopify/Order/1"
PHONE = "+919664290413"
OWNER = "+919999900000"


def _order(**overrides: object) -> Order:
    base = Order(
        gid=GID,
        name="tavas1",
        email=None,
        phone=PHONE,
        shipping_phone=PHONE,
        billing_phone=None,
        financial_status=None,
        fulfillment_status=None,
        cancelled_at=None,
        tags=(),
        payment_gateway_names=(),
        total=None,
        customer_locale=None,
    )
    return replace(base, **overrides)  # type: ignore[arg-type]


class FakeShopify:
    def __init__(self, order: Order | Exception | None, *, tag_raises: bool = False) -> None:
        self.order = order
        self.tag_raises = tag_raises
        self.added: list[tuple[str, list[str]]] = []

    async def get_order(self, gid: str) -> Order | None:
        if isinstance(self.order, Exception):
            raise self.order
        return self.order

    async def add_tags(self, auth: AuthorizedOrder, tags: Sequence[str]) -> None:
        if self.tag_raises:
            raise ShopifyUnavailable("tag down")
        self.added.append((auth.order.gid, list(tags)))


class Alerts:
    def __init__(self, outcomes: list[str] | None = None, *, raises: bool = False) -> None:
        self.texts: list[str] = []
        self.outcomes = outcomes or []
        self.raises = raises

    async def __call__(self, c: object, cfg: object, controls: object, text: str) -> str:
        self.texts.append(text)
        if self.raises:
            raise RuntimeError("send blew up")
        return self.outcomes.pop(0) if self.outcomes else "sent"


@pytest.fixture(autouse=True)
async def _fresh(master_key: str, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("APP_MASTER_KEY", master_key)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    reset_container()
    yield
    reset_container()


@pytest.fixture
def alerts(monkeypatch: pytest.MonkeyPatch) -> Alerts:
    fake = Alerts()
    monkeypatch.setattr("app.jobs.address_failure.alert_owner_text", fake)
    return fake


async def _seed(shopify: FakeShopify, *, owner: str = OWNER, whatsapp: bool = True) -> Container:
    c = get_container()
    if whatsapp:
        await c.config.set_secret("whatsapp:access_token", "tok")
        await c.config.set_secret("whatsapp:app_secret", "sec")
        await c.config.set_secret("whatsapp:verify_token", "ver")
        await c.config.set_plain("whatsapp:phone_number_id", "1298805403309058")
        await c.config.set_plain("whatsapp:waba_id", "2454816495000045")
        await c.config.set_plain("whatsapp:api_version", "v23.0")
    await save_controls(c.config, AdminControls(send_mode="live", owner_alert_number=owner))
    await c.ingest.ingest_order_created(
        "w1",
        "orders/create",
        MappingUpsert(GID, "tavas1", 1, PHONE, "Suman", None, "en", None, False),
        None,
    )
    c.shopify = shopify  # type: ignore[assignment]
    return c


def _claimed(c: Container) -> bool:
    return c.ingest._pincode[GID].address_failed_alerted_at is not None  # type: ignore[attr-defined]


async def test_first_signal_tags_and_alerts_once_and_a_second_does_nothing(alerts: Alerts) -> None:
    shopify = FakeShopify(_order())
    c = await _seed(shopify)
    assert await flag_address_failure(c, GID, NOW) is True
    assert shopify.added == [(GID, ["address-failed"])]
    assert len(alerts.texts) == 1 and "tavas1" in alerts.texts[0]
    assert "address-failed" in alerts.texts[0]
    assert await flag_address_failure(c, GID, NOW) is False
    assert len(shopify.added) == 1 and len(alerts.texts) == 1


async def test_an_order_already_tagged_is_not_tagged_again_but_still_alerts(
    alerts: Alerts,
) -> None:
    shopify = FakeShopify(_order(tags=("address-failed",)))
    c = await _seed(shopify)
    assert await flag_address_failure(c, GID, NOW) is True
    assert shopify.added == [] and len(alerts.texts) == 1


async def test_a_failed_alert_releases_the_claim_and_a_later_run_alerts(alerts: Alerts) -> None:
    alerts.outcomes = ["failed", "sent"]
    c = await _seed(FakeShopify(_order()))
    assert await flag_address_failure(c, GID, NOW) is False
    assert not _claimed(c)
    assert await flag_address_failure(c, GID, NOW) is True
    assert len(alerts.texts) == 2 and _claimed(c)


async def test_an_alert_that_raises_releases_the_claim_and_reraises(alerts: Alerts) -> None:
    alerts.raises = True
    c = await _seed(FakeShopify(_order()))
    with pytest.raises(RuntimeError):
        await flag_address_failure(c, GID, NOW)
    assert not _claimed(c)


async def test_owner_unset_is_suppressed_and_stays_claimed() -> None:
    shopify = FakeShopify(_order())
    c = await _seed(shopify, owner="")
    assert await flag_address_failure(c, GID, NOW) is True
    assert shopify.added == [(GID, ["address-failed"])]
    assert _claimed(c)
    assert await flag_address_failure(c, GID, NOW) is False


async def test_missing_whatsapp_config_is_suppressed_and_stays_claimed(alerts: Alerts) -> None:
    c = await _seed(FakeShopify(_order()), whatsapp=False)
    assert await flag_address_failure(c, GID, NOW) is True
    assert alerts.texts == [] and _claimed(c)


async def test_a_tag_failure_does_not_stop_the_alert(
    alerts: Alerts, caplog: pytest.LogCaptureFixture
) -> None:
    shopify = FakeShopify(_order(), tag_raises=True)
    c = await _seed(shopify)
    with caplog.at_level("WARNING"):
        assert await flag_address_failure(c, GID, NOW) is True
    assert len(alerts.texts) == 1 and _claimed(c)
    assert "ShopifyUnavailable" in caplog.text and "tag down" not in caplog.text


async def test_an_unauthorised_order_never_tags_but_still_alerts(alerts: Alerts) -> None:
    other = _order(phone="+910000000001", shipping_phone="+910000000001")
    shopify = FakeShopify(other)
    c = await _seed(shopify)
    assert await flag_address_failure(c, GID, NOW) is True
    assert shopify.added == [] and len(alerts.texts) == 1


async def test_a_shopify_outage_releases_the_claim_and_raises(alerts: Alerts) -> None:
    c = await _seed(FakeShopify(ShopifyUnavailable("down")))
    with pytest.raises(ShopifyUnavailable):
        await flag_address_failure(c, GID, NOW)
    assert not _claimed(c) and alerts.texts == []


async def test_a_missing_order_never_tags_releases_the_claim_and_raises(alerts: Alerts) -> None:
    shopify = FakeShopify(None)
    c = await _seed(shopify)
    with pytest.raises(RuntimeError):
        await flag_address_failure(c, GID, NOW)
    assert shopify.added == [] and alerts.texts == [] and not _claimed(c)


async def test_an_unmapped_order_is_not_claimed_and_does_nothing(alerts: Alerts) -> None:
    shopify = FakeShopify(_order())
    c = await _seed(shopify)
    assert await flag_address_failure(c, "gid://shopify/Order/404", NOW) is False
    assert shopify.added == [] and alerts.texts == []
