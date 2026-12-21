"""The drain runs the pincode sweep, reports it only when something was due, and survives it."""

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta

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
    assert result["pincode_checks"] == {
        "due": 1,
        "ok": 1,
        "flagged": 0,
        "skipped": 0,
        "retry": 0,
        "alert_failed": 0,
        "unknown": 0,
    }
    assert "address_prompts" not in result
    assert result["drained"] == 0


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


BAD_ORDER = replace(
    ORDER,
    tags=("pincode-invalid",),
    payment_gateway_names=("Cash on Delivery (COD)",),
    shipping_address=replace(ADDRESS, zip="999999"),
)


class WarningShopify(FakeShopify):
    async def get_order(self, gid: str) -> Order | None:
        return BAD_ORDER


async def _flag_hard() -> None:
    c = get_container()
    await _ingest_unchecked()
    await c.ingest.record_pincode_check(
        GID,
        "invalid",
        datetime.now(UTC) - timedelta(hours=3),
        datetime.now(UTC) - timedelta(days=1),
    )


async def test_a_due_warning_is_queued_and_actually_sent_by_the_same_drain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    c = get_container()
    await _flag_hard()
    c.shopify = WarningShopify()  # type: ignore[assignment]
    calls: list[tuple[object, ...]] = []

    async def send(*args: object, **kwargs: object) -> SendResult:
        calls.append(args)
        return SendResult(ok=True, status_code=200, wamid="wamid.w", error=None)

    monkeypatch.setattr("app.jobs.outbox_drain.send_template", send)
    monkeypatch.setattr("app.jobs.outbox_drain.run_pincode_sweep", _idle_sweep)
    result = await run_outbox_drain(c)
    assert result["pincode_warnings"] == {
        "due": 1,
        "queued": 1,
        "skipped": 0,
        "retry": 0,
        "unknown": 0,
    }
    assert result["sent"] == 1 and result["failed"] == 0
    assert [a[3] for a in calls] == ["v2_pincode_warning"]
    row = await c.ingest.find_outbound_by_dedupe_key(f"pincode_warning:{GID}")
    assert row is not None and row.kind == "pincode_warning"


@pytest.mark.parametrize("mode", ["shadow", "allowlist"])
async def test_send_mode_suppresses_the_warning_like_every_other_row(
    monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    c = get_container()
    await save_controls(
        c.config,
        AdminControls(send_mode=mode, allowlist_phones=["+910000000000"]),  # type: ignore[arg-type]
    )
    await _flag_hard()
    c.shopify = WarningShopify()  # type: ignore[assignment]
    sent: list[object] = []

    async def send(*args: object, **kwargs: object) -> SendResult:
        sent.append(args)
        return SendResult(ok=True, status_code=200, wamid="wamid.w", error=None)

    monkeypatch.setattr("app.jobs.outbox_drain.send_template", send)
    monkeypatch.setattr("app.jobs.outbox_drain.run_pincode_sweep", _idle_sweep)
    result = await run_outbox_drain(c)
    assert result["pincode_warnings"] == {
        "due": 1,
        "queued": 1,
        "skipped": 0,
        "retry": 0,
        "unknown": 0,
    }
    assert result["suppressed"] == 1 and result["sent"] == 0
    assert sent == []


async def test_warning_key_is_absent_when_nothing_was_due(monkeypatch: pytest.MonkeyPatch) -> None:
    c = get_container()
    await _queue_reminder()
    _sender(monkeypatch)
    result = await run_outbox_drain(c)
    assert "pincode_warnings" not in result


async def test_a_failing_warning_sweep_never_stops_the_drain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    c = get_container()
    await _queue_reminder()

    async def boom(c: object, now: object = None, deadline: object = None) -> dict[str, int]:
        raise RuntimeError("boom")

    monkeypatch.setattr("app.jobs.outbox_drain.run_pincode_warnings", boom)
    _sender(monkeypatch)
    result = await run_outbox_drain(c)
    assert result == {"drained": 1, "sent": 1, "suppressed": 0, "failed": 0, "undeliverable": 0}


async def test_the_warning_sweep_runs_after_the_flag_sweep(monkeypatch: pytest.MonkeyPatch) -> None:
    c = get_container()
    order: list[str] = []

    async def flag(c: object, now: object = None, deadline: object = None) -> dict[str, int]:
        order.append("flag")
        return {"due": 0}

    async def warn(c: object, now: object = None, deadline: object = None) -> dict[str, int]:
        order.append("warn")
        return {"due": 0}

    monkeypatch.setattr("app.jobs.outbox_drain.run_pincode_sweep", flag)
    monkeypatch.setattr("app.jobs.outbox_drain.run_pincode_warnings", warn)
    await run_outbox_drain(c)
    assert order == ["flag", "warn"]


async def _idle_sweep(c: object, now: object = None, deadline: object = None) -> dict[str, int]:
    return {"due": 0}


# --- F4: the pincode sweeps get a wall-clock guard that leaves time for the queued sends ---


async def test_both_pincode_sweeps_get_a_deadline_inside_the_send_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    c = get_container()
    seen: dict[str, object] = {}

    async def flag(c: object, now: object = None, deadline: object = None) -> dict[str, int]:
        seen["flag"] = deadline
        return {"due": 0}

    async def warn(c: object, now: object = None, deadline: object = None) -> dict[str, int]:
        seen["warn"] = deadline
        return {"due": 0}

    monkeypatch.setattr("app.jobs.outbox_drain._now_mono", lambda: 100.0)
    monkeypatch.setattr("app.jobs.outbox_drain.run_pincode_sweep", flag)
    monkeypatch.setattr("app.jobs.outbox_drain.run_pincode_warnings", warn)
    await run_outbox_drain(c, time_budget=10.0)
    assert seen == {"flag": 105.0, "warn": 105.0}  # half the budget, from the run's start


async def test_a_sweep_running_to_its_deadline_still_leaves_time_to_send(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    c = get_container()
    await _queue_reminder()
    _sender(monkeypatch)
    clock = {"t": 0.0}

    async def slow_flag(c: object, now: object = None, deadline: object = None) -> dict[str, int]:
        assert isinstance(deadline, float)
        clock["t"] = deadline  # the sweep used every second it was given
        return {"due": 0}

    monkeypatch.setattr("app.jobs.outbox_drain._now_mono", lambda: clock["t"])
    monkeypatch.setattr("app.jobs.outbox_drain.run_pincode_sweep", slow_flag)
    result = await run_outbox_drain(c, time_budget=10.0)
    assert result == {"drained": 1, "sent": 1, "suppressed": 0, "failed": 0, "undeliverable": 0}


# --- N2: an empty directory is visible in the drain result ---


async def test_rows_waiting_for_an_empty_directory_are_reported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    c = get_container()
    await _flag_hard()  # one unchecked-window row plus one due warning
    await c.ingest.record_pincode_check(GID, "invalid", datetime.now(UTC), None)
    await c.ingest.ingest_order_created(
        "w2",
        "orders/create",
        MappingUpsert(
            "gid://shopify/Order/2", "tavas2", 2, PHONE, "Suman", None, "en", None, False
        ),
        None,
    )
    await c.ingest.replace_pincode_directory([])
    c.shopify = FakeShopify()  # type: ignore[assignment]
    _sender(monkeypatch)
    result = await run_outbox_drain(c)
    assert result["pincode_checks"]["unknown"] == 1  # type: ignore[index]
    assert result["pincode_checks"]["due"] == 0  # type: ignore[index]
    assert result["pincode_warnings"]["unknown"] == 1  # type: ignore[index]
    assert result["drained"] == 0
