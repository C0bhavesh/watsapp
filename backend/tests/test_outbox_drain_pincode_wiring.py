"""The drain runs the pincode sweep, reports it only when something was due, and survives it."""

import json
from datetime import UTC, datetime

import pytest

from app.admin.controls import AdminControls, save_controls
from app.channels.whatsapp_sender import SendResult
from app.core.pincode_check import PincodeRow
from app.deps import get_container, reset_container
from app.jobs.outbox_drain import run_outbox_drain
from app.shopify.models import Order, ShippingAddress
from app.store.base import MappingUpsert, OutboundDraft

PHONE = "+919664290413"
GID = "gid://shopify/Order/1"
ADDRESS = ShippingAddress(
    "Suman", "Shah", "12 Ring Road", None, "Surat", "Gujarat", "GJ", "395007", "IN", PHONE
)
ORDER = Order(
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
    shipping_address=ADDRESS,
)


@pytest.fixture(autouse=True)
async def _fresh(master_key: str, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("APP_MASTER_KEY", master_key)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    reset_container()
    c = get_container()
    await c.config.set_secret("whatsapp:access_token", "tok")
    await c.config.set_secret("whatsapp:app_secret", "sec")
    await c.config.set_secret("whatsapp:verify_token", "ver")
    await c.config.set_plain("whatsapp:phone_number_id", "1298805403309058")
    await c.config.set_plain("whatsapp:waba_id", "2454816495000045")
    await c.config.set_plain("whatsapp:api_version", "v23.0")
    await save_controls(c.config, AdminControls(send_mode="live"))
    yield
    reset_container()


class FakeShopify:
    async def get_order(self, gid: str) -> Order | None:
        return ORDER

    async def add_tags(self, auth: object, tags: object) -> None:
        return None

    async def remove_tags(self, auth: object, tags: object) -> None:
        return None


async def _ingest_unchecked() -> None:
    c = get_container()
    await c.ingest.replace_pincode_directory(
        [PincodeRow("395007", "Adajan S.O", "Surat", "GJ", "Gujarat")]
    )
    await c.ingest.ingest_order_created(
        "w1",
        "orders/create",
        MappingUpsert(GID, "tavas1", 1, PHONE, "Suman", None, "en", None, False),
        None,
    )


async def _queue_reminder() -> None:
    await get_container().ingest.enqueue_outbound(
        OutboundDraft(
            dedupe_key="order_reminder:gid://shopify/Order/2",
            kind="order_reminder",
            phone_e164=PHONE,
            payload_json=json.dumps(
                {"template": "v2_cod", "language": "en", "body_params": {"customer_name": "A"}}
            ),
        )
    )


def _sender(monkeypatch: pytest.MonkeyPatch) -> None:
    async def send(*args: object, **kwargs: object) -> SendResult:
        return SendResult(ok=True, status_code=200, wamid="wamid.x", error=None)

    monkeypatch.setattr("app.jobs.outbox_drain.send_template", send)


async def test_due_checks_are_reported_under_pincode_checks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    c = get_container()
    await _ingest_unchecked()
    c.shopify = FakeShopify()  # type: ignore[assignment]
    _sender(monkeypatch)
    result = await run_outbox_drain(c)
    assert result["pincode_checks"] == {"due": 1, "ok": 1, "flagged": 0, "skipped": 0, "retry": 0}
    assert "address_prompts" not in result
    assert datetime.now(UTC)  # drain ran to completion


async def test_nothing_due_leaves_the_result_shape_untouched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    c = get_container()
    await _queue_reminder()
    _sender(monkeypatch)
    result = await run_outbox_drain(c)
    assert result == {"drained": 1, "sent": 1, "suppressed": 0, "failed": 0, "undeliverable": 0}


async def test_a_failing_pincode_sweep_never_stops_the_drain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    c = get_container()
    await _queue_reminder()

    async def boom(created_after: object, created_before: object, limit: int = 25) -> list[object]:
        raise RuntimeError("boom")

    monkeypatch.setattr(c.ingest, "find_unchecked_pincode", boom)
    _sender(monkeypatch)
    result = await run_outbox_drain(c)
    assert result == {"drained": 1, "sent": 1, "suppressed": 0, "failed": 0, "undeliverable": 0}
