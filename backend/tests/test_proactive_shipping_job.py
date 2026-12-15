"""proactive_shipping sweep: out-for-delivery and delayed-in-transit, once per fulfillment."""

import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

import pytest

from app.admin.controls import AdminControls, save_controls
from app.channels.shopify_webhook import TEMPLATE_NAME_DELAYED
from app.core.notify_guard import KIND_DELAYED
from app.core.transit_delay import ist_today
from app.deps import get_container, reset_container
from app.jobs.proactive_shipping import _notify, run_proactive_shipping
from app.shopify.ad2ship import Ad2shipTracking
from app.shopify.models import Fulfillment, Money, Order
from app.store.base import TransitCandidate

PHONE = "+919664290413"
NOW = datetime.now(UTC)
TODAY = ist_today(NOW)


@pytest.fixture(autouse=True)
async def _fresh(master_key: str, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("APP_MASTER_KEY", master_key)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    reset_container()
    await save_controls(
        get_container().config, AdminControls(send_mode="live", proactive_shipping="on")
    )
    yield
    reset_container()


@pytest.fixture
def sends(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    budgets: list[float] = []

    async def spy(c: object, outbound_id: int | None, timeout: float = 3.0) -> None:
        budgets.append(timeout)

    monkeypatch.setattr("app.channels.shopify_webhook.send_inline_outbound", spy)
    return budgets


def _tracking(status: str, last_scan_on: date | None) -> Ad2shipTracking:
    return Ad2shipTracking(
        status=status,
        status_label=status,
        current_city=None,
        current_hub=None,
        last_scan=None,
        last_scan_remark=None,
        last_scan_at=None,
        expected_date=None,
        last_scan_on=last_scan_on,
    )


def _ad2ship(
    monkeypatch: pytest.MonkeyPatch, by_awb: dict[str, Ad2shipTracking | None]
) -> list[str]:
    fetched: list[str] = []

    async def fake_fetch(http: object, awb: str, *, timeout: float = 4.0) -> Ad2shipTracking | None:
        fetched.append(awb)
        return by_awb.get(awb)

    monkeypatch.setattr("app.jobs.proactive_shipping.fetch_tracking", fake_fetch)
    return fetched


async def _seed(n: int, days_ago: float = 5) -> str:
    store = get_container().ingest
    order_gid, fgid = f"gid://shopify/Order/{n}", f"gid://shopify/Fulfillment/{n}"
    await store.upsert_order_mirror(
        Order(
            gid=order_gid,
            name=f"tavas{n}",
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
            tracking_number=f"AWB{n}",
            tracking_url=None,
            created_at=(NOW - timedelta(days=days_ago)).isoformat(),
        ),
    )
    return fgid


def _payload(key: str) -> dict[str, object]:
    return json.loads(get_container().ingest.outbound[key].payload_json)  # type: ignore[attr-defined]


async def test_switch_off_does_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    await save_controls(get_container().config, AdminControls(send_mode="live"))
    fetched = _ad2ship(monkeypatch, {})
    await _seed(1001)
    assert await run_proactive_shipping(get_container()) == {
        "checked": 0,
        "reason": "proactive_shipping off",
    }
    assert fetched == []


async def test_no_scan_for_n_days_sends_the_delayed_message_once(
    monkeypatch: pytest.MonkeyPatch, sends: list[float]
) -> None:
    fgid = await _seed(1002)
    _ad2ship(monkeypatch, {"AWB1002": _tracking("in_transit", TODAY - timedelta(days=3))})
    result = await run_proactive_shipping(get_container())
    assert result["delayed"] == 1
    key = f"fulfillment_delayed_in_transit:{fgid}"
    assert _payload(key) == {
        "template": "order_delayed_in_transit",
        "language": "en",
        "body_params": ["-", "tavas1002"],
    }
    assert sends == [4.0]
    again = await run_proactive_shipping(get_container())
    assert again["checked"] == 0  # excluded once messaged (and recently checked)


async def test_recent_scan_is_not_delayed_but_the_status_is_stored(
    monkeypatch: pytest.MonkeyPatch, sends: list[float]
) -> None:
    fgid = await _seed(1003)
    _ad2ship(monkeypatch, {"AWB1003": _tracking("in_transit", TODAY - timedelta(days=1))})
    result = await run_proactive_shipping(get_container())
    assert result["delayed"] == 0 and sends == []
    state = await get_container().ingest.get_fulfillment_notify_state(fgid)
    assert state is not None and state.shipment_status == "in_transit"


async def test_out_for_delivery_found_by_the_sweep_is_sent(
    monkeypatch: pytest.MonkeyPatch, sends: list[float]
) -> None:
    fgid = await _seed(1004)
    _ad2ship(monkeypatch, {"AWB1004": _tracking("out_for_delivery", TODAY)})
    result = await run_proactive_shipping(get_container())
    assert result["out_for_delivery"] == 1
    assert _payload(f"fulfillment_out_for_delivery:{fgid}")["template"] == "order_out_for_delivery"


async def test_out_for_delivery_newer_than_delay_window_is_notified(
    monkeypatch: pytest.MonkeyPatch, sends: list[float]
) -> None:
    # A 1-day-old shipment is well inside the 3-day delay window, but out-for-delivery is driven by
    # status change, not ship age: it must still be notified (the old shipped_before floor hid it).
    fgid = await _seed(1010, days_ago=1)
    _ad2ship(monkeypatch, {"AWB1010": _tracking("out_for_delivery", TODAY)})
    result = await run_proactive_shipping(get_container())
    assert result["out_for_delivery"] == 1
    assert _payload(f"fulfillment_out_for_delivery:{fgid}")["template"] == "order_out_for_delivery"


async def test_recent_in_transit_newer_than_delay_window_is_not_flagged_delayed(
    monkeypatch: pytest.MonkeyPatch, sends: list[float]
) -> None:
    # The same 1-day-old shipment, still in transit with a fresh scan, must NOT be flagged delayed:
    # the delay window lives in is_delayed_in_transit, not in the candidate age bound.
    await _seed(1011, days_ago=1)
    _ad2ship(monkeypatch, {"AWB1011": _tracking("in_transit", TODAY)})
    result = await run_proactive_shipping(get_container())
    assert result["delayed"] == 0 and sends == []


async def test_delivered_or_rto_is_recorded_and_never_messaged(
    monkeypatch: pytest.MonkeyPatch, sends: list[float]
) -> None:
    delivered, rto = await _seed(1005), await _seed(1006)
    _ad2ship(
        monkeypatch,
        {
            "AWB1005": _tracking("delivered", TODAY),
            "AWB1006": _tracking("rto_in_transit", TODAY),
        },
    )
    result = await run_proactive_shipping(get_container())
    assert result["settled"] == 2 and sends == []
    for fgid, expected in ((delivered, "delivered"), (rto, "rto")):
        state = await get_container().ingest.get_fulfillment_notify_state(fgid)
        assert state is not None and state.shipment_status == expected


async def test_unreadable_tracking_sends_nothing(
    monkeypatch: pytest.MonkeyPatch, sends: list[float]
) -> None:
    await _seed(1007)
    _ad2ship(monkeypatch, {"AWB1007": None})
    result = await run_proactive_shipping(get_container())
    assert result["unreadable"] == 1 and sends == []


async def test_one_failing_row_does_not_stop_the_batch(
    monkeypatch: pytest.MonkeyPatch, sends: list[float]
) -> None:
    await _seed(1008)
    await _seed(1009)
    _ad2ship(
        monkeypatch,
        {
            "AWB1008": _tracking("in_transit", TODAY - timedelta(days=5)),
            "AWB1009": _tracking("in_transit", TODAY - timedelta(days=5)),
        },
    )
    store = get_container().ingest
    real = store.get_mirrored_order

    async def flaky(gid: str) -> Order | None:
        if gid.endswith("/1008"):
            raise RuntimeError("db blip")
        return await real(gid)

    monkeypatch.setattr(store, "get_mirrored_order", flaky)
    result = await run_proactive_shipping(get_container())
    assert result["errors"] == 1 and result["delayed"] == 1


def test_job_is_registered() -> None:
    from app.jobs.router import JOBS

    assert "proactive_shipping" in JOBS


async def _v2_on() -> None:
    c = get_container()
    await c.config.set_plain("templates_v2", "on")
    await c.config.set_plain("template_fallback_image_url", "https://cdn.example.com/fb.jpg")


async def test_v2_delayed_sends_v2_delayed_with_awb(
    monkeypatch: pytest.MonkeyPatch, sends: list[float]
) -> None:
    await _v2_on()
    fgid = await _seed(1020)
    _ad2ship(monkeypatch, {"AWB1020": _tracking("in_transit", TODAY - timedelta(days=3))})
    await run_proactive_shipping(get_container())
    params = _payload(f"fulfillment_delayed_in_transit:{fgid}")
    assert params["template"] == "v2_delayed"
    assert params["language"] == "en"
    assert params["body_params"] == {
        "customer_name": "-",
        "order_id": "tavas1020",
        "courier_name": "Delhivery",
    }
    assert params["url_suffix"] == "AWB1020"
    assert "image_url" not in params


async def test_v2_out_for_delivery_sweep_uses_fallback_image_and_awb(
    monkeypatch: pytest.MonkeyPatch, sends: list[float]
) -> None:
    await _v2_on()
    fgid = await _seed(1021)
    _ad2ship(monkeypatch, {"AWB1021": _tracking("out_for_delivery", TODAY)})
    await run_proactive_shipping(get_container())
    params = _payload(f"fulfillment_out_for_delivery:{fgid}")
    assert params["template"] == "v2_out_for_delivery"
    assert params["body_params"]["payment_line"] == (  # type: ignore[index]
        "Already paid, nothing to pay at delivery"
    )
    assert params["url_suffix"] == "AWB1021"
    assert params["image_url"] == "https://cdn.example.com/fb.jpg"


async def test_v2_sweep_uses_stored_hindi_language(
    monkeypatch: pytest.MonkeyPatch, sends: list[float]
) -> None:
    await _v2_on()
    await get_container().ingest.set_customer_language(PHONE, "hi")
    fgid = await _seed(1022)
    _ad2ship(monkeypatch, {"AWB1022": _tracking("in_transit", TODAY - timedelta(days=3))})
    await run_proactive_shipping(get_container())
    params = _payload(f"fulfillment_delayed_in_transit:{fgid}")
    assert params["template"] == "v2_delayed"
    assert params["language"] == "hi"


async def test_v2_sweep_without_awb_falls_back_to_v1(
    monkeypatch: pytest.MonkeyPatch, sends: list[float]
) -> None:
    await _v2_on()
    fgid = await _seed(1023)
    store = get_container().ingest
    await store.upsert_fulfillment(
        "gid://shopify/Order/1023",
        Fulfillment(
            gid=fgid,
            status="success",
            tracking_company="Delhivery",
            tracking_number="   ",
            tracking_url=None,
            created_at=(NOW - timedelta(days=5)).isoformat(),
        ),
    )
    cand = TransitCandidate(
        fulfillment_gid=fgid,
        order_gid="gid://shopify/Order/1023",
        tracking_number="   ",
        shipped_at=NOW - timedelta(days=5),
    )
    assert await _notify(get_container(), cand, KIND_DELAYED, TEMPLATE_NAME_DELAYED)
    assert (
        _payload(f"fulfillment_delayed_in_transit:{fgid}")["template"] == "order_delayed_in_transit"
    )


async def _seed_order_created(n: int, image: str) -> None:
    from app.store.base import OutboundDraft

    await get_container().ingest.enqueue_outbound(
        OutboundDraft(
            dedupe_key=f"order_created:gid://shopify/Order/{n}",
            kind="order_created",
            phone_e164=PHONE,
            payload_json=json.dumps({"template": "v2_cod", "image_url": image}),
        )
    )


async def test_v2_out_for_delivery_sweep_reuses_order_created_image(
    monkeypatch: pytest.MonkeyPatch, sends: list[float]
) -> None:
    await _v2_on()
    fgid = await _seed(1024)
    await _seed_order_created(1024, "https://cdn.shopify.com/kurta.jpg")
    _ad2ship(monkeypatch, {"AWB1024": _tracking("out_for_delivery", TODAY)})
    await run_proactive_shipping(get_container())
    params = _payload(f"fulfillment_out_for_delivery:{fgid}")
    assert params["image_url"] == "https://cdn.shopify.com/kurta.jpg"


async def test_v2_out_for_delivery_sweep_non_https_stored_image_uses_fallback(
    monkeypatch: pytest.MonkeyPatch, sends: list[float]
) -> None:
    await _v2_on()
    fgid = await _seed(1025)
    await _seed_order_created(1025, "http://insecure.example.com/x.jpg")
    _ad2ship(monkeypatch, {"AWB1025": _tracking("out_for_delivery", TODAY)})
    await run_proactive_shipping(get_container())
    params = _payload(f"fulfillment_out_for_delivery:{fgid}")
    assert params["image_url"] == "https://cdn.example.com/fb.jpg"


async def test_v2_out_for_delivery_sweep_with_an_absurd_amount_falls_back_to_v1(
    monkeypatch: pytest.MonkeyPatch, sends: list[float]
) -> None:
    await _v2_on()
    fgid = await _seed(1030)
    store = get_container().ingest
    order_gid = "gid://shopify/Order/1030"
    store.orders[order_gid] = replace(  # type: ignore[attr-defined]
        store.orders[order_gid],  # type: ignore[attr-defined]
        total=Money(amount="99999999999", currency="INR"),
    )
    _ad2ship(monkeypatch, {"AWB1030": _tracking("out_for_delivery", TODAY)})
    await run_proactive_shipping(get_container())
    params = _payload(f"fulfillment_out_for_delivery:{fgid}")
    assert params["template"] == "order_out_for_delivery"
