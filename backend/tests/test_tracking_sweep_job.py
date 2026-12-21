"""tracking_sweep: hourly ad2ship poll that drives in-city, out-for-delivery, delayed and RTO."""

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from app.admin.controls import AdminControls, save_controls
from app.core.transit_delay import ist_today
from app.deps import get_container, reset_container
from app.jobs import tracking_sweep
from app.jobs.tracking_sweep import run_tracking_sweep
from app.shopify.ad2ship import Ad2shipTracking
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


def _ad2ship(
    monkeypatch: pytest.MonkeyPatch, by_awb: dict[str, Ad2shipTracking | None]
) -> list[str]:
    fetched: list[str] = []

    async def fake_fetch(http: object, awb: str, *, timeout: float = 4.0) -> Ad2shipTracking | None:
        fetched.append(awb)
        return by_awb.get(awb)

    monkeypatch.setattr("app.jobs.tracking_sweep.fetch_tracking", fake_fetch)
    return fetched


def _keys() -> list[str]:
    return sorted(get_container().ingest.outbound)  # type: ignore[attr-defined]


def _payload(key: str) -> dict[str, object]:
    return json.loads(get_container().ingest.outbound[key].payload_json)  # type: ignore[attr-defined]


async def test_runs_without_any_switch(monkeypatch: pytest.MonkeyPatch, sends: list[float]) -> None:
    _, fgid = await seed_fulfillment(2001)
    _ad2ship(monkeypatch, {"AWB2001": tracking("out_for_delivery", scan_on=TODAY)})
    result = await run_tracking_sweep(get_container())
    assert result["out_for_delivery"] == 1
    assert _payload(f"fulfillment_out_for_delivery:{fgid}")["template"] == "v2_out_for_delivery"


async def test_in_city_then_out_for_delivery_each_message_once(
    monkeypatch: pytest.MonkeyPatch, sends: list[float]
) -> None:
    _, fgid = await seed_fulfillment(2002, city="Ahmedabad")
    by_awb = {"AWB2002": tracking("in_transit", scan_on=TODAY, city="Ahmedabad Hub")}
    _ad2ship(monkeypatch, by_awb)
    c = get_container()
    assert (await run_tracking_sweep(c))["in_city"] == 1
    # Re-check is gated by the 50 minute window: age the stored check, then sweep again.
    by_awb["AWB2002"] = tracking("out_for_delivery", scan_on=TODAY, city="Ahmedabad")
    await c.ingest.set_fulfillment_shipment_status(
        fgid, "in_city", checked_at=NOW - timedelta(hours=2)
    )
    assert (await run_tracking_sweep(c))["out_for_delivery"] == 1
    assert _keys() == [
        f"fulfillment_in_city:{fgid}",
        f"fulfillment_out_for_delivery:{fgid}",
    ]


async def test_a_recently_checked_parcel_is_not_fetched_again(
    monkeypatch: pytest.MonkeyPatch, sends: list[float]
) -> None:
    await seed_fulfillment(2003)
    fetched = _ad2ship(monkeypatch, {"AWB2003": tracking("in_transit", scan_on=TODAY)})
    c = get_container()
    await run_tracking_sweep(c)
    again = await run_tracking_sweep(c)
    assert fetched == ["AWB2003"] and again["checked"] == 0


async def test_rto_is_messaged_and_recorded(
    monkeypatch: pytest.MonkeyPatch, sends: list[float]
) -> None:
    _, fgid = await seed_fulfillment(2004)
    _ad2ship(
        monkeypatch,
        {"AWB2004": tracking("rto_in_transit", scan_on=TODAY, remark="Address not found")},
    )
    result = await run_tracking_sweep(get_container())
    assert result["rto"] == 1 and result["settled"] == 1
    assert _payload(f"fulfillment_rto:{fgid}")["body_params"]["rto_reason"] == (  # type: ignore[index]
        "the address could not be found"
    )
    state = await get_container().ingest.get_fulfillment_notify_state(fgid)
    assert state is not None and state.shipment_status == "rto"


