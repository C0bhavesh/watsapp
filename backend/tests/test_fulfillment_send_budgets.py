"""The two fulfillment send paths use their own budgets (chat quality spec 2026-12-09)."""

import json
from datetime import UTC, datetime, timedelta

import pytest

from app.deps import get_container, reset_container
from app.jobs.delivery_confirm import run_delivery_confirm
from app.shopify.models import Fulfillment, Order
from app.store.base import OutboundDraft  # noqa: F401 - documents the queued row type

PHONE = "+919664290413"
ORDER = "gid://shopify/Order/88"
FGID = "gid://shopify/Fulfillment/88"


@pytest.fixture(autouse=True)
async def _fresh(master_key: str, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("APP_MASTER_KEY", master_key)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    reset_container()
    yield
    reset_container()


@pytest.fixture
def budgets(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    seen: list[float] = []

    async def spy(c: object, outbound_id: int | None, timeout: float = 3.0) -> None:
        seen.append(timeout)

    monkeypatch.setattr("app.channels.shopify_webhook.send_inline_outbound", spy)
    return seen


def test_webhook_budget_is_raised_but_fits_the_shopify_ack() -> None:
    from app.channels.shopify_webhook import (
        _FULFILLMENT_INLINE_SEND_TIMEOUT_SECONDS,
        SWEEP_SEND_TIMEOUT_SECONDS,
    )

    assert _FULFILLMENT_INLINE_SEND_TIMEOUT_SECONDS == 2.5
    assert SWEEP_SEND_TIMEOUT_SECONDS == 4.0


async def test_delivered_sweep_send_uses_the_sweep_budget(budgets: list[float]) -> None:
    store = get_container().ingest
    await store.upsert_order_mirror(
        Order(
            gid=ORDER,
            name="tavas3733",
            email=None,
            phone=PHONE,
            shipping_phone=None,
            billing_phone=None,
            financial_status="PAID",
            fulfillment_status="FULFILLED",
            cancelled_at=None,
            tags=(),
            payment_gateway_names=(),
            total=None,
            customer_locale=None,
        )
    )
    await store.upsert_fulfillment(
        ORDER,
        Fulfillment(
            gid=FGID,
            status="success",
            tracking_company="Delhivery",
            tracking_number="AWB1",
            tracking_url=None,
        ),
    )
    await store.set_fulfillment_shipment_status(FGID, "delivered")
    await store.record_pending_delivery_confirmation(
        fulfillment_gid=FGID,
        order_gid=ORDER,
        phone_e164=PHONE,
        due_at=datetime.now(UTC) - timedelta(minutes=1),
    )
    result = await run_delivery_confirm(get_container())
    assert result["sent"] == 1
    assert budgets == [4.0]
    payload = json.loads(store.outbound[f"fulfillment_delivered:{FGID}"].payload_json)  # type: ignore[attr-defined]
    assert payload["template"] == "order_delivered"
