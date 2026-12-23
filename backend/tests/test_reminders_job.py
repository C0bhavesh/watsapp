"""Q17 reminder sweep job: queue ONE reminder (same template payload) for an order still at
status 'template_sent' 1 hour after the original push, exactly once, via the existing outbox."""

import json
from datetime import UTC, datetime, timedelta

import pytest

from app.admin.controls import AdminControls, save_controls
from app.channels.whatsapp_sender import SendResult
from app.deps import get_container, reset_container
from app.jobs import reminders as reminders_mod
from app.jobs.outbox_drain import run_outbox_drain
from app.jobs.reminders import run_send_reminders
from app.shopify.models import Money, Order
from app.store.base import MappingUpsert, OutboundDraft

PHONE = "+919664290413"


def _payload(gid: str) -> dict[str, object]:
    # The generalized outbox envelope (Task 1): NAMED body_params for cod_confirmation, with the
    # Confirm/Cancel buttons baked in at ingest keyed to THIS order's gid (mirrors what
    # shopify_webhook now writes). The reminder replays payload_json verbatim, so its buttons carry
    # the same gid -- exactly as production does.
    return {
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


def _ist_at(hour: int, minute: int = 0) -> datetime:
    """A fixed IST datetime, for pinning the quiet-hours clock in tests."""
    return datetime(2026, 1, 1, hour, minute, tzinfo=reminders_mod._IST)


@pytest.fixture(autouse=True)
async def _fresh(master_key: str, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("APP_MASTER_KEY", master_key)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    # Pin the quiet-hours clock to mid-morning IST so the whole suite is wall-clock-independent;
    # the quiet-hours tests override this with their own fixed time.
    monkeypatch.setattr(reminders_mod, "_now_ist", lambda: _ist_at(10, 0))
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


async def _seed_template_sent(
    gid: str, age_minutes: int, status: str = "template_sent", *, is_cod: bool = True
) -> None:
    c = get_container()
    mapping = MappingUpsert(
        order_gid=gid,
        order_name="tavas3733",
        order_number_int=3733,
        phone_e164=PHONE,
        customer_name="Suman",
        email=None,
        language="hi",
        financial_status_at_create="PENDING",
        is_cod=is_cod,
    )
    draft = OutboundDraft(
        dedupe_key=f"order_created:{gid}",
        kind="order_confirmation",
        phone_e164=PHONE,
        payload_json=json.dumps(_payload(gid)),
    )
    await c.ingest.ingest_order_created(f"wh-{gid}", "orders/create", mapping, draft)
    await c.ingest.set_mapping_status(gid, status)
    # In-memory analogue of backdating order_mappings.updated_at -- the moment the mapping became
    # template_sent, which is what the sweep ages off (NOT created_at / webhook-ingest time).
    c.ingest._mapping_updated_at[gid] = datetime.now(UTC) - timedelta(minutes=age_minutes)


class FakeSender:
    def __init__(self, result: SendResult) -> None:
        self.calls: list[dict[str, object]] = []
        self._result = result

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
        timeout=20.0,
    ) -> SendResult:
        self.calls.append(
            {
                "to": to,
                "template": template_name,
                "language": language,
                "body_params": dict(body_params),
                "button_payloads": list(button_payloads),
                "header_image_url": header_image_url,
            }
        )
        return self._result


async def test_stale_order_gets_one_reminder_queued_with_original_payload() -> None:
    c = get_container()
    gid = "gid://shopify/Order/1"
    await _seed_template_sent(gid, age_minutes=90)

    result = await run_send_reminders(c)

    assert result == {"swept": 1, "queued": 1}
    reminder = await c.ingest.find_outbound_by_dedupe_key(f"order_reminder:{gid}")
    assert reminder is not None
    assert reminder.phone_e164 == PHONE
    assert json.loads(reminder.payload_json) == _payload(gid)  # verbatim reuse of the push
    assert reminder.kind == "order_confirmation"


async def test_recent_order_not_reminded() -> None:
    c = get_container()
    gid = "gid://shopify/Order/2"
    await _seed_template_sent(gid, age_minutes=30)  # inside the 1-hour window

    result = await run_send_reminders(c)

    assert result == {"swept": 0, "queued": 0}
    assert await c.ingest.find_outbound_by_dedupe_key(f"order_reminder:{gid}") is None


async def test_freshly_sent_backlog_order_not_reminded() -> None:
    # HIGH #1: an order ingested long ago whose template only just SENT (updated_at = now) must
    # NOT be reminded on the next sweep -- the clock is anchored to the template-sent moment.
    c = get_container()
    gid = "gid://shopify/Order/backlog"
    await _seed_template_sent(gid, age_minutes=90)  # updated_at 90m ago
    # Simulate a backlog flush: the drain just re-stamped template_sent -> updated_at = now.
    await c.ingest.set_mapping_status(gid, "template_sent")

    result = await run_send_reminders(c)

    assert result == {"swept": 0, "queued": 0}
    assert await c.ingest.find_outbound_by_dedupe_key(f"order_reminder:{gid}") is None


async def test_very_old_order_excluded_by_ceiling() -> None:
    # HIGH #2: a 30-hour-old unanswered template_sent order is past the 24h ceiling -> never swept.
    c = get_container()
    gid = "gid://shopify/Order/ancient"
    await _seed_template_sent(gid, age_minutes=30 * 60)

    result = await run_send_reminders(c)

    assert result == {"swept": 0, "queued": 0}
    assert await c.ingest.find_outbound_by_dedupe_key(f"order_reminder:{gid}") is None


@pytest.mark.parametrize("status", ["confirmed", "cancel_requested"])
async def test_tapped_order_never_reminded(status: str) -> None:
    c = get_container()
    gid = "gid://shopify/Order/3"
    await _seed_template_sent(gid, age_minutes=120, status=status)

    result = await run_send_reminders(c)

    assert result == {"swept": 0, "queued": 0}
    assert await c.ingest.find_outbound_by_dedupe_key(f"order_reminder:{gid}") is None


async def test_prepaid_order_never_reminded() -> None:
    # A prepaid order (is_cod=False) sits at template_sent with a button-less template -- no tap can
    # ever arrive, so the sweep must skip it even though it is well inside the reminder window.
    c = get_container()
    gid = "gid://shopify/Order/prepaid"
    await _seed_template_sent(gid, age_minutes=90, is_cod=False)

    result = await run_send_reminders(c)

    assert result == {"swept": 0, "queued": 0}
    assert await c.ingest.find_outbound_by_dedupe_key(f"order_reminder:{gid}") is None


async def test_sweep_twice_queues_exactly_one_reminder_row() -> None:
    c = get_container()
    gid = "gid://shopify/Order/4"
    await _seed_template_sent(gid, age_minutes=90)

    first = await run_send_reminders(c)
    second = await run_send_reminders(c)

    assert first == {"swept": 1, "queued": 1}
    # Status is STILL template_sent (no tap), so the order is swept again -> but the UNIQUE
    # dedupe_key makes the second enqueue a no-op: swept 1, queued 0.
    assert second == {"swept": 1, "queued": 0}
    rows = [
        v for v in await c.ingest.recent_outbound(20) if v.dedupe_key == f"order_reminder:{gid}"
    ]
    assert len(rows) == 1


async def test_queued_reminder_flows_through_existing_drain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # End-to-end: the reminder row the sweep queued is picked up and sent by the EXISTING
    # claim_queued_outbound -> send_one_outbound pipeline with no special-casing.
    c = get_container()
    await save_controls(c.config, AdminControls(send_mode="live"))
    gid = "gid://shopify/Order/5"
    await _seed_template_sent(gid, age_minutes=0)
    # Drain the ORIGINAL push first so only the reminder is left queued.
    sender = FakeSender(SendResult(ok=True, status_code=200, wamid="wamid.orig", error=None))
    monkeypatch.setattr("app.jobs.outbox_drain.send_template", sender)
    await run_outbox_drain(c)
    assert not await c.ingest.claim_queued_outbound()
    # The drain just re-stamped template_sent (updated_at = now, as in production); age it past the
    # 1-hour threshold so the sweep now considers it stale.
    c.ingest._mapping_updated_at[gid] = datetime.now(UTC) - timedelta(minutes=90)

    await run_send_reminders(c)

    drain = await run_outbox_drain(c)

    assert drain["sent"] == 1
    # The reminder was sent with the deterministic Confirm/Cancel buttons, same as any push.
    last = sender.calls[-1]
    assert last["to"] == PHONE
    assert last["template"] == "cod_confirmation"
    assert last["body_params"] == {
        "customer_name": "Suman",
        "order_id": "tavas3733",
        "product_name": "Blue Kurti",
        "product_color": "Blue",
        "product_size": "M",
        "product_amount": "949",
    }
    assert last["header_image_url"] == "https://cdn.shopify.com/s/files/1/x.jpg"
    assert last["button_payloads"] == [f"order:confirm:{gid}", f"order:cancel:{gid}"]
    views = {v.dedupe_key: v for v in await c.ingest.recent_outbound(10)}
    assert views[f"order_reminder:{gid}"].state == "sent"


async def test_queued_reminder_is_suppressed_if_order_already_answered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # C2: a reminder row already QUEUED by the sweep but not yet sent must NOT go out once the order
    # has been answered -- e.g. a Confirm tap, or the implicit confirm via the address-ok tap (C1),
    # landing in the queued->drain race window. The drain re-checks the live mapping status and
    # suppresses the reminder terminally instead of sending it.
    c = get_container()
    await save_controls(c.config, AdminControls(send_mode="live"))
    gid = "gid://shopify/Order/race"
    await _seed_template_sent(gid, age_minutes=0)
    # Drain the ORIGINAL push first so only the reminder is left queued.
    sender = FakeSender(SendResult(ok=True, status_code=200, wamid="wamid.orig", error=None))
    monkeypatch.setattr("app.jobs.outbox_drain.send_template", sender)
    await run_outbox_drain(c)
    assert not await c.ingest.claim_queued_outbound()
    # Age it past the 1-hour threshold so the sweep queues a reminder while still 'template_sent'.
    c.ingest._mapping_updated_at[gid] = datetime.now(UTC) - timedelta(minutes=90)
    await run_send_reminders(c)
    # The customer answers (Confirm tap / implicit confirm) BEFORE the reminder drains.
    await c.ingest.set_mapping_status(gid, "confirmed")

    before = len(sender.calls)
    drain = await run_outbox_drain(c)

    assert drain["sent"] == 0
    assert len(sender.calls) == before  # the reminder was never sent to Meta
    views = {v.dedupe_key: v for v in await c.ingest.recent_outbound(10)}
    assert views[f"order_reminder:{gid}"].state == "suppressed"


async def _seed_v2(gid: str, payload: dict[str, object]) -> None:
    c = get_container()
    mapping = MappingUpsert(
        order_gid=gid,
        order_name="tavas3733",
        order_number_int=3733,
        phone_e164=PHONE,
        customer_name="Suman",
        email=None,
        language="en",
        financial_status_at_create="PENDING",
        is_cod=True,
    )
    draft = OutboundDraft(
        dedupe_key=f"order_created:{gid}",
        kind="order_confirmation",
        phone_e164=PHONE,
        payload_json=json.dumps(payload),
    )
    await c.ingest.ingest_order_created(f"wh-{gid}", "orders/create", mapping, draft)
    await c.ingest.set_mapping_status(gid, "template_sent")
    c.ingest._mapping_updated_at[gid] = datetime.now(UTC) - timedelta(minutes=90)


def _v2_payload() -> dict[str, object]:
    return {
        "template": "v2_cod",
        "language": "en",
        "body_params": {"customer_name": "Suman", "product_name": "Blue Kurti"},
        "body_params_hi": {"customer_name": "Suman", "product_name": "नीली कुर्ती"},
        "buttons": ["order:confirm:x", "order:cancel:x"],
    }


async def test_v2_reminder_rewritten_to_hindi_when_customer_now_hi() -> None:
    c = get_container()
    gid = "gid://shopify/Order/v2hi"
    await _seed_v2(gid, _v2_payload())
    await c.ingest.set_customer_language(PHONE, "hi")

    await run_send_reminders(c)

    reminder = await c.ingest.find_outbound_by_dedupe_key(f"order_reminder:{gid}")
    assert reminder is not None
    body = json.loads(reminder.payload_json)
    assert body["language"] == "hi"
    assert body["body_params"] == _v2_payload()["body_params_hi"]
    assert body["template"] == "v2_cod"
    assert body["buttons"] == ["order:confirm:x", "order:cancel:x"]


async def test_v2_reminder_unchanged_when_customer_en_or_unset() -> None:
    c = get_container()
    gid = "gid://shopify/Order/v2en"
    await _seed_v2(gid, _v2_payload())

    await run_send_reminders(c)

    reminder = await c.ingest.find_outbound_by_dedupe_key(f"order_reminder:{gid}")
    assert reminder is not None
    assert json.loads(reminder.payload_json) == _v2_payload()


async def test_v2_reminder_unchanged_without_body_params_hi() -> None:
    c = get_container()
    gid = "gid://shopify/Order/v2nohi"
    payload = _v2_payload()
    del payload["body_params_hi"]
    await _seed_v2(gid, payload)
    await c.ingest.set_customer_language(PHONE, "hi")

    await run_send_reminders(c)

    reminder = await c.ingest.find_outbound_by_dedupe_key(f"order_reminder:{gid}")
    assert reminder is not None
    assert json.loads(reminder.payload_json) == payload


async def test_v1_reminder_untouched_even_when_customer_hi() -> None:
    c = get_container()
    gid = "gid://shopify/Order/v1hi"
    await _seed_template_sent(gid, age_minutes=90)
    await c.ingest.set_customer_language(PHONE, "hi")

    await run_send_reminders(c)

    reminder = await c.ingest.find_outbound_by_dedupe_key(f"order_reminder:{gid}")
    assert reminder is not None
    assert json.loads(reminder.payload_json) == _payload(gid)


async def test_v2_reminder_fails_soft_when_language_read_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    c = get_container()
    gid = "gid://shopify/Order/v2err"
    await _seed_v2(gid, _v2_payload())

    async def boom(phone: str) -> str | None:
        raise RuntimeError("db down")

    monkeypatch.setattr(c.ingest, "get_customer_language", boom)

    result = await run_send_reminders(c)

    assert result == {"swept": 1, "queued": 1}
    reminder = await c.ingest.find_outbound_by_dedupe_key(f"order_reminder:{gid}")
    assert reminder is not None
    assert json.loads(reminder.payload_json) == _v2_payload()


def test_send_reminders_registered_in_jobs() -> None:
    from app.jobs.router import JOBS

    assert JOBS["send_reminders"] is run_send_reminders


async def test_quiet_hours_skips_sweep_without_touching_db(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 23:30 IST is inside the 22:00-08:00 quiet window: the sweep must return early and never
    # reach the DB -- a would-be-stale order is left un-swept and un-queued.
    c = get_container()
    gid = "gid://shopify/Order/quiet"
    await _seed_template_sent(gid, age_minutes=90)
    monkeypatch.setattr(reminders_mod, "_now_ist", lambda: _ist_at(23, 30))

    def _boom(*args: object, **kwargs: object) -> list[object]:
        raise AssertionError("find_stale_template_sent must not run during quiet hours")

    monkeypatch.setattr(c.ingest, "find_stale_template_sent", _boom)

    result = await run_send_reminders(c)

    assert result == {"swept": 0, "queued": 0, "skipped": "quiet_hours"}
    assert await c.ingest.find_outbound_by_dedupe_key(f"order_reminder:{gid}") is None


async def test_quiet_hours_boundary_2200_is_quiet(monkeypatch: pytest.MonkeyPatch) -> None:
    # Exactly 22:00 IST is inclusive of the quiet window -> skipped.
    c = get_container()
    gid = "gid://shopify/Order/2200"
    await _seed_template_sent(gid, age_minutes=90)
    monkeypatch.setattr(reminders_mod, "_now_ist", lambda: _ist_at(22, 0))

    result = await run_send_reminders(c)

    assert result == {"swept": 0, "queued": 0, "skipped": "quiet_hours"}
    assert await c.ingest.find_outbound_by_dedupe_key(f"order_reminder:{gid}") is None


async def test_quiet_hours_boundary_0800_runs_normally(monkeypatch: pytest.MonkeyPatch) -> None:
    # Exactly 08:00 IST is exclusive of the quiet window -> the sweep runs as normal.
    c = get_container()
    gid = "gid://shopify/Order/0800"
    await _seed_template_sent(gid, age_minutes=90)
    monkeypatch.setattr(reminders_mod, "_now_ist", lambda: _ist_at(8, 0))

    result = await run_send_reminders(c)

    assert result == {"swept": 1, "queued": 1}
    assert await c.ingest.find_outbound_by_dedupe_key(f"order_reminder:{gid}") is not None


async def test_outside_quiet_hours_runs_normally(monkeypatch: pytest.MonkeyPatch) -> None:
    # 10:00 IST is well outside the quiet window -> the sweep runs as normal.
    c = get_container()
    gid = "gid://shopify/Order/day"
    await _seed_template_sent(gid, age_minutes=90)
    monkeypatch.setattr(reminders_mod, "_now_ist", lambda: _ist_at(10, 0))

    result = await run_send_reminders(c)

    assert result == {"swept": 1, "queued": 1}
    assert await c.ingest.find_outbound_by_dedupe_key(f"order_reminder:{gid}") is not None


# Q17 recompute-at-send: a reminder must show the order_amount that is TRUE NOW (rebuilt from the
# stored mirror order), not the figure captured when the order was first pushed. A partially-prepaid
# COD order whose first push predated the balance-amount fix shows the full total in its stored
# payload; the reminder must correct it to the still-outstanding balance.
def _v2_amount_payload() -> dict[str, object]:
    return {
        "template": "v2_cod",
        "language": "en",
        "body_params": {"customer_name": "Suman", "order_amount": "1,049"},
        "body_params_hi": {"customer_name": "Suman", "order_amount": "1,049"},
        "buttons": ["order:confirm:x", "order:cancel:x"],
    }


def _mirror_order(
    gid: str,
    *,
    total: str,
    outstanding: str | None,
    cod: bool,
) -> Order:
    return Order(
        gid=gid,
        name="tavas6581",
        email=None,
        phone=PHONE,
        shipping_phone=None,
        billing_phone=None,
        financial_status="PARTIALLY_PAID",
        fulfillment_status="UNFULFILLED",
        cancelled_at=None,
        tags=(),
        payment_gateway_names=("Cash on Delivery (COD)",) if cod else ("Razorpay",),
        total=Money(total, "INR"),
        customer_locale="en",
        total_outstanding=outstanding,
    )


async def _seed_v2_with_mirror(
    gid: str,
    payload: dict[str, object],
    order: Order | None,
) -> None:
    await _seed_v2(gid, payload)
    if order is not None:
        await get_container().ingest.upsert_order_mirror(order)


async def test_reminder_recomputes_cod_balance_in_both_languages() -> None:
    # tavas6581: total 1,049, outstanding 950, COD -> the reminder must show 950 in EN and HI,
    # overriding the stale 1,049 the original push captured before the balance-amount fix.
    c = get_container()
    gid = "gid://shopify/Order/partialcod"
    await _seed_v2_with_mirror(
        gid,
        _v2_amount_payload(),
        _mirror_order(gid, total="1049.00", outstanding="950.00", cod=True),
    )

    await run_send_reminders(c)

    reminder = await c.ingest.find_outbound_by_dedupe_key(f"order_reminder:{gid}")
    assert reminder is not None
    body = json.loads(reminder.payload_json)
    assert body["body_params"]["order_amount"] == "950"
    assert body["body_params_hi"]["order_amount"] == "950"


async def test_reminder_keeps_total_when_non_cod_or_zero_outstanding() -> None:
    c = get_container()
    # Non-COD (prepaid): the amount stays the full total even though an outstanding is present.
    prepaid_gid = "gid://shopify/Order/prepaidamount"
    await _seed_v2_with_mirror(
        prepaid_gid,
        _v2_amount_payload(),
        _mirror_order(prepaid_gid, total="1049.00", outstanding="950.00", cod=False),
    )
    # COD but fully paid in advance (zero outstanding) -> treated as non-COD-due, shows total.
    zero_gid = "gid://shopify/Order/zeroout"
    await _seed_v2_with_mirror(
        zero_gid,
        _v2_amount_payload(),
        _mirror_order(zero_gid, total="1049.00", outstanding="0.00", cod=True),
    )

    await run_send_reminders(c)

    for gid in (prepaid_gid, zero_gid):
        reminder = await c.ingest.find_outbound_by_dedupe_key(f"order_reminder:{gid}")
        assert reminder is not None
        body = json.loads(reminder.payload_json)
        assert body["body_params"]["order_amount"] == "1,049"
        assert body["body_params_hi"]["order_amount"] == "1,049"


async def test_reminder_keeps_original_payload_when_mirror_order_missing() -> None:
    # No stored mirror order row -> keep the original payload verbatim (never a Shopify fetch).
    c = get_container()
    gid = "gid://shopify/Order/nomirror"
    await _seed_v2_with_mirror(gid, _v2_amount_payload(), None)

    await run_send_reminders(c)

    reminder = await c.ingest.find_outbound_by_dedupe_key(f"order_reminder:{gid}")
    assert reminder is not None
    assert json.loads(reminder.payload_json) == _v2_amount_payload()
