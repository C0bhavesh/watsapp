"""Inline-timeout resend for shipped/delivered notifications (chat quality spec 2026-12-09)."""

import asyncio
import json

import httpx
import pytest

from app.admin.controls import AdminControls, save_controls
from app.channels.whatsapp_sender import SendResult, WhatsAppSendError
from app.deps import get_container, reset_container
from app.jobs.outbox_drain import (
    OUTCOME_FAILED,
    OUTCOME_RETRY,
    run_outbox_drain,
    send_inline_outbound,
)
from app.shopify.models import Fulfillment, Order
from app.store.base import OutboundDraft

PHONE = "+919664290413"
OWNER = "+919925491610"
ORDER = "gid://shopify/Order/77"
FGID = "gid://shopify/Fulfillment/77"
PAYLOAD = json.dumps(
    {
        "template": "order_shipped",
        "language": "en",
        "body_params": ["Suman", "tavas3733", "Delhivery", "https://t.example/AWB1"],
    }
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
    await save_controls(c.config, AdminControls(send_mode="live", owner_alert_number=OWNER))
    yield
    reset_container()


@pytest.fixture
def alerts(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    seen: list[tuple[str, str]] = []

    async def fake_ops_alert(http, cfg, to, text, timeout=10.0) -> SendResult:
        seen.append((to, text))
        return SendResult(ok=True, status_code=200, wamid="wamid.ops", error=None)

    monkeypatch.setattr("app.jobs.outbox_drain.send_ops_alert", fake_ops_alert)
    return seen


def _sender(monkeypatch: pytest.MonkeyPatch, outcomes: list[object]) -> list[str]:
    calls: list[str] = []

    async def fake_send_template(
        http,
        cfg,
        to,
        template_name,
        language,
        body_params,
        button_payloads=(),
        header_image_url=None,
        timeout=20.0,
    ):
        calls.append(template_name)
        outcome = outcomes.pop(0)
        if outcome == "hang":
            await asyncio.sleep(10.0)
        if isinstance(outcome, Exception):
            raise outcome
        return SendResult(ok=True, status_code=200, wamid="wamid.ok", error=None)

    monkeypatch.setattr("app.jobs.outbox_drain.send_template", fake_send_template)
    return calls


def _timeout_error() -> WhatsAppSendError:
    err = WhatsAppSendError("read timeout")
    err.__cause__ = httpx.ReadTimeout("slow")
    return err


def _connect_timeout_error() -> WhatsAppSendError:
    # ConnectTimeout is an httpx.TimeoutException subclass, but the connection never opened, so
    # whatsapp_sender marks it connect_phase=True: nothing reached Meta, a resend is safe.
    err = WhatsAppSendError("connect timeout", connect_phase=True)
    err.__cause__ = httpx.ConnectTimeout("slow connect")
    return err


def _pool_timeout_error() -> WhatsAppSendError:
    # PoolTimeout is also a TimeoutException subclass with connect_phase=True (no connection was
    # ever acquired from the pool) -- again nothing reached Meta.
    err = WhatsAppSendError("pool timeout", connect_phase=True)
    err.__cause__ = httpx.PoolTimeout("no connection")
    return err


async def _mirror(status: str | None = None, cancelled: bool = False) -> None:
    store = get_container().ingest
    await store.upsert_order_mirror(
        Order(
            gid=ORDER,
            name="tavas3733",
            email=None,
            phone=PHONE,
            shipping_phone=None,
            billing_phone=None,
            financial_status="PENDING",
            fulfillment_status="FULFILLED",
            cancelled_at="2026-12-09T00:00:00Z" if cancelled else None,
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
    if status is not None:
        await store.set_fulfillment_shipment_status(FGID, status)


async def _queue(kind: str = "fulfillment_shipped") -> int:
    row_id = await get_container().ingest.enqueue_outbound(
        OutboundDraft(
            dedupe_key=f"{kind}:{FGID}",
            kind=kind,
            phone_e164=PHONE,
            payload_json=PAYLOAD,
        )
    )
    assert row_id is not None
    return row_id


def _meta(row_id: int):  # noqa: ANN202 - test helper over the in-memory row
    meta = get_container().ingest._meta_by_id(row_id)  # type: ignore[attr-defined]
    assert meta is not None
    return meta


@pytest.mark.parametrize("kind", ["fulfillment_shipped", "fulfillment_delivered"])
async def test_inline_timeout_requeues_shipped_and_delivered_once(
    monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    _sender(monkeypatch, ["hang"])
    row_id = await _queue(kind)
    assert await send_inline_outbound(get_container(), row_id, timeout=0.2) == OUTCOME_RETRY
    meta = _meta(row_id)
    assert (meta.state, meta.retry_count) == ("queued", 1)


async def test_inline_error_that_is_not_a_timeout_stays_terminal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _sender(monkeypatch, [RuntimeError("boom")])
    row_id = await _queue()
    assert await send_inline_outbound(get_container(), row_id, timeout=0.5) == OUTCOME_FAILED
    meta = _meta(row_id)
    assert (meta.state, meta.last_error_code, meta.retry_count) == ("failed", "inline_error", 0)


async def test_drain_resends_the_requeued_row(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _sender(monkeypatch, ["hang", "ok"])
    await _mirror("in_transit")
    row_id = await _queue()
    await send_inline_outbound(get_container(), row_id, timeout=0.2)
    summary = await run_outbox_drain(get_container())
    assert summary["sent"] == 1
    assert calls == ["order_shipped", "order_shipped"]
    assert _meta(row_id).state == "sent"


@pytest.mark.parametrize(
    ("status", "cancelled"), [("delivered", False), ("rto", False), (None, True)]
)
async def test_stale_resend_is_suppressed_not_sent(
    monkeypatch: pytest.MonkeyPatch, status: str | None, cancelled: bool
) -> None:
    calls = _sender(monkeypatch, ["hang"])
    await _mirror(status, cancelled)
    row_id = await _queue()
    await send_inline_outbound(get_container(), row_id, timeout=0.2)
    summary = await run_outbox_drain(get_container())
    assert summary["suppressed"] == 1
    assert calls == ["order_shipped"]  # only the original inline attempt
    meta = _meta(row_id)
    assert (meta.state, meta.last_error_code) == ("suppressed", "stale")


async def test_second_timeout_is_terminal_with_one_owner_alert(
    monkeypatch: pytest.MonkeyPatch, alerts: list[tuple[str, str]]
) -> None:
    calls = _sender(monkeypatch, ["hang", _timeout_error()])
    row_id = await _queue()
    await send_inline_outbound(get_container(), row_id, timeout=0.2)
    summary = await run_outbox_drain(get_container())
    assert summary["failed"] == 1
    meta = _meta(row_id)
    assert (meta.state, meta.last_error_code) == ("failed", "resend_timeout")
    assert len(alerts) == 1 and alerts[0][0] == OWNER and PHONE in alerts[0][1]
    assert len(calls) == 2
    assert (await run_outbox_drain(get_container()))["drained"] == 0  # never tried again


async def test_resend_connect_error_is_retried_without_an_alert(
    monkeypatch: pytest.MonkeyPatch, alerts: list[tuple[str, str]]
) -> None:
    connect = WhatsAppSendError("connect failed", connect_phase=True)
    connect.__cause__ = httpx.ConnectError("refused")
    _sender(monkeypatch, ["hang", connect])
    row_id = await _queue()
    await send_inline_outbound(get_container(), row_id, timeout=0.2)
    await run_outbox_drain(get_container())
    assert _meta(row_id).state == "queued"
    assert alerts == []


@pytest.mark.parametrize("make_exc", [_connect_timeout_error, _pool_timeout_error])
async def test_resend_connect_phase_timeout_is_retried_without_an_alert(
    monkeypatch: pytest.MonkeyPatch, alerts: list[tuple[str, str]], make_exc
) -> None:
    # ConnectTimeout / PoolTimeout ARE TimeoutException subclasses, so the old resend-timeout arm
    # (is_resend AND cause is a TimeoutException) wrongly took them terminal 'resend_timeout' and
    # paged the owner. They are connect_phase (nothing reached Meta), so a resend must be retried
    # silently -- the connect-phase arm now wins.
    _sender(monkeypatch, ["hang", make_exc()])
    row_id = await _queue()
    await send_inline_outbound(get_container(), row_id, timeout=0.2)
    await run_outbox_drain(get_container())
    meta = _meta(row_id)
    assert (meta.state, meta.last_error_code) == ("queued", "transport_error")
    assert alerts == []


async def test_resend_read_timeout_is_still_terminal_with_one_alert(
    monkeypatch: pytest.MonkeyPatch, alerts: list[tuple[str, str]]
) -> None:
    # A ReadTimeout on a resend is AMBIGUOUS (the request may have reached Meta) and NOT
    # connect_phase, so it must stay terminal 'resend_timeout' with exactly one owner alert.
    _sender(monkeypatch, ["hang", _timeout_error()])
    row_id = await _queue()
    await send_inline_outbound(get_container(), row_id, timeout=0.2)
    await run_outbox_drain(get_container())
    meta = _meta(row_id)
    assert (meta.state, meta.last_error_code) == ("failed", "resend_timeout")
    assert len(alerts) == 1 and alerts[0][0] == OWNER


async def test_stale_check_store_error_requeues_with_a_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _sender(monkeypatch, ["hang"])
    row_id = await _queue()
    await send_inline_outbound(get_container(), row_id, timeout=0.2)

    async def broken(fulfillment_gid: str) -> None:
        raise RuntimeError("db down")

    monkeypatch.setattr(get_container().ingest, "get_fulfillment_notify_state", broken)
    await run_outbox_drain(get_container())
    meta = _meta(row_id)
    assert (meta.state, meta.last_error_code, meta.attempts) == ("queued", "stale_check_error", 1)
