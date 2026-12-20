"""apply_tracking_status: record the status, message once on the first fresh arrival."""

import json
from datetime import UTC, datetime, timedelta

import pytest

from app.admin.controls import AdminControls, save_controls
from app.core.transit_delay import ist_today
from app.deps import get_container, reset_container
from app.jobs.tracking_apply import TrackingTarget, apply_tracking_status, send_status_message
from tests.tracking_helpers import seed_fulfillment, tracking

NOW = datetime.now(UTC)
TODAY = ist_today(NOW)


@pytest.fixture(autouse=True)
async def _fresh(master_key: str, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("APP_MASTER_KEY", master_key)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    reset_container()
    await save_controls(get_container().config, AdminControls(send_mode="live"))
    yield
    reset_container()


@pytest.fixture
def sends(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    budgets: list[float] = []

    async def spy(c: object, outbound_id: int | None, timeout: float = 3.0) -> None:
        budgets.append(timeout)

    monkeypatch.setattr("app.channels.shopify_webhook.send_inline_outbound", spy)
    return budgets


def _target(n: int) -> TrackingTarget:
    return TrackingTarget(f"gid://shopify/Fulfillment/{n}", f"gid://shopify/Order/{n}", f"AWB{n}")


def _payload(key: str) -> dict[str, object]:
    return json.loads(get_container().ingest.outbound[key].payload_json)  # type: ignore[attr-defined]


def _keys() -> list[str]:
    return list(get_container().ingest.outbound)  # type: ignore[attr-defined]


async def test_fresh_in_city_scan_is_stored_and_messaged_once(sends: list[float]) -> None:
    _, fgid = await seed_fulfillment(1, city="Ahmedabad")
    snap = tracking("in_transit", scan_on=TODAY, city="Ahmedabad Hub", expected="Dec 20, 2026")
    first = await apply_tracking_status(get_container(), _target(1), snap, now=NOW)
    assert (first.status, first.notified) == ("in_city", "fulfillment_in_city")
    payload = _payload(f"fulfillment_in_city:{fgid}")
    assert payload["template"] == "v2_in_city"
    assert payload["body_params"] == {  # type: ignore[comparison-overlap]
        "customer_name": "Suman B",
        "order_id": "tavas1",
        "city_name": "Ahmedabad",
        "delivery_date": "Dec 20, 2026",
    }
    assert payload["url_suffix"] == "AWB1"
    assert sends == [4.0]
    again = await apply_tracking_status(get_container(), _target(1), snap, now=NOW)
    assert (again.status, again.notified) == ("in_city", None)
    assert sends == [4.0] and len(_keys()) == 1


async def test_a_stale_scan_is_recorded_silently(sends: list[float]) -> None:
    await seed_fulfillment(2, city="Ahmedabad")
    snap = tracking("in_transit", scan_on=TODAY - timedelta(days=3), city="Ahmedabad")
    result = await apply_tracking_status(get_container(), _target(2), snap, now=NOW)
    assert (result.status, result.notified) == ("in_city", None)
    assert _keys() == [] and sends == []


async def test_surat_bound_in_transit_scan_writes_no_in_city_row(sends: list[float]) -> None:
    # Surat is the fixed origin (owner, 2026-12-20): a fresh scan in a Surat-bound parcel's own
    # city is the origin scan, so the status stays in_transit and no in-city message fires.
    await seed_fulfillment(12, city="Surat")
    snap = tracking("in_transit", scan_on=TODAY, city="Surat Hub", expected="Dec 20, 2026")
    result = await apply_tracking_status(get_container(), _target(12), snap, now=NOW)
    assert (result.status, result.notified) == ("in_transit", None)
    assert _keys() == [] and sends == []


async def test_a_missing_scan_date_is_not_fresh(sends: list[float]) -> None:
    await seed_fulfillment(3)
    result = await apply_tracking_status(
        get_container(), _target(3), tracking("out_for_delivery", scan_on=None), now=NOW
    )
    assert (result.status, result.notified) == ("out_for_delivery", None)
    assert _keys() == []


async def test_a_refreshed_same_status_does_not_message_again(sends: list[float]) -> None:
    # Owner decision B: a proactive message fires only when the stored status MOVES UP in this call.
    _, fgid = await seed_fulfillment(4)
    # A stale out-for-delivery scan is recorded silently (no message).
    stale = tracking("out_for_delivery", scan_on=TODAY - timedelta(days=3))
    first = await apply_tracking_status(get_container(), _target(4), stale, now=NOW)
    assert (first.status, first.notified) == ("out_for_delivery", None)
    assert _keys() == []
    # A later FRESH scan at the SAME status must NOT message: the status did not move.
    fresh = tracking("out_for_delivery", scan_on=TODAY)
    second = await apply_tracking_status(get_container(), _target(4), fresh, now=NOW)
    assert (second.status, second.notified) == ("out_for_delivery", None)
    assert _keys() == []


async def test_a_status_already_recorded_elsewhere_is_not_remessaged(sends: list[float]) -> None:
    # The Shopify webhook records out_for_delivery and enqueues its own message; a subsequent sweep
    # that sees the same status must not message a second time.
    _, fgid = await seed_fulfillment(41)
    store = get_container().ingest
    await store.set_fulfillment_shipment_status(fgid, "out_for_delivery")
    fresh = tracking("out_for_delivery", scan_on=TODAY)
    result = await apply_tracking_status(get_container(), _target(41), fresh, now=NOW)
    assert (result.status, result.notified) == ("out_for_delivery", None)
    assert _keys() == []


async def test_city_mismatch_sends_no_in_city_message(sends: list[float]) -> None:
    await seed_fulfillment(5, city="Surat")
    snap = tracking("in_transit", scan_on=TODAY, city="Mumbai")
    result = await apply_tracking_status(get_container(), _target(5), snap, now=NOW)
    assert (result.status, result.notified) == ("in_transit", None)
    assert _keys() == []


async def test_a_lower_status_is_held_and_sends_nothing(sends: list[float]) -> None:
    _, fgid = await seed_fulfillment(6, city="Surat")
    store = get_container().ingest
    await store.set_fulfillment_shipment_status(fgid, "out_for_delivery")
    snap = tracking("in_transit", scan_on=TODAY, city="Surat")
    result = await apply_tracking_status(get_container(), _target(6), snap, now=NOW)
    assert (result.status, result.notified) == ("out_for_delivery", None)
    assert _keys() == []


async def test_rto_message_carries_the_reason_in_both_languages(sends: list[float]) -> None:
    _, fgid = await seed_fulfillment(7)
    snap = tracking("rto_in_transit", scan_on=TODAY, remark="Customer refused to accept")
    result = await apply_tracking_status(get_container(), _target(7), snap, now=NOW)
    assert (result.status, result.notified) == ("rto", "fulfillment_rto")
    payload = _payload(f"fulfillment_rto:{fgid}")
    assert payload["template"] == "v2_rto"
    assert payload["body_params"]["rto_reason"] == "the delivery was refused"  # type: ignore[index]
    assert payload["body_params_hi"]["rto_reason"] == "डिलीवरी लेने से मना कर दिया गया"  # type: ignore[index]
    assert "url_suffix" not in payload


async def test_delivered_is_recorded_and_never_messaged(sends: list[float]) -> None:
    _, fgid = await seed_fulfillment(8)
    result = await apply_tracking_status(
        get_container(), _target(8), tracking("delivered", scan_on=TODAY), now=NOW
    )
    assert (result.status, result.notified) == ("delivered", None)
    assert _keys() == []


async def test_cancelled_order_gets_no_message(sends: list[float]) -> None:
    order_gid, _ = await seed_fulfillment(9)
    store = get_container().ingest
    from dataclasses import replace

    store.orders[order_gid] = replace(  # type: ignore[attr-defined]
        store.orders[order_gid],  # type: ignore[attr-defined]
        cancelled_at="2026-12-17T00:00:00Z",
    )
    result = await apply_tracking_status(
        get_container(), _target(9), tracking("rto", scan_on=TODAY), now=NOW
    )
    assert result.notified is None and _keys() == []


async def test_unreadable_status_anomaly_stamps_checked_at_but_no_status(
    sends: list[float],
) -> None:
    _, fgid = await seed_fulfillment(10)
    result = await apply_tracking_status(
        get_container(), _target(10), tracking("failure", scan_on=TODAY), now=NOW
    )
    assert result.status is None and result.notified is None
    # checked_at is stamped so the sweep stops re-fetching this anomaly every hour, but the
    # shipment_status ladder is left untouched (nothing usable was derived).
    store = get_container().ingest
    order = await store.get_mirrored_order("gid://shopify/Order/10")
    assert order is not None
    (fulfillment,) = order.fulfillments
    assert fulfillment.shipment_status is None
    assert fulfillment.tracking_checked_at == NOW.isoformat()


async def test_send_status_message_skips_an_existing_row(sends: list[float]) -> None:
    await seed_fulfillment(11)
    snap = tracking("rto_in_transit", scan_on=TODAY)
    c = get_container()
    assert await send_status_message(c, _target(11), "fulfillment_rto", snap) is True
    assert await send_status_message(c, _target(11), "fulfillment_rto", snap) is False