async def test_delivered_is_recorded_and_never_messaged(
    monkeypatch: pytest.MonkeyPatch, sends: list[float]
) -> None:
    _, fgid = await seed_fulfillment(2005)
    _ad2ship(monkeypatch, {"AWB2005": tracking("delivered", scan_on=TODAY)})
    result = await run_tracking_sweep(get_container())
    assert result["settled"] == 1 and _keys() == [] and sends == []


async def test_old_events_are_recorded_silently_on_the_first_run(
    monkeypatch: pytest.MonkeyPatch, sends: list[float]
) -> None:
    await seed_fulfillment(2006)
    await seed_fulfillment(2007)
    _ad2ship(
        monkeypatch,
        {
            "AWB2006": tracking("out_for_delivery", scan_on=TODAY - timedelta(days=6)),
            "AWB2007": tracking("rto_in_transit", scan_on=TODAY - timedelta(days=20)),
        },
    )
    result = await run_tracking_sweep(get_container())
    assert result["out_for_delivery"] == 0 and result["rto"] == 0
    assert _keys() == [] and sends == []


async def test_no_scan_for_n_days_sends_the_delayed_message_once(
    monkeypatch: pytest.MonkeyPatch, sends: list[float]
) -> None:
    _, fgid = await seed_fulfillment(2008)
    _ad2ship(monkeypatch, {"AWB2008": tracking("in_transit", scan_on=TODAY - timedelta(days=3))})
    c = get_container()
    assert (await run_tracking_sweep(c))["delayed"] == 1
    assert _payload(f"fulfillment_delayed_in_transit:{fgid}")["template"] == "v2_delayed"
    await c.ingest.set_fulfillment_shipment_status(
        fgid, "in_transit", checked_at=NOW - timedelta(hours=2)
    )
    assert (await run_tracking_sweep(c))["delayed"] == 0  # same key: no second message
    assert sends == [4.0]


async def test_a_fresh_scan_is_not_delayed(
    monkeypatch: pytest.MonkeyPatch, sends: list[float]
) -> None:
    await seed_fulfillment(2009)
    _ad2ship(monkeypatch, {"AWB2009": tracking("in_transit", scan_on=TODAY)})
    result = await run_tracking_sweep(get_container())
    assert result["delayed"] == 0 and sends == []


async def test_unreadable_tracking_is_stamped_and_not_refetched_until_the_window(
    monkeypatch: pytest.MonkeyPatch, sends: list[float]
) -> None:
    _, fgid = await seed_fulfillment(2010)
    fetched = _ad2ship(monkeypatch, {"AWB2010": None})
    c = get_container()
    result = await run_tracking_sweep(c)
    assert result["unreadable"] == 1 and sends == []
    # checked_at was stamped even though nothing was readable, so a second run inside the 50 min
    # recheck window does NOT re-fetch it (it no longer starves real parcels), and the status is
    # left untouched.
    again = await run_tracking_sweep(c)
    assert again["checked"] == 0 and fetched == ["AWB2010"]
    state = await c.ingest.get_fulfillment_notify_state(fgid)
    assert state is not None and state.shipment_status is None
    # After the recheck window elapses it IS retried.
    await c.ingest.touch_tracking_checked(fgid, NOW - timedelta(hours=2))
    third = await run_tracking_sweep(c)
    assert third["checked"] == 1 and fetched == ["AWB2010", "AWB2010"]


async def test_one_failing_row_does_not_stop_the_run(
    monkeypatch: pytest.MonkeyPatch, sends: list[float]
) -> None:
    await seed_fulfillment(2011)
    await seed_fulfillment(2012)

    async def flaky(http: object, awb: str, *, timeout: float = 4.0) -> Ad2shipTracking | None:
        if awb == "AWB2011":
            raise RuntimeError("boom")
        return tracking("out_for_delivery", scan_on=TODAY)

    monkeypatch.setattr("app.jobs.tracking_sweep.fetch_tracking", flaky)
    result = await run_tracking_sweep(get_container())
    assert result["errors"] == 1 and result["out_for_delivery"] == 1


