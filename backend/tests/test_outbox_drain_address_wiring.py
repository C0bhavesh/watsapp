"""The drain stamps the prompt due time when the order push is SENT (not the reminder), and runs
the sweep before claiming so a due prompt is sent in the same tick."""

import json
from datetime import UTC, datetime, timedelta

import pytest

from app.admin.controls import AdminControls, load_controls, save_controls
from app.channels.whatsapp_config import load_whatsapp_config
from app.channels.whatsapp_sender import SendResult
from app.deps import get_container, reset_container
from app.jobs.outbox_drain import run_outbox_drain, send_one_outbound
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
def _no_pincode_sweep(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests assert the pre-pincode drain result; the sweep has its own wiring tests."""

    async def idle(c: object, now: object = None, deadline: object = None) -> dict[str, int]:
        return {"due": 0}

    monkeypatch.setattr("app.jobs.outbox_drain.run_pincode_sweep", idle)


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


class FakeSender:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    async def __call__(
        self,
        http,
        cfg,
        to,
        template_name,
        language,
        body_params,
        button_payloads=(),
        header_image_url=None,
        url_button_suffix=None,
        timeout=20.0,
    ) -> SendResult:
        self.calls.append(
            {
                "to": to,
                "template": template_name,
                "language": language,
                "body_params": body_params,
                "button_payloads": list(button_payloads),
            }
        )
        return SendResult(ok=True, status_code=200, wamid="wamid.x", error=None)


class FakeShopify:
    def __init__(self, order: Order | None = None, raises: Exception | None = None) -> None:
        self.order, self.raises = order, raises

    async def get_order(self, gid: str) -> Order | None:
        if self.raises:
            raise self.raises
        return self.order


def _install_sender(monkeypatch: pytest.MonkeyPatch) -> FakeSender:
    sender = FakeSender()
    monkeypatch.setattr("app.jobs.outbox_drain.send_template", sender)
    return sender


async def _seed_push(dedupe_prefix: str = "order_created:") -> None:
    """A mapping plus one queued confirmation row (original push or reminder)."""
    c = get_container()
    mapping = MappingUpsert(GID, "tavas1", 1, PHONE, "Suman", None, "en", "PENDING", True)
    draft = OutboundDraft(
        dedupe_key=f"{dedupe_prefix}{GID}",
        kind="order_confirmation",
        phone_e164=PHONE,
        payload_json=json.dumps(
            {
                "template": "v2_cod",
                "language": "en",
                "body_params": {"customer_name": "Suman", "order_id": "tavas1"},
                "buttons": [f"order:confirm:{GID}", f"order:cancel:{GID}"],
            }
        ),
    )
    await c.ingest.ingest_order_created("w1", "orders/create", mapping, draft)


async def _send_the_queued_row(monkeypatch: pytest.MonkeyPatch) -> str:
    c = get_container()
    _install_sender(monkeypatch)
    controls = await load_controls(c.config)
    cfg = await load_whatsapp_config(c.config)
    assert cfg is not None
    (row,) = await c.ingest.claim_queued_outbound()
    return await send_one_outbound(c, cfg, controls, row)


async def test_sending_the_order_push_schedules_the_prompt_ten_minutes_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed_push("order_created:")
    assert await _send_the_queued_row(monkeypatch) == "sent"
    ingest = get_container().ingest
    now = datetime.now(UTC)
    assert await ingest.find_due_address_prompts(now + timedelta(minutes=9)) == []
    due = await ingest.find_due_address_prompts(now + timedelta(minutes=11))
    assert [d.order_gid for d in due] == [GID]


async def test_sending_the_reminder_does_not_schedule_the_prompt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed_push("order_reminder:")
    assert await _send_the_queued_row(monkeypatch) == "sent"
    later = datetime.now(UTC) + timedelta(days=1)
    assert await get_container().ingest.find_due_address_prompts(later) == []


async def test_a_due_prompt_is_queued_and_sent_in_the_same_drain_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    c = get_container()
    await _seed_push("order_created:")
    # Take the push out of the queue so only the prompt is left to send.
    (push,) = await c.ingest.claim_queued_outbound()
    await c.ingest.mark_outbound_sent(push.id, "wamid.push")
    await c.ingest.set_address_due(GID, datetime.now(UTC) - timedelta(minutes=1))
    c.shopify = FakeShopify(ORDER)  # type: ignore[assignment]
    sender = _install_sender(monkeypatch)

    result = await run_outbox_drain(c)

    assert result["address_prompts"] == {"due": 1, "queued": 1, "skipped": 0, "retry": 0}
    assert result["sent"] == 1
    assert [call["template"] for call in sender.calls] == ["v2_address"]
    assert sender.calls[0]["button_payloads"] == [f"order:address:ok:{GID}"]
    views = {v.dedupe_key: v for v in await c.ingest.recent_outbound(10)}
    assert views[f"address_prompt:{GID}"].state == "sent"


async def test_steady_state_result_has_no_address_key(monkeypatch: pytest.MonkeyPatch) -> None:
    c = get_container()
    await _seed_push("order_reminder:")  # nothing is due: a reminder never schedules the prompt
    sender = _install_sender(monkeypatch)

    result = await run_outbox_drain(c)

    assert result == {"drained": 1, "sent": 1, "suppressed": 0, "failed": 0, "undeliverable": 0}
    assert len(sender.calls) == 1


async def test_a_failing_sweep_never_stops_the_drain(monkeypatch: pytest.MonkeyPatch) -> None:
    c = get_container()
    await _seed_push("order_created:")
    (push,) = await c.ingest.claim_queued_outbound()
    await c.ingest.mark_outbound_sent(push.id, "wamid.push")
    await c.ingest.set_address_due(GID, datetime.now(UTC) - timedelta(minutes=1))
    # Per-row failures are now contained inside the sweep itself; a sweep that fails as a whole
    # (here: the due-row read) must still never stop the drain.

    async def boom(now: datetime, limit: int = 25) -> list[object]:
        raise RuntimeError("boom")

    monkeypatch.setattr(c.ingest, "find_due_address_prompts", boom)
    # A separate ready row proves the drain still sends after the sweep blew up.
    await c.ingest.enqueue_outbound(
        OutboundDraft(
            dedupe_key="order_reminder:gid://shopify/Order/2",
            kind="order_reminder",
            phone_e164=PHONE,
            payload_json=json.dumps(
                {"template": "v2_cod", "language": "en", "body_params": {"customer_name": "A"}}
            ),
        )
    )
    sender = _install_sender(monkeypatch)

    result = await run_outbox_drain(c)

    assert result == {"drained": 1, "sent": 1, "suppressed": 0, "failed": 0, "undeliverable": 0}
    assert len(sender.calls) == 1
