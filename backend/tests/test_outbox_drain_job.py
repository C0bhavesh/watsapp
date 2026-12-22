"""Outbox drain job: send_mode kill switch, per-mode send/suppress, Meta code taxonomy."""

import asyncio
import json
import logging

import pytest

from app.admin.controls import AdminControls, save_controls
from app.channels.whatsapp_sender import SendResult, WhatsAppSendError
from app.deps import get_container, reset_container
from app.jobs.outbox_drain import parse_payload, run_outbox_drain
from app.store.base import MappingUpsert, OutboundDraft

PHONE = "+919664290413"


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
    yield
    reset_container()


class FakeSender:
    """Records send_template calls; returns scripted results (or raises) one per call."""

    def __init__(self, results: list[object] | object) -> None:
        self.calls: list[dict[str, object]] = []
        self._results = results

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
                # Stored AS-IS (not coerced to dict): body_params is either a named dict
                # (cod_confirmation/prepaid_order) or a positional list (order_shipped/
                # order_delivered), matching send_template's own dual-mode support.
                "body_params": body_params,
                "button_payloads": list(button_payloads),
                "header_image_url": header_image_url,
                "url_button_suffix": url_button_suffix,
                "timeout": timeout,
            }
        )
        result = self._results.pop(0) if isinstance(self._results, list) else self._results
        if isinstance(result, Exception):
            raise result
        assert isinstance(result, SendResult)
        return result


async def _seed_row(
    gid: str,
    phone: str = PHONE,
    payload: dict[str, object] | None = None,
    dedupe_key: str | None = None,
    is_cod: bool = True,
) -> int | None:
    c = get_container()
    payload = payload or {
        "template": "cod_confirmation",
        "language": "en",
        "body_params": {
            "customer_name": "Suman",
            "order_id": "tavas3733",
            "product_name": "Blue Kurti",
            "product_color": "Blue",
            "product_size": "M",
            "product_amount": "949",
        },
        "image_url": "https://cdn.shopify.com/s/files/1/x.jpg",
        "buttons": [f"order:confirm:{gid}", f"order:cancel:{gid}"],
    }
    mapping = MappingUpsert(
        order_gid=gid,
        order_name="tavas3733",
        order_number_int=3733,
        phone_e164=phone,
        customer_name="Suman",
        email=None,
        language="hi",
        financial_status_at_create="PENDING",
        is_cod=is_cod,
    )
    draft = OutboundDraft(
        dedupe_key=dedupe_key or f"order_created:{gid}",
        kind="order_confirmation",
        phone_e164=phone,
        payload_json=json.dumps(payload),
    )
    result = await c.ingest.ingest_order_created(f"wh-{gid}", "orders/create", mapping, draft)
    return result.outbound_id


def _install_sender(monkeypatch: pytest.MonkeyPatch, sender: FakeSender) -> None:
    monkeypatch.setattr("app.jobs.outbox_drain.send_template", sender)


async def test_positional_body_params_send_without_parameter_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.admin.controls import load_controls
    from app.channels.whatsapp_config import load_whatsapp_config
    from app.jobs.outbox_drain import send_one_outbound

    c = get_container()
    await save_controls(c.config, AdminControls(send_mode="live"))
    gid = "gid://shopify/Fulfillment/1"
    await _seed_row(
        gid,
        payload={
            "template": "order_shipped",
            "language": "en",
            "body_params": ["Bhavesh", "tavas4119", "Delhivery", "https://track/AWB1"],
        },
        dedupe_key=f"fulfillment_shipped:{gid}",
    )
    sender = FakeSender(SendResult(ok=True, status_code=200, wamid="w", error=None))
    _install_sender(monkeypatch, sender)
    controls = await load_controls(c.config)
    cfg = await load_whatsapp_config(c.config)
    assert cfg is not None
    (row,) = await c.ingest.claim_queued_outbound()

    outcome = await send_one_outbound(c, cfg, controls, row)

    assert outcome == "sent"
    assert sender.calls[0]["body_params"] == [
        "Bhavesh",
        "tavas4119",
        "Delhivery",
        "https://track/AWB1",
    ]
    assert sender.calls[0]["button_payloads"] == []