async def test_rows_past_the_time_budget_roll_into_the_next_run(
    monkeypatch: pytest.MonkeyPatch, sends: list[float]
) -> None:
    await seed_fulfillment(2013)
    await seed_fulfillment(2014)
    fetched = _ad2ship(
        monkeypatch,
        {
            "AWB2013": tracking("in_transit", scan_on=TODAY),
            "AWB2014": tracking("in_transit", scan_on=TODAY),
        },
    )
    monkeypatch.setattr(tracking_sweep, "_TIME_BUDGET_SECONDS", 0.0)
    result = await run_tracking_sweep(get_container())
    assert result["skipped"] == 2 and result["checked"] == 2 and fetched == []
    monkeypatch.setattr(tracking_sweep, "_TIME_BUDGET_SECONDS", 120.0)
    again = await run_tracking_sweep(get_container())
    assert again["skipped"] == 0 and sorted(fetched) == ["AWB2013", "AWB2014"]


async def test_send_mode_off_keeps_the_row_queued(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await save_controls(get_container().config, AdminControls(send_mode="off"))
    _, fgid = await seed_fulfillment(2015)
    _ad2ship(monkeypatch, {"AWB2015": tracking("out_for_delivery", scan_on=TODAY)})
    await run_tracking_sweep(get_container())
    meta = get_container().ingest._outbound_meta  # type: ignore[attr-defined]
    assert meta[f"fulfillment_out_for_delivery:{fgid}"].state == "queued"


def _spy_flag(monkeypatch: pytest.MonkeyPatch, *, raises: bool = False) -> list[str]:
    flagged: list[str] = []

    async def fake_flag(c: object, order_gid: str, now: datetime) -> bool:
        flagged.append(order_gid)
        if raises:
            raise RuntimeError("flag blew up")
        return True

    monkeypatch.setattr("app.jobs.tracking_sweep.flag_address_failure", fake_flag)
    return flagged


async def test_an_address_failure_scan_flags_the_order_exactly_once(
    monkeypatch: pytest.MonkeyPatch, sends: list[float]
) -> None:
    ogid, _ = await seed_fulfillment(2011)
    await seed_fulfillment(2012)
    _ad2ship(
        monkeypatch,
        {
            "AWB2011": tracking("in_transit", scan_on=TODAY, remark="Incorrect address"),
            "AWB2012": tracking("in_transit", scan_on=TODAY, remark="Customer refused"),
        },
    )
    flagged = _spy_flag(monkeypatch)
    result = await run_tracking_sweep(get_container())
    assert flagged == [ogid] and result["errors"] == 0 and result["checked"] == 2


async def test_the_address_rule_also_reads_the_last_scan_when_there_is_no_remark(
    monkeypatch: pytest.MonkeyPatch, sends: list[float]
) -> None:
    ogid, _ = await seed_fulfillment(2013)
    _ad2ship(
        monkeypatch,
        {"AWB2013": replace(tracking("in_transit", scan_on=TODAY), last_scan="Address not found")},
    )
    flagged = _spy_flag(monkeypatch)
    await run_tracking_sweep(get_container())
    assert flagged == [ogid]


async def test_a_raising_address_flag_does_not_fail_the_row(
    monkeypatch: pytest.MonkeyPatch, sends: list[float], caplog: pytest.LogCaptureFixture
) -> None:
    _, fgid = await seed_fulfillment(2014)
    _ad2ship(
        monkeypatch,
        {"AWB2014": tracking("rto_in_transit", scan_on=TODAY, remark="Address not found")},
    )
    flagged = _spy_flag(monkeypatch, raises=True)
    with caplog.at_level("WARNING"):
        result = await run_tracking_sweep(get_container())
    assert len(flagged) == 1
    assert result["errors"] == 0 and result["rto"] == 1 and result["settled"] == 1
    assert _payload(f"fulfillment_rto:{fgid}")["template"]
    assert "RuntimeError" in caplog.text and "flag blew up" not in caplog.text