async def test_row_without_buttons_field_sends_no_buttons(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.admin.controls import load_controls
    from app.channels.whatsapp_config import load_whatsapp_config
    from app.jobs.outbox_drain import send_one_outbound

    c = get_container()
    await save_controls(c.config, AdminControls(send_mode="live"))
    gid = "gid://shopify/Fulfillment/2"
    await _seed_row(
        gid,
        payload={
            "template": "order_delivered",
            "language": "en",
            "body_params": ["Bhavesh", "tavas4120"],
        },
        dedupe_key=f"fulfillment_delivered:{gid}",
    )
    sender = FakeSender(SendResult(ok=True, status_code=200, wamid="w", error=None))
    _install_sender(monkeypatch, sender)
    controls = await load_controls(c.config)
    cfg = await load_whatsapp_config(c.config)
    assert cfg is not None
    (row,) = await c.ingest.claim_queued_outbound()

    outcome = await send_one_outbound(c, cfg, controls, row)

    assert outcome == "sent"
    assert sender.calls[0]["button_payloads"] == []
    # A fulfillment notification's success must NOT advance order_mappings.status -- it has nothing
    # to do with the confirm/cancel state machine (unlike order_created:/order_reminder: rows). The
    # _seed_row helper always writes a "pending" mapping row for the gid, so the proof is that the
    # send leaves it "pending" (never "template_sent"), not that the row is absent.
    mappings = {m.order_gid: m for m in await c.ingest.recent_mappings(10)}
    assert mappings[gid].status == "pending"


async def test_cod_confirmation_buttons_now_come_from_the_payload_not_a_template_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Regression proof for the button-derivation change: cod_confirmation still gets buttons, but
    # now because payload.buttons carries them, not a `template == "cod_confirmation"` string check.
    from app.admin.controls import load_controls
    from app.channels.whatsapp_config import load_whatsapp_config
    from app.jobs.outbox_drain import send_one_outbound

    c = get_container()
    await save_controls(c.config, AdminControls(send_mode="live"))
    gid = "gid://shopify/Order/1"
    await _seed_row(
        gid,
        payload={
            "template": "cod_confirmation",
            "language": "en",
            "body_params": {"customer_name": "Suman", "order_id": "tavas1"},
            "buttons": [f"order:confirm:{gid}", f"order:cancel:{gid}"],
        },
    )
    sender = FakeSender(SendResult(ok=True, status_code=200, wamid="w", error=None))
    _install_sender(monkeypatch, sender)
    controls = await load_controls(c.config)
    cfg = await load_whatsapp_config(c.config)
    assert cfg is not None
    (row,) = await c.ingest.claim_queued_outbound()

    outcome = await send_one_outbound(c, cfg, controls, row)

    assert outcome == "sent"
    assert sender.calls[0]["button_payloads"] == [f"order:confirm:{gid}", f"order:cancel:{gid}"]


async def test_send_one_outbound_sends_and_transitions(monkeypatch: pytest.MonkeyPatch) -> None:
    # The shared per-row helper (reused by both run_outbox_drain and the orders/create self-invoke)
    # runs the full state machine for ONE claimed row and reports its outcome.
    from app.admin.controls import load_controls
    from app.channels.whatsapp_config import load_whatsapp_config
    from app.jobs.outbox_drain import send_one_outbound

    c = get_container()
    await save_controls(c.config, AdminControls(send_mode="live"))
    gid = "gid://shopify/Order/1"
    await _seed_row(gid)
    sender = FakeSender(SendResult(ok=True, status_code=200, wamid="wamid.1", error=None))
    _install_sender(monkeypatch, sender)

    controls = await load_controls(c.config)
    cfg = await load_whatsapp_config(c.config)
    assert cfg is not None
    (row,) = await c.ingest.claim_queued_outbound()

    outcome = await send_one_outbound(c, cfg, controls, row)

    assert outcome == "sent"
    assert sender.calls[0]["button_payloads"] == [f"order:confirm:{gid}", f"order:cancel:{gid}"]
    views = {v.dedupe_key: v for v in await c.ingest.recent_outbound(10)}
    assert views[f"order_created:{gid}"].state == "sent"
    mappings = {m.order_gid: m for m in await c.ingest.recent_mappings(10)}
    assert mappings[gid].status == "template_sent"


async def test_prepaid_order_row_sends_with_no_buttons(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.admin.controls import load_controls
    from app.channels.whatsapp_config import load_whatsapp_config
    from app.jobs.outbox_drain import send_one_outbound

    c = get_container()
    await save_controls(c.config, AdminControls(send_mode="live"))
    gid = "gid://shopify/Order/2"
    await _seed_row(
        gid,
        is_cod=False,
        payload={
            "template": "prepaid_order",
            "language": "en",
            "body_params": {
                "customer_name": "Suman",
                "order_id": "tavas3734",
                "product_name": "Blue Kurti",
                "product_color": "Blue",
                "product_size": "M",
                "product_amount": "949",
            },
            # No "buttons" key at all -- prepaid_order has no Confirm/Cancel component on the WABA.
        },
    )
    sender = FakeSender(SendResult(ok=True, status_code=200, wamid="wamid.2", error=None))
    _install_sender(monkeypatch, sender)

    controls = await load_controls(c.config)
    cfg = await load_whatsapp_config(c.config)
    assert cfg is not None
    (row,) = await c.ingest.claim_queued_outbound()

    outcome = await send_one_outbound(c, cfg, controls, row)

    assert outcome == "sent"
    assert sender.calls[0]["template"] == "prepaid_order"
    assert sender.calls[0]["button_payloads"] == []
    # B1: a prepaid order's template is button-less, so no Confirm/Cancel tap will ever arrive --
    # the mapping is marked 'confirmed' straight away rather than left at 'template_sent'.
    mappings = {m.order_gid: m for m in await c.ingest.recent_mappings(10)}
    assert mappings[gid].status == "confirmed"


async def test_mark_sent_leaves_template_sent_when_is_cod_is_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Fix 6: when the mapping's is_cod is unknown (None -- no mapping row / legacy), _mark_sent
    # treats the order as NOT-known-prepaid and leaves it at 'template_sent' (only an explicit
    # is_cod False marks 'confirmed'). Fail safe: never auto-confirm an order unproven prepaid.
    from app.jobs.outbox_drain import _mark_sent

    c = get_container()
    gid = "gid://shopify/Order/unknowncod"
    await _seed_row(gid)
    (row,) = await c.ingest.claim_queued_outbound()

    async def unknown(_gid: str) -> None:
        return None

    monkeypatch.setattr(c.ingest, "get_mapping_is_cod", unknown)
    await _mark_sent(c, row, gid, "wamid.x")

    mappings = {m.order_gid: m for m in await c.ingest.recent_mappings(10)}
    assert mappings[gid].status == "template_sent"


async def test_mark_sent_never_overwrites_an_already_answered_status() -> None:
    # Fix 4: the post-send status write is the CONDITIONAL advance (allowed only from
    # pending/template_sent), so a Confirm/Cancel tap that lands between a reminder's status check
    # and _mark_sent can never be clobbered back. Here a COD order already 'confirmed' stays so.
    from app.jobs.outbox_drain import _mark_sent

    c = get_container()
    gid = "gid://shopify/Order/answered"
    await _seed_row(gid)  # COD (is_cod=True) -> _mark_sent would otherwise write 'template_sent'
    (row,) = await c.ingest.claim_queued_outbound()
    await c.ingest.set_mapping_status(gid, "confirmed")

    await _mark_sent(c, row, gid, "wamid.y")

    mappings = {m.order_gid: m for m in await c.ingest.recent_mappings(10)}
    assert mappings[gid].status == "confirmed"


async def test_reminder_row_retries_when_the_status_check_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # C2 safety: if the order_reminder: status re-check raises (store error), the row is retried
    # (bumped), never sent and never suppressed -- a transient read error must not drop a reminder.
    from app.admin.controls import load_controls
    from app.channels.whatsapp_config import load_whatsapp_config
    from app.jobs.outbox_drain import send_one_outbound

    c = get_container()
    await save_controls(c.config, AdminControls(send_mode="live"))
    gid = "gid://shopify/Order/reminder-stale"
    await _seed_row(gid, dedupe_key=f"order_reminder:{gid}")
    sender = FakeSender(SendResult(ok=True, status_code=200, wamid="never", error=None))
    _install_sender(monkeypatch, sender)

    async def boom(_gid: str) -> None:
        raise RuntimeError("db down")

    monkeypatch.setattr(c.ingest, "get_mapping_status", boom)
    controls = await load_controls(c.config)
    cfg = await load_whatsapp_config(c.config)
    assert cfg is not None
    (row,) = await c.ingest.claim_queued_outbound()

    outcome = await send_one_outbound(c, cfg, controls, row)

    assert outcome == "retry"
    assert sender.calls == []


async def test_send_one_outbound_default_timeout_is_the_send_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The cron-drain path passes NO timeout, so send_template's own 20s default applies — a cron
    # invocation has no <5s ack constraint. This pins that the added optional `timeout` param does
    # not alter the default (cron) behaviour when omitted.
    from app.admin.controls import load_controls
    from app.channels.whatsapp_config import load_whatsapp_config
    from app.jobs.outbox_drain import send_one_outbound

    c = get_container()
    await save_controls(c.config, AdminControls(send_mode="live"))
    await _seed_row("gid://shopify/Order/1")
    sender = FakeSender(SendResult(ok=True, status_code=200, wamid="w", error=None))
    _install_sender(monkeypatch, sender)
    controls = await load_controls(c.config)
    cfg = await load_whatsapp_config(c.config)
    assert cfg is not None
    (row,) = await c.ingest.claim_queued_outbound()

    await send_one_outbound(c, cfg, controls, row)

    assert sender.calls[0]["timeout"] == 20.0


async def test_send_one_outbound_inline_uses_a_short_distinct_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The inline path (send_inline_outbound) passes the SHORT _INLINE_SEND_TIMEOUT_SECONDS so the
    # Shopify webhook it runs inside stays under the <5s ack budget — distinct from the cron 20s.
    from app.admin.controls import load_controls
    from app.channels.whatsapp_config import load_whatsapp_config
    from app.jobs.outbox_drain import _INLINE_SEND_TIMEOUT_SECONDS, send_one_outbound

    c = get_container()
    await save_controls(c.config, AdminControls(send_mode="live"))
    await _seed_row("gid://shopify/Order/1")
    sender = FakeSender(SendResult(ok=True, status_code=200, wamid="w", error=None))
    _install_sender(monkeypatch, sender)
    controls = await load_controls(c.config)
    cfg = await load_whatsapp_config(c.config)
    assert cfg is not None
    (row,) = await c.ingest.claim_queued_outbound()

    await send_one_outbound(c, cfg, controls, row, timeout=_INLINE_SEND_TIMEOUT_SECONDS)

    assert sender.calls[0]["timeout"] == _INLINE_SEND_TIMEOUT_SECONDS
    assert _INLINE_SEND_TIMEOUT_SECONDS < 20.0  # genuinely shorter than the cron default


async def test_send_inline_outbound_accepts_a_timeout_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Fulfillment notifications (Task 3) pass a SMALLER timeout BUDGET than the order-confirmation
    # inline send's default. ``timeout`` here is the OVERALL (wait_for) budget; the httpx per-op
    # timeout handed to the sender must be STRICTLY smaller than it, so a slow Meta response
    # surfaces as a typed send error before the wait_for backstop fires.
    from app.jobs.outbox_drain import send_inline_outbound

    c = get_container()
    await save_controls(c.config, AdminControls(send_mode="live"))
    gid = "gid://shopify/Order/1"
    # send_inline_outbound claims the row by id itself, so hand it the just-queued row's id
    # directly (do NOT pre-claim via claim_queued_outbound, which would leave nothing to claim).
    outbound_id = await _seed_row(gid)
    sender = FakeSender(SendResult(ok=True, status_code=200, wamid="w", error=None))
    _install_sender(monkeypatch, sender)

    outcome = await send_inline_outbound(c, outbound_id, timeout=1.5)

    assert outcome == "sent"
    http_timeout = sender.calls[0]["timeout"]
    assert isinstance(http_timeout, float)
    assert 0.0 < http_timeout < 1.5


def _install_sender_fn(monkeypatch: pytest.MonkeyPatch, fn: object) -> None:
    monkeypatch.setattr("app.jobs.outbox_drain.send_template", fn)


async def test_inline_hang_past_budget_marks_failed_not_processing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The core regression: a send that hangs past the overall budget must leave the row TERMINAL
    # ('failed'/'inline_timeout'), never stranded 'processing', and never auto-requeued ('queued') —
    # Meta may already have accepted it, so a backstop resend would duplicate.
    from app.jobs.outbox_drain import OUTCOME_FAILED, send_inline_outbound

    c = get_container()
    await save_controls(c.config, AdminControls(send_mode="live"))
    outbound_id = await _seed_row("gid://shopify/Order/1")
    assert outbound_id is not None

    async def _hang(*args: object, **kwargs: object) -> SendResult:
        await asyncio.sleep(10.0)
        return SendResult(ok=True, status_code=200, wamid="w", error=None)

    _install_sender_fn(monkeypatch, _hang)

    outcome = await send_inline_outbound(c, outbound_id, timeout=0.3)

    assert outcome == OUTCOME_FAILED
    meta = c.ingest._meta_by_id(outbound_id)
    assert meta is not None
    assert meta.state == "failed"
    assert meta.last_error_code == "inline_timeout"
    assert meta.state != "processing"
    assert meta.state != "queued"  # NEVER auto-requeued on timeout


async def test_inline_exception_after_claim_marks_failed_inline_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Any non-timeout exception raised after the claim must also land the row terminal
    # 'failed'/'inline_error' — not 'processing', not requeued.
    from app.jobs.outbox_drain import OUTCOME_FAILED, send_inline_outbound

    c = get_container()
    await save_controls(c.config, AdminControls(send_mode="live"))
    outbound_id = await _seed_row("gid://shopify/Order/1")
    assert outbound_id is not None

    async def _boom(*args: object, **kwargs: object) -> SendResult:
        raise ValueError("unexpected")

    _install_sender_fn(monkeypatch, _boom)

    outcome = await send_inline_outbound(c, outbound_id, timeout=3.0)

    assert outcome == OUTCOME_FAILED
    meta = c.ingest._meta_by_id(outbound_id)
    assert meta is not None
    assert meta.state == "failed"
    assert meta.last_error_code == "inline_error"


async def test_inline_meta_accepted_but_slow_db_write_still_sent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Meta accepted (the HTTP send returned ok), but the terminal DB write is slow and overruns the
    # budget. Because wait_for now bounds ONLY the HTTP send and the terminal write is shielded and
    # runs OUTSIDE it, the row must still end 'sent' WITH its wamid — never cut mid-write and left
    # 'processing'.
    from app.jobs.outbox_drain import OUTCOME_SENT, send_inline_outbound

    c = get_container()
    await save_controls(c.config, AdminControls(send_mode="live"))
    outbound_id = await _seed_row("gid://shopify/Order/1")
    assert outbound_id is not None

    async def _fast_ok(*args: object, **kwargs: object) -> SendResult:
        await asyncio.sleep(0.02)
        return SendResult(ok=True, status_code=200, wamid="wamid.sent", error=None)

    _install_sender_fn(monkeypatch, _fast_ok)

    orig_mark = c.ingest.mark_outbound_sent

    async def _slow_mark(id: int, wamid: str | None) -> None:
        await asyncio.sleep(0.4)  # longer than the 0.3 budget -> would be cut if inside wait_for
        await orig_mark(id, wamid)

    monkeypatch.setattr(c.ingest, "mark_outbound_sent", _slow_mark)

    outcome = await send_inline_outbound(c, outbound_id, timeout=0.3)

    assert outcome == OUTCOME_SENT
    meta = c.ingest._meta_by_id(outbound_id)
    assert meta is not None
    assert meta.state == "sent"
    assert meta.template_wamid == "wamid.sent"


async def test_inline_cancelled_after_claim_marks_failed_and_reraises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # If the surrounding request task is cancelled after the claim (client disconnect / platform
    # reclaim), the inline send must do a shielded best-effort terminal 'failed'/'inline_error'
    # write and then RE-RAISE the CancelledError (never swallow cancellation).
    from app.jobs.outbox_drain import send_inline_outbound

    c = get_container()
    await save_controls(c.config, AdminControls(send_mode="live"))
    outbound_id = await _seed_row("gid://shopify/Order/1")
    assert outbound_id is not None

    started = asyncio.Event()

    async def _hang(*args: object, **kwargs: object) -> SendResult:
        started.set()
        await asyncio.sleep(10.0)
        return SendResult(ok=True, status_code=200, wamid="w", error=None)

    _install_sender_fn(monkeypatch, _hang)

    task = asyncio.create_task(send_inline_outbound(c, outbound_id, timeout=5.0))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    meta = c.ingest._meta_by_id(outbound_id)
    assert meta is not None
    assert meta.state == "failed"
    assert meta.last_error_code == "inline_error"


async def test_inline_genuine_meta_error_still_bumps_queued(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A GENUINE Meta error RESPONSE (a 5xx, not a timeout/exception) is not an ambiguous-acceptance
    # case: Meta explicitly did NOT accept it. The existing bump branch stays intact even on the
    # inline path -> the row goes back to 'queued' for the backstop drain, NOT terminal 'failed'.
    from app.jobs.outbox_drain import OUTCOME_RETRY, send_inline_outbound

    c = get_container()
    await save_controls(c.config, AdminControls(send_mode="live"))
    outbound_id = await _seed_row("gid://shopify/Order/1")
    assert outbound_id is not None
    sender = FakeSender(SendResult(ok=False, status_code=500, wamid=None, error="code=500"))
    _install_sender(monkeypatch, sender)

    outcome = await send_inline_outbound(c, outbound_id, timeout=3.0)

    assert outcome == OUTCOME_RETRY
    meta = c.ingest._meta_by_id(outbound_id)
    assert meta is not None
    assert meta.state == "queued"
    assert meta.attempts == 1


async def test_send_mode_off_short_circuits(monkeypatch: pytest.MonkeyPatch) -> None:
    c = get_container()
    await _seed_row("gid://shopify/Order/1")
    sender = FakeSender(SendResult(ok=True, status_code=200, wamid="w", error=None))
    _install_sender(monkeypatch, sender)
    result = await run_outbox_drain(c)  # default controls -> send_mode "off"
    assert result == {"drained": 0, "sent": 0, "suppressed": 0, "reason": "send_mode off"}
    assert sender.calls == []


async def test_not_configured_returns_error(monkeypatch: pytest.MonkeyPatch) -> None:
    c = get_container()
    await save_controls(c.config, AdminControls(send_mode="live"))
    # Wipe one required whatsapp key so load_whatsapp_config returns None.
    await c.config.set_plain("whatsapp:phone_number_id", "")
    sender = FakeSender(SendResult(ok=True, status_code=200, wamid="w", error=None))
    _install_sender(monkeypatch, sender)
    result = await run_outbox_drain(c)
    assert result == {"drained": 0, "error": "whatsapp not configured"}
    assert sender.calls == []


async def test_live_sends_marks_sent_and_status(monkeypatch: pytest.MonkeyPatch) -> None:
    c = get_container()
    await save_controls(c.config, AdminControls(send_mode="live"))
    gid = "gid://shopify/Order/1"
    await _seed_row(gid)
    sender = FakeSender(SendResult(ok=True, status_code=200, wamid="wamid.1", error=None))
    _install_sender(monkeypatch, sender)

    result = await run_outbox_drain(c)

    assert result == {"drained": 1, "sent": 1, "suppressed": 0, "failed": 0, "undeliverable": 0}
    call = sender.calls[0]
    assert call["to"] == PHONE
    assert call["template"] == "cod_confirmation"
    assert call["language"] == "en"
    assert call["body_params"] == {
        "customer_name": "Suman",
        "order_id": "tavas3733",
        "product_name": "Blue Kurti",
        "product_color": "Blue",
        "product_size": "M",
        "product_amount": "949",
    }
    assert call["header_image_url"] == "https://cdn.shopify.com/s/files/1/x.jpg"
    assert call["button_payloads"] == [f"order:confirm:{gid}", f"order:cancel:{gid}"]
    views = {v.dedupe_key: v for v in await c.ingest.recent_outbound(10)}
    assert views[f"order_created:{gid}"].state == "sent"
    mappings = {m.order_gid: m for m in await c.ingest.recent_mappings(10)}
    assert mappings[gid].status == "template_sent"
    assert not await c.ingest.claim_queued_outbound()


async def test_payload_without_image_url_sends_no_header(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Q19a graceful degradation: when the ingest-time image fetch failed, no image_url is stored,
    # so the send goes out with header_image_url=None (no header) rather than being blocked.
    c = get_container()
    await save_controls(c.config, AdminControls(send_mode="live"))
    gid = "gid://shopify/Order/9"
    await _seed_row(
        gid,
        payload={
            "template": "cod_confirmation",
            "language": "en",
            "body_params": {
                "customer_name": "A",
                "order_id": "tavas1",
                "product_name": "P",
                "product_color": "C",
                "product_size": "S",
                "product_amount": "10",
            },
        },
    )
    sender = FakeSender(SendResult(ok=True, status_code=200, wamid="w", error=None))
    _install_sender(monkeypatch, sender)

    result = await run_outbox_drain(c)

    assert result["sent"] == 1
    assert sender.calls[0]["header_image_url"] is None


async def test_non_https_image_url_is_dropped(monkeypatch: pytest.MonkeyPatch) -> None:
    # Meta rejects a non-https image link; a stored non-https value must degrade to no header,
    # never be forwarded (defence-in-depth alongside the client's own https check).
    c = get_container()
    await save_controls(c.config, AdminControls(send_mode="live"))
    gid = "gid://shopify/Order/8"
    await _seed_row(
        gid,
        payload={
            "template": "cod_confirmation",
            "language": "en",
            "body_params": {
                "customer_name": "A",
                "order_id": "tavas1",
                "product_name": "P",
                "product_color": "C",
                "product_size": "S",
                "product_amount": "10",
            },
            "image_url": "http://insecure/x.jpg",
        },
    )
    sender = FakeSender(SendResult(ok=True, status_code=200, wamid="w", error=None))
    _install_sender(monkeypatch, sender)

    await run_outbox_drain(c)

    assert sender.calls[0]["header_image_url"] is None


async def test_legacy_old_shape_payload_is_undeliverable(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # A row queued under the OLD template shape (order_confirmation_cod / order_name / amount, no
    # named product fields) can no longer render the new template -> terminal undeliverable rather
    # than an infinite retry (the old template no longer exists on the WABA regardless).
    c = get_container()
    await save_controls(c.config, AdminControls(send_mode="live"))
    gid = "gid://shopify/Order/7"
    await _seed_row(
        gid,
        payload={
            "template": "order_confirmation_cod",
            "language": "hi",
            "customer_name": "Suman",
            "order_name": "tavas3733",
            "amount": "949",
        },
    )
    sender = FakeSender([])
    _install_sender(monkeypatch, sender)

    caplog.set_level(logging.WARNING, logger="app.jobs.outbox_drain")
    result = await run_outbox_drain(c)

    assert result["undeliverable"] == 1
    assert sender.calls == []
    views = {v.dedupe_key: v for v in await c.ingest.recent_outbound(10)}
    assert views[f"order_created:{gid}"].state == "undeliverable"
    # Observability: a bad/legacy payload marked undeliverable is logged (row id only, no PII) so a
    # post-deploy undeliverable spike is grep-able in Vercel logs.
    undeliverable_logs = [
        r
        for r in caplog.records
        if "undeliverable" in r.getMessage() and "payload" in r.getMessage()
    ]
    assert len(undeliverable_logs) == 1


async def test_empty_dict_body_params_is_undeliverable(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # parse_payload's empty-dict branch: a NAMED body_params of {} carries no placeholder values,
    # so the template can never render -> terminal undeliverable, never sent. This gates the
    # follow-up payload writer: an accidental drop of the `if not raw_body_params` empty-check would
    # let an empty dict through, and this test would catch it.
    c = get_container()
    await save_controls(c.config, AdminControls(send_mode="live"))
    gid = "gid://shopify/Order/71"
    await _seed_row(
        gid,
        payload={
            "template": "cod_confirmation",
            "language": "en",
            "body_params": {},
        },
    )
    sender = FakeSender([])
    _install_sender(monkeypatch, sender)

    caplog.set_level(logging.WARNING, logger="app.jobs.outbox_drain")
    result = await run_outbox_drain(c)

    assert result["undeliverable"] == 1
    assert sender.calls == []
    views = {v.dedupe_key: v for v in await c.ingest.recent_outbound(10)}
    assert views[f"order_created:{gid}"].state == "undeliverable"
    undeliverable_logs = [
        r
        for r in caplog.records
        if "undeliverable" in r.getMessage() and "payload" in r.getMessage()
    ]
    assert len(undeliverable_logs) == 1


async def test_empty_list_body_params_is_undeliverable(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # parse_payload's empty-list branch: a POSITIONAL body_params of [] carries no {{n}} values,
    # so the template can never render -> terminal undeliverable, never sent. Distinct code path
    # from the empty-dict case above (list `if not raw_body_params`, not the dict one).
    c = get_container()
    await save_controls(c.config, AdminControls(send_mode="live"))
    gid = "gid://shopify/Order/72"
    await _seed_row(
        gid,
        payload={
            "template": "order_shipped",
            "language": "en",
            "body_params": [],
        },
    )
    sender = FakeSender([])
    _install_sender(monkeypatch, sender)

    caplog.set_level(logging.WARNING, logger="app.jobs.outbox_drain")
    result = await run_outbox_drain(c)

    assert result["undeliverable"] == 1
    assert sender.calls == []
    views = {v.dedupe_key: v for v in await c.ingest.recent_outbound(10)}
    assert views[f"order_created:{gid}"].state == "undeliverable"
    undeliverable_logs = [
        r
        for r in caplog.records
        if "undeliverable" in r.getMessage() and "payload" in r.getMessage()
    ]
    assert len(undeliverable_logs) == 1


async def test_dict_body_params_non_string_value_is_undeliverable(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # parse_payload's dict non-string-value branch: a NAMED body_params whose values are not all
    # strings ({"x": 1}) fails the `isinstance(v, str)` all(...) guard -> terminal undeliverable.
    # Meta placeholder values must be strings; an accidental drop of the isinstance guard would send
    # a malformed payload, and this test would catch it. Distinct path from the empty-dict case.
    c = get_container()
    await save_controls(c.config, AdminControls(send_mode="live"))
    gid = "gid://shopify/Order/73"
    await _seed_row(
        gid,
        payload={
            "template": "cod_confirmation",
            "language": "en",
            "body_params": {"x": 1},
        },
    )
    sender = FakeSender([])
    _install_sender(monkeypatch, sender)

    caplog.set_level(logging.WARNING, logger="app.jobs.outbox_drain")
    result = await run_outbox_drain(c)

    assert result["undeliverable"] == 1
    assert sender.calls == []
    views = {v.dedupe_key: v for v in await c.ingest.recent_outbound(10)}
    assert views[f"order_created:{gid}"].state == "undeliverable"
    undeliverable_logs = [
        r
        for r in caplog.records
        if "undeliverable" in r.getMessage() and "payload" in r.getMessage()
    ]
    assert len(undeliverable_logs) == 1


async def test_list_body_params_non_string_entry_is_undeliverable(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # parse_payload's list non-string-entry branch: a POSITIONAL body_params whose entries are not
    # all strings ([1, 2]) fails the `isinstance(v, str)` all(...) guard -> terminal undeliverable.
    # Distinct code path from the dict non-string-value case (list all(...), not the dict one).
    c = get_container()
    await save_controls(c.config, AdminControls(send_mode="live"))
    gid = "gid://shopify/Order/74"
    await _seed_row(
        gid,
        payload={
            "template": "order_shipped",
            "language": "en",
            "body_params": [1, 2],
        },
    )
    sender = FakeSender([])
    _install_sender(monkeypatch, sender)

    caplog.set_level(logging.WARNING, logger="app.jobs.outbox_drain")
    result = await run_outbox_drain(c)

    assert result["undeliverable"] == 1
    assert sender.calls == []
    views = {v.dedupe_key: v for v in await c.ingest.recent_outbound(10)}
    assert views[f"order_created:{gid}"].state == "undeliverable"
    undeliverable_logs = [
        r
        for r in caplog.records
        if "undeliverable" in r.getMessage() and "payload" in r.getMessage()
    ]
    assert len(undeliverable_logs) == 1


async def test_media_error_131052_retries_image_less(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Q19a: a Shopify/image hiccup must never block the confirmation. When Meta rejects the whole
    # send because the header image URL can't be fetched (131052 -- e.g. the merchant deleted the
    # product photo before a >=1h-later reminder replay), retry the SAME row immediately WITHOUT the
    # image rather than counting it as a failed attempt. The customer still gets the message.
    c = get_container()
    await save_controls(c.config, AdminControls(send_mode="live"))
    gid = "gid://shopify/Order/1"
    await _seed_row(gid)
    sender = FakeSender(
        [
            SendResult(ok=False, status_code=400, wamid=None, error="code=131052; message=media"),
            SendResult(ok=True, status_code=200, wamid="wamid.ok", error=None),
        ]
    )
    _install_sender(monkeypatch, sender)

    result = await run_outbox_drain(c)

    assert result["sent"] == 1
    assert result["failed"] == 0
    # First attempt carried the image; the retry stripped it (image-less send).
    assert sender.calls[0]["header_image_url"] == "https://cdn.shopify.com/s/files/1/x.jpg"
    assert sender.calls[1]["header_image_url"] is None
    views = {v.dedupe_key: v for v in await c.ingest.recent_outbound(10)}
    view = views[f"order_created:{gid}"]
    assert view.state == "sent"
    assert view.attempts == 0  # the media retry did NOT burn an attempt


async def test_media_error_131053_retries_image_less(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    c = get_container()
    await save_controls(c.config, AdminControls(send_mode="live"))
    gid = "gid://shopify/Order/2"
    await _seed_row(gid)
    sender = FakeSender(
        [
            SendResult(ok=False, status_code=400, wamid=None, error="code=131053; message=media"),
            SendResult(ok=True, status_code=200, wamid="wamid.ok", error=None),
        ]
    )
    _install_sender(monkeypatch, sender)

    result = await run_outbox_drain(c)

    assert result["sent"] == 1
    assert sender.calls[1]["header_image_url"] is None


def test_parse_payload_reads_v2_keys() -> None:
    p = parse_payload(
        json.dumps(
            {
                "template": "v2_dispatched",
                "language": "en",
                "body_params": {"customer_name": "Priya"},
                "body_params_hi": {"customer_name": "Priya"},
                "url_suffix": "AWB1",
                "fallback_image_url": "https://cdn.example/logo.png",
            }
        )
    )
    assert p is not None
    assert (p.url_suffix, p.fallback_image_url) == ("AWB1", "https://cdn.example/logo.png")
    assert p.body_params_hi == {"customer_name": "Priya"}


def test_parse_payload_drops_non_https_fallback() -> None:
    p = parse_payload(
        json.dumps(
            {
                "template": "v2_cod",
                "language": "en",
                "body_params": {"a": "b"},
                "fallback_image_url": "http://x/y.png",
            }
        )
    )
    assert p is not None and p.fallback_image_url is None


def test_parse_payload_v2_keys_default_none_and_bad_types_dropped() -> None:
    base = {"template": "t", "language": "en", "body_params": {"a": "b"}}
    p = parse_payload(json.dumps(base))
    assert p is not None
    assert (p.url_suffix, p.fallback_image_url, p.body_params_hi) == (None, None, None)
    bad = {**base, "url_suffix": 5, "body_params_hi": ["x"], "fallback_image_url": 3}
    p = parse_payload(json.dumps(bad))
    assert p is not None
    assert (p.url_suffix, p.fallback_image_url, p.body_params_hi) == (None, None, None)
    p = parse_payload(json.dumps({**base, "body_params_hi": {"a": 1}}))
    assert p is not None and p.body_params_hi is None


async def test_media_error_retries_with_fallback_image_and_passes_url_suffix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    c = get_container()
    await save_controls(c.config, AdminControls(send_mode="live"))
    gid = "gid://shopify/Order/9"
    await _seed_row(
        gid,
        payload={
            "template": "v2_out_for_delivery",
            "language": "en",
            "body_params": {"customer_name": "A"},
            "image_url": "https://cdn.shopify.com/s/files/1/x.jpg",
            "fallback_image_url": "https://cdn.example/logo.png",
            "url_suffix": "AWB9",
        },
    )
    sender = FakeSender(
        [
            SendResult(ok=False, status_code=400, wamid=None, error="code=131053; message=media"),
            SendResult(ok=True, status_code=200, wamid="wamid.ok", error=None),
        ]
    )
    _install_sender(monkeypatch, sender)

    result = await run_outbox_drain(c)

    assert result["sent"] == 1
    assert sender.calls[0]["header_image_url"] == "https://cdn.shopify.com/s/files/1/x.jpg"
    assert sender.calls[1]["header_image_url"] == "https://cdn.example/logo.png"
    assert [call["url_button_suffix"] for call in sender.calls] == ["AWB9", "AWB9"]


async def test_media_error_without_image_does_not_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Guard against an infinite/pointless retry loop: a media-error code on a row that had NO image
    # to begin with must flow straight through the normal failure classification, not re-send.
    c = get_container()
    await save_controls(c.config, AdminControls(send_mode="live"))
    gid = "gid://shopify/Order/3"
    await _seed_row(
        gid,
        payload={
            "template": "cod_confirmation",
            "language": "en",
            "body_params": {
                "customer_name": "A",
                "order_id": "tavas1",
                "product_name": "P",
                "product_color": "C",
                "product_size": "S",
                "product_amount": "10",
            },
        },
    )
    sender = FakeSender(
        [
            SendResult(ok=False, status_code=400, wamid=None, error="code=131052; message=media"),
        ]
    )
    _install_sender(monkeypatch, sender)

    await run_outbox_drain(c)

    assert len(sender.calls) == 1  # no image -> no image-less retry
    views = {v.dedupe_key: v for v in await c.ingest.recent_outbound(10)}
    view = views[f"order_created:{gid}"]
    assert view.state == "queued"  # normal retryable bump
    assert view.attempts == 1


async def test_media_error_retry_still_failing_bumps_normally(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # If the image-less retry ALSO fails (with a non-media, non-terminal error), it counts as one
    # normal bumped attempt -- proving the retry result flows through the standard classification
    # and the row is not stuck sending forever.
    c = get_container()
    await save_controls(c.config, AdminControls(send_mode="live"))
    gid = "gid://shopify/Order/4"
    await _seed_row(gid)
    sender = FakeSender(
        [
            SendResult(ok=False, status_code=400, wamid=None, error="code=131052; message=media"),
            SendResult(ok=False, status_code=503, wamid=None, error=None),
        ]
    )
    _install_sender(monkeypatch, sender)

    result = await run_outbox_drain(c)

    assert result["sent"] == 0
    assert len(sender.calls) == 2
    assert sender.calls[1]["header_image_url"] is None
    views = {v.dedupe_key: v for v in await c.ingest.recent_outbound(10)}
    view = views[f"order_created:{gid}"]
    assert view.state == "queued"
    assert view.attempts == 1
    assert view.last_error_code == "503"


async def test_shadow_suppresses(monkeypatch: pytest.MonkeyPatch) -> None:
    c = get_container()
    await save_controls(c.config, AdminControls(send_mode="shadow"))
    gid = "gid://shopify/Order/1"
    await _seed_row(gid)
    sender = FakeSender([])
    _install_sender(monkeypatch, sender)

    result = await run_outbox_drain(c)

    assert result == {"drained": 1, "sent": 0, "suppressed": 1, "failed": 0, "undeliverable": 0}
    assert sender.calls == []
    views = {v.dedupe_key: v for v in await c.ingest.recent_outbound(10)}
    assert views[f"order_created:{gid}"].state == "suppressed"


async def test_allowlist_miss_suppresses(monkeypatch: pytest.MonkeyPatch) -> None:
    c = get_container()
    await save_controls(
        c.config, AdminControls(send_mode="allowlist", allowlist_phones=["+911111111111"])
    )
    gid = "gid://shopify/Order/1"
    await _seed_row(gid)
    sender = FakeSender([])
    _install_sender(monkeypatch, sender)

    result = await run_outbox_drain(c)

    assert result["suppressed"] == 1
    assert sender.calls == []


async def test_undeliverable_meta_code(monkeypatch: pytest.MonkeyPatch) -> None:
    c = get_container()
    await save_controls(c.config, AdminControls(send_mode="live"))
    gid = "gid://shopify/Order/1"
    await _seed_row(gid)
    sender = FakeSender(
        SendResult(ok=False, status_code=400, wamid=None, error="code=131026; message=undeliv")
    )
    _install_sender(monkeypatch, sender)

    result = await run_outbox_drain(c)

    assert result["undeliverable"] == 1
    assert result["failed"] == 0
    views = {v.dedupe_key: v for v in await c.ingest.recent_outbound(10)}
    view = views[f"order_created:{gid}"]
    assert view.state == "undeliverable"
    assert view.last_error_code == "131026"


async def test_error_subcode_not_misread_as_undeliverable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # An error string carrying only `error_subcode=131026` (no TOP-LEVEL `code=`) must NOT be
    # classified undeliverable off a substring match inside `error_subcode` -> it retries.
    c = get_container()
    await save_controls(c.config, AdminControls(send_mode="live"))
    gid = "gid://shopify/Order/1"
    await _seed_row(gid)
    sender = FakeSender(
        SendResult(
            ok=False,
            status_code=400,
            wamid=None,
            error="type=OAuthException; error_subcode=131026; message=x",
        )
    )
    _install_sender(monkeypatch, sender)

    result = await run_outbox_drain(c)

    assert result["undeliverable"] == 0
    views = {v.dedupe_key: v for v in await c.ingest.recent_outbound(10)}
    view = views[f"order_created:{gid}"]
    assert view.state == "queued"  # retried, not terminally undeliverable
    assert view.attempts == 1


async def test_top_level_code_is_undeliverable(monkeypatch: pytest.MonkeyPatch) -> None:
    # The mirror case: a real top-level `code=131026` IS terminal (undeliverable).
    c = get_container()
    await save_controls(c.config, AdminControls(send_mode="live"))
    gid = "gid://shopify/Order/1"
    await _seed_row(gid)
    sender = FakeSender(
        SendResult(ok=False, status_code=400, wamid=None, error="code=131026; message=x")
    )
    _install_sender(monkeypatch, sender)

    result = await run_outbox_drain(c)

    assert result["undeliverable"] == 1
    views = {v.dedupe_key: v for v in await c.ingest.recent_outbound(10)}
    assert views[f"order_created:{gid}"].state == "undeliverable"


async def test_retryable_code_bumps_attempt(monkeypatch: pytest.MonkeyPatch) -> None:
    c = get_container()
    await save_controls(c.config, AdminControls(send_mode="live"))
    gid = "gid://shopify/Order/1"
    await _seed_row(gid)
    sender = FakeSender(SendResult(ok=False, status_code=503, wamid=None, error=None))
    _install_sender(monkeypatch, sender)

    result = await run_outbox_drain(c)

    assert result["failed"] == 0  # not yet at cap -> stays queued
    views = {v.dedupe_key: v for v in await c.ingest.recent_outbound(10)}
    view = views[f"order_created:{gid}"]
    assert view.state == "queued"
    assert view.attempts == 1
    assert view.last_error_code == "503"


async def test_bad_dedupe_key_fails_others_still_processed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    c = get_container()
    await save_controls(c.config, AdminControls(send_mode="live"))
    good_gid = "gid://shopify/Order/2"
    await _seed_row("bad", dedupe_key="garbage-no-gid")
    await _seed_row(good_gid)
    sender = FakeSender(SendResult(ok=True, status_code=200, wamid="wamid.ok", error=None))
    _install_sender(monkeypatch, sender)

    result = await run_outbox_drain(c)

    assert result["failed"] == 1
    assert result["sent"] == 1
    # Only the good row was ever sent (the bad row never reached the sender).
    assert [call["to"] for call in sender.calls] == [PHONE]
    views = {v.dedupe_key: v for v in await c.ingest.recent_outbound(10)}
    assert views["garbage-no-gid"].state == "failed"
    assert views[f"order_created:{good_gid}"].state == "sent"


async def test_transport_error_bumps_and_continues(monkeypatch: pytest.MonkeyPatch) -> None:
    c = get_container()
    await save_controls(c.config, AdminControls(send_mode="live"))
    first_gid = "gid://shopify/Order/1"
    second_gid = "gid://shopify/Order/2"
    await _seed_row(first_gid)
    await _seed_row(second_gid)
    sender = FakeSender(
        [
            # A connect-phase failure (nothing written to Meta) is the retryable transport case:
            # it bumps back to 'queued' for a later run. An AMBIGUOUS transport error is terminal
            # instead -- that split is covered in tests/test_outbox_retry_sweep.py.
            WhatsAppSendError("network down", connect_phase=True),
            SendResult(ok=True, status_code=200, wamid="wamid.2", error=None),
        ]
    )
    _install_sender(monkeypatch, sender)

    result = await run_outbox_drain(c)

    # The transport error on row 1 did not abort the drain; row 2 still sent.
    assert result["drained"] == 2
    assert result["sent"] == 1
    views = {v.dedupe_key: v for v in await c.ingest.recent_outbound(10)}
    assert views[f"order_created:{first_gid}"].state == "queued"
    assert views[f"order_created:{first_gid}"].attempts == 1
    assert views[f"order_created:{second_gid}"].state == "sent"


def test_gid_from_dedupe_key_accepts_admin_resend_prefix() -> None:
    from app.jobs.outbox_drain import _gid_from_dedupe_key

    result = _gid_from_dedupe_key("admin_resend:gid://shopify/Order/123:cod_confirmation:abc-uuid")
    assert result == "gid://shopify/Order/123:cod_confirmation:abc-uuid"


@pytest.mark.parametrize(
    "prefix",
    [
        "fulfillment_out_for_delivery:",
        "fulfillment_delayed_in_transit:",
        "fulfillment_in_city:",
        "fulfillment_rto:",
    ],
)
def test_gid_from_dedupe_key_accepts_the_proactive_prefixes(prefix: str) -> None:
    from app.jobs.outbox_drain import _gid_from_dedupe_key

    gid = "gid://shopify/Fulfillment/9"
    assert _gid_from_dedupe_key(f"{prefix}{gid}") == gid


# ---------------------------------------------------------------------------
# Proactive rows are sent by the drain under the stale guard (no owner switch since 2026-12-18).
# ---------------------------------------------------------------------------
from app.shopify.models import Fulfillment, Order  # noqa: E402

_PROACTIVE_PAYLOAD = {
    "template": "order_out_for_delivery",
    "language": "en",
    "body_params": ["Suman", "tavas3733"],
}


async def _seed_proactive_row(fgid: str, kind: str = "fulfillment_out_for_delivery") -> int:
    row_id = await get_container().ingest.enqueue_outbound(
        OutboundDraft(
            dedupe_key=f"{kind}:{fgid}",
            kind=kind,
            phone_e164=PHONE,
            payload_json=json.dumps(_PROACTIVE_PAYLOAD),
        )
    )
    assert row_id is not None
    return row_id


async def _mirror_in_transit_fulfillment(order_gid: str, fgid: str, status: str) -> None:
    store = get_container().ingest
    await store.upsert_order_mirror(
        Order(
            gid=order_gid,
            name="tavas3733",
            email=None,
            phone=PHONE,
            shipping_phone=None,
            billing_phone=None,
            financial_status="PENDING",
            fulfillment_status="FULFILLED",
            cancelled_at=None,
            tags=(),
            payment_gateway_names=(),
            total=None,
            customer_locale=None,
        )
    )
    await store.upsert_fulfillment(
        order_gid,
        Fulfillment(
            gid=fgid,
            status="success",
            tracking_company="Delhivery",
            tracking_number="AWB1",
            tracking_url=None,
        ),
    )
    await store.set_fulfillment_shipment_status(fgid, status)


async def test_proactive_row_sends_with_default_controls(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.admin.controls import load_controls
    from app.channels.whatsapp_config import load_whatsapp_config
    from app.jobs.outbox_drain import send_one_outbound

    c = get_container()
    await save_controls(c.config, AdminControls(send_mode="live"))
    order_gid = "gid://shopify/Order/8002"
    fgid = "gid://shopify/Fulfillment/8002"
    await _mirror_in_transit_fulfillment(order_gid, fgid, "out_for_delivery")
    await _seed_proactive_row(fgid)
    sender = FakeSender(SendResult(ok=True, status_code=200, wamid="w", error=None))
    _install_sender(monkeypatch, sender)
    controls = await load_controls(c.config)
    cfg = await load_whatsapp_config(c.config)
    assert cfg is not None
    (row,) = await c.ingest.claim_queued_outbound()

    outcome = await send_one_outbound(c, cfg, controls, row)

    assert outcome == "sent"
    assert sender.calls[0]["template"] == "order_out_for_delivery"


async def test_shipped_row_sends_under_default_controls(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.admin.controls import load_controls
    from app.channels.whatsapp_config import load_whatsapp_config
    from app.jobs.outbox_drain import send_one_outbound

    c = get_container()
    await save_controls(c.config, AdminControls(send_mode="live"))
    fgid = "gid://shopify/Fulfillment/8003"
    await get_container().ingest.enqueue_outbound(
        OutboundDraft(
            dedupe_key=f"fulfillment_shipped:{fgid}",
            kind="fulfillment_shipped",
            phone_e164=PHONE,
            payload_json=json.dumps(
                {
                    "template": "order_shipped",
                    "language": "en",
                    "body_params": ["Suman", "tavas3733", "Delhivery", "https://t.example/AWB1"],
                }
            ),
        )
    )
    sender = FakeSender(SendResult(ok=True, status_code=200, wamid="w", error=None))
    _install_sender(monkeypatch, sender)
    controls = await load_controls(c.config)
    cfg = await load_whatsapp_config(c.config)
    assert cfg is not None
    (row,) = await c.ingest.claim_queued_outbound()

    outcome = await send_one_outbound(c, cfg, controls, row)

    assert outcome == "sent"
    assert sender.calls[0]["template"] == "order_shipped"


@pytest.mark.parametrize(
    ("kind", "template", "status"),
    [
        ("fulfillment_in_city", "v2_in_city", "in_city"),
        ("fulfillment_rto", "v2_rto", "rto"),
    ],
)
async def test_in_city_and_rto_rows_are_sent(
    monkeypatch: pytest.MonkeyPatch, kind: str, template: str, status: str
) -> None:
    from app.admin.controls import load_controls
    from app.channels.whatsapp_config import load_whatsapp_config
    from app.jobs.outbox_drain import send_one_outbound

    c = get_container()
    await save_controls(c.config, AdminControls(send_mode="live"))
    n = 8100 if kind == "fulfillment_rto" else 8101
    order_gid, fgid = f"gid://shopify/Order/{n}", f"gid://shopify/Fulfillment/{n}"
    await _mirror_in_transit_fulfillment(order_gid, fgid, status)
    await c.ingest.enqueue_outbound(
        OutboundDraft(
            dedupe_key=f"{kind}:{fgid}",
            kind=kind,
            phone_e164=PHONE,
            payload_json=json.dumps(
                {
                    "template": template,
                    "language": "en",
                    "body_params": {"customer_name": "Suman", "order_id": "tavas3733"},
                }
            ),
        )
    )
    sender = FakeSender(SendResult(ok=True, status_code=200, wamid="w", error=None))
    _install_sender(monkeypatch, sender)
    controls = await load_controls(c.config)
    cfg = await load_whatsapp_config(c.config)
    assert cfg is not None
    (row,) = await c.ingest.claim_queued_outbound()

    assert await send_one_outbound(c, cfg, controls, row) == "sent"
    assert sender.calls[0]["template"] == template


@pytest.mark.parametrize(
    ("template", "status"),
    [("v2_in_city", "out_for_delivery"), ("v2_in_city", "delivered")],
)
async def test_lang_resend_of_an_in_city_update_is_suppressed_once_past_the_city(
    monkeypatch: pytest.MonkeyPatch, template: str, status: str
) -> None:
    c = get_container()
    await save_controls(c.config, AdminControls(send_mode="live"))
    await _mirror_in_transit_fulfillment(_LANG_ORDER_GID, _LANG_FGID, status)
    await _seed_lang_resend(_LANG_FGID, template)

    outcome = await _drain_one(monkeypatch, _ok_sender())

    assert outcome == "suppressed"
    view = await _view(f"lang_resend:{_LANG_FGID}")
    assert view.last_error_code == "stale"  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# lang_resend: (Task 10) -- the one Hindi resend of a customer's last v2 template after they
# switch to Hindi. A known prefix with no order_mappings side effect (its trailing gid may be an
# order OR a fulfillment gid), gated exactly like the row it copies: a v2_cod copy needs the order
# still pending/template_sent; a fulfillment copy is stale-checked.
# ---------------------------------------------------------------------------


def test_gid_from_dedupe_key_accepts_the_lang_resend_prefix() -> None:
    from app.jobs.outbox_drain import _gid_from_dedupe_key

    gid = "gid://shopify/Fulfillment/9"
    assert _gid_from_dedupe_key(f"lang_resend:{gid}") == gid


_LANG_ORDER_GID = "gid://shopify/Order/9100"
_LANG_FGID = "gid://shopify/Fulfillment/9100"


def _v2_payload(template: str, language: str = "hi") -> str:
    return json.dumps(
        {
            "template": template,
            "language": language,
            "body_params": {"customer_name": "सुमन"},
            "body_params_hi": {"customer_name": "सुमन"},
            "url_suffix": "AWB1",
        }
    )


async def _seed_lang_resend(gid: str, template: str) -> None:
    await get_container().ingest.enqueue_outbound(
        OutboundDraft(
            dedupe_key=f"lang_resend:{gid}",
            kind="lang_resend",
            phone_e164=PHONE,
            payload_json=_v2_payload(template),
        )
    )


async def _seed_sent_order(mapping_status: str) -> None:
    c = get_container()
    await _seed_row(_LANG_ORDER_GID)
    (original,) = await c.ingest.claim_queued_outbound()
    await c.ingest.mark_outbound_sent(original.id, "wamid.orig")
    await c.ingest.set_mapping_status(_LANG_ORDER_GID, mapping_status)


async def _drain_one(monkeypatch: pytest.MonkeyPatch, sender: "FakeSender") -> str:
    from app.admin.controls import load_controls
    from app.channels.whatsapp_config import load_whatsapp_config
    from app.jobs.outbox_drain import send_one_outbound

    c = get_container()
    _install_sender(monkeypatch, sender)
    controls = await load_controls(c.config)
    cfg = await load_whatsapp_config(c.config)
    assert cfg is not None
    (row,) = await c.ingest.claim_queued_outbound()
    return await send_one_outbound(c, cfg, controls, row)


async def _view(dedupe_key: str) -> object:
    views = {v.dedupe_key: v for v in await get_container().ingest.recent_outbound(20)}
    return views[dedupe_key]


def _ok_sender() -> "FakeSender":
    return FakeSender(SendResult(ok=True, status_code=200, wamid="w", error=None))


@pytest.mark.parametrize("status", ["pending", "template_sent"])
async def test_lang_resend_of_cod_sends_while_the_order_awaits_an_answer(
    monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    c = get_container()
    await save_controls(c.config, AdminControls(send_mode="live"))
    await _seed_sent_order(status)
    await _seed_lang_resend(_LANG_ORDER_GID, "v2_cod")
    sender = _ok_sender()

    outcome = await _drain_one(monkeypatch, sender)

    assert outcome == "sent"
    assert sender.calls[0]["language"] == "hi"
    assert sender.calls[0]["body_params"] == {"customer_name": "सुमन"}
    mappings = {m.order_gid: m for m in await c.ingest.recent_mappings(10)}
    assert mappings[_LANG_ORDER_GID].status == status  # no mapping side effect


@pytest.mark.parametrize("status", ["confirmed", "cancelled", "cancel_reconciling"])
async def test_lang_resend_of_cod_is_suppressed_once_the_order_was_answered(
    monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    c = get_container()
    await save_controls(c.config, AdminControls(send_mode="live"))
    await _seed_sent_order(status)
    await _seed_lang_resend(_LANG_ORDER_GID, "v2_cod")
    sender = _ok_sender()

    outcome = await _drain_one(monkeypatch, sender)

    assert outcome == "suppressed"
    assert sender.calls == []
    view = await _view(f"lang_resend:{_LANG_ORDER_GID}")
    assert view.state == "suppressed"  # type: ignore[attr-defined]
    assert view.last_error_code == "stale"  # type: ignore[attr-defined]


async def test_lang_resend_of_cod_without_a_mapping_is_suppressed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    c = get_container()
    await save_controls(c.config, AdminControls(send_mode="live"))
    await _seed_lang_resend(_LANG_ORDER_GID, "v2_cod")
    sender = _ok_sender()

    assert await _drain_one(monkeypatch, sender) == "suppressed"
    assert sender.calls == []


async def test_lang_resend_of_a_shipped_update_sends_when_not_stale(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    c = get_container()
    await save_controls(c.config, AdminControls(send_mode="live"))
    await _mirror_in_transit_fulfillment(_LANG_ORDER_GID, _LANG_FGID, "in_transit")
    await _seed_lang_resend(_LANG_FGID, "v2_dispatched")
    sender = _ok_sender()

    outcome = await _drain_one(monkeypatch, sender)

    assert outcome == "sent"
    assert sender.calls[0]["url_button_suffix"] == "AWB1"


@pytest.mark.parametrize("template", ["v2_dispatched", "v2_out_for_delivery", "v2_delayed"])
async def test_lang_resend_of_a_transit_update_is_suppressed_once_delivered(
    monkeypatch: pytest.MonkeyPatch, template: str
) -> None:
    c = get_container()
    await save_controls(c.config, AdminControls(send_mode="live"))
    await _mirror_in_transit_fulfillment(_LANG_ORDER_GID, _LANG_FGID, "delivered")
    await _seed_lang_resend(_LANG_FGID, template)
    sender = _ok_sender()

    outcome = await _drain_one(monkeypatch, sender)

    assert outcome == "suppressed"
    assert sender.calls == []
    view = await _view(f"lang_resend:{_LANG_FGID}")
    assert view.last_error_code == "stale"  # type: ignore[attr-defined]


async def test_lang_resend_stale_check_error_is_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    c = get_container()
    await save_controls(c.config, AdminControls(send_mode="live"))
    await _seed_lang_resend(_LANG_FGID, "v2_dispatched")

    async def boom(gid: str) -> None:
        raise RuntimeError("db down")

    monkeypatch.setattr(c.ingest, "get_fulfillment_notify_state", boom)
    sender = _ok_sender()

    assert await _drain_one(monkeypatch, sender) == "retry"
    assert sender.calls == []


async def test_v2_rows_send(monkeypatch: pytest.MonkeyPatch) -> None:
    c = get_container()
    await save_controls(c.config, AdminControls(send_mode="live"))
    payload = json.loads(_v2_payload("v2_cod", language="en"))
    await _seed_row(_LANG_ORDER_GID, payload=payload)
    sender = _ok_sender()

    assert await _drain_one(monkeypatch, sender) == "sent"
    assert sender.calls[0]["template"] == "v2_cod"


async def test_v1_rows_still_send(monkeypatch: pytest.MonkeyPatch) -> None:
    c = get_container()
    await save_controls(c.config, AdminControls(send_mode="live"))
    await _seed_row(_LANG_ORDER_GID)
    sender = _ok_sender()

    assert await _drain_one(monkeypatch, sender) == "sent"
    assert sender.calls[0]["template"] == "cod_confirmation"
