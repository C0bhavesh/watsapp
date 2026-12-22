"""The owner-run one-time pincode re-check of existing open orders."""

import inspect
from datetime import datetime, timedelta

import pytest

from app.deps import Container, reset_container
from app.jobs.pincode_backfill import run_pincode_backfill
from app.jobs.pincode_check import check_order, run_pincode_sweep
from tests.test_pincode_check_job import (
    GID,
    GID2,
    NOW,
    FakeShopify,
    _address,
    _order,
    _seed,
    _state,
)

GID3 = "gid://shopify/Order/3"
OLD = NOW - timedelta(hours=49)
BAD = {"shipping_address": _address(zip="123")}  # invalid pincode: a hard flag


class Alerts:
    def __init__(self, outcomes: list[str] | None = None, *, boom: bool = False) -> None:
        self.texts: list[str] = []
        self.outcomes = outcomes or []
        self.boom = boom

    async def __call__(self, c: object, cfg: object, controls: object, text: str) -> str:
        self.texts.append(text)
        if self.boom:
            raise OSError("net")
        return self.outcomes.pop(0) if self.outcomes else "sent"


@pytest.fixture(autouse=True)
async def _fresh(master_key: str, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("APP_MASTER_KEY", master_key)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    reset_container()
    yield
    reset_container()


@pytest.fixture
def alerts(monkeypatch: pytest.MonkeyPatch) -> Alerts:
    fake = Alerts()
    monkeypatch.setattr("app.jobs.pincode_backfill.alert_owner_text", fake)
    # The per-order alert path must never fire during a backfill.
    monkeypatch.setattr("app.jobs.pincode_check.alert_owner_text", _must_not_run)
    return fake


async def _must_not_run(*args: object) -> str:
    raise AssertionError("per-order alert fired during a backfill")


def _age(c: Container, *gids: str, created: datetime = OLD) -> None:
    for gid in gids:
        c.ingest._mapping_created_at[gid] = created  # type: ignore[attr-defined]


def _named(gid: str, name: str, **overrides: object):  # type: ignore[no-untyped-def]
    return _order(gid, name=name, **overrides)


async def test_only_old_unchecked_orders_are_processed(alerts: Alerts) -> None:
    shopify = FakeShopify({GID: _order(), GID2: _order(GID2), GID3: _order(GID3)})
    c = await _seed(GID, GID2, GID3, shopify=shopify)
    _age(c, GID)  # old, unchecked: processed
    _age(c, GID2, created=NOW - timedelta(hours=47))  # inside the sweep window: left alone
    _age(c, GID3)
    await c.ingest.record_pincode_check(GID3, "ok", NOW, None)  # old but already checked
    result = await run_pincode_backfill(c, NOW, pause=0)
    assert result == {"checked": 1, "ok": 1, "flagged": 0, "skipped": 0, "errors": 0}
    assert _state(c).status == "ok"
    assert GID2 not in c.ingest._pincode  # type: ignore[attr-defined]


async def test_exactly_48_hours_old_belongs_to_the_sweep_not_the_backfill(
    alerts: Alerts,
) -> None:
    c = await _seed(shopify=FakeShopify({GID: _order()}))
    _age(c, GID, created=NOW - timedelta(hours=48))  # sweep window is created >= now-48h
    assert (await run_pincode_backfill(c, NOW, pause=0))["checked"] == 0
    assert (await run_pincode_sweep(c, NOW))["due"] == 1


async def test_one_second_past_48_hours_belongs_to_the_backfill_not_the_sweep(
    alerts: Alerts,
) -> None:
    c = await _seed(shopify=FakeShopify({GID: _order()}))
    _age(c, GID, created=NOW - timedelta(hours=48, seconds=1))
    assert (await run_pincode_sweep(c, NOW))["due"] == 0
    assert (await run_pincode_backfill(c, NOW, pause=0))["checked"] == 1


async def test_flagged_orders_are_tagged_claimed_and_summarised_once(alerts: Alerts) -> None:
    shopify = FakeShopify(
        {
            GID: _named(GID, "#1001", **BAD),
            GID2: _named(GID2, "#1002", **BAD),
            GID3: _named(GID3, "#1003"),
        }
    )
    c = await _seed(GID, GID2, GID3, shopify=shopify)
    _age(c, GID, GID2, GID3)
    result = await run_pincode_backfill(c, NOW, pause=0)
    assert result == {"checked": 3, "ok": 1, "flagged": 2, "skipped": 0, "errors": 0}
    assert sorted(g for g, _ in shopify.added) == [GID, GID2]  # tagged
    assert _state(c).alerted_at == NOW and _state(c, GID2).alerted_at == NOW  # claimed
    assert len(alerts.texts) == 1
    text = alerts.texts[0]
    assert "\n" not in text
    assert text.startswith("Thetavas bot: pincode re-check of open orders: 3 checked, 2 flagged")
    assert "#1001" in text and "#1002" in text and "#1003" not in text
    # idempotent: a second backfill finds nothing, and the sweep leaves them alone too
    tagged = len(shopify.added)
    assert await run_pincode_backfill(c, NOW, pause=0) == dict.fromkeys(
        ("checked", "ok", "flagged", "skipped", "errors"), 0
    )
    assert (await run_pincode_sweep(c, NOW))["due"] == 0
    assert len(shopify.added) == tagged and len(alerts.texts) == 1


async def test_a_later_sweep_cannot_alert_a_backfilled_order(alerts: Alerts) -> None:
    c = await _seed(shopify=FakeShopify({GID: _named(GID, "#1001", **BAD)}))
    _age(c, GID)
    await run_pincode_backfill(c, NOW, pause=0)
    # even if the check were cleared, the claim is still held so no per-order alert can go out
    assert await c.ingest.claim_pincode_alert(GID, NOW) is False


async def test_no_warning_due_time_is_recorded(alerts: Alerts) -> None:
    c = await _seed(shopify=FakeShopify({GID: _named(GID, "#1001", **BAD)}))  # COD, hard flag
    _age(c, GID)
    await run_pincode_backfill(c, NOW, pause=0)
    assert _state(c).status == "invalid"
    assert _state(c).warn_due_at is None


async def test_summary_lists_at_most_20_names_but_counts_all(alerts: Alerts) -> None:
    gids = [f"gid://shopify/Order/{100 + i}" for i in range(25)]
    shopify = FakeShopify({g: _named(g, f"#{2000 + i}", **BAD) for i, g in enumerate(gids)})
    c = await _seed(*gids, shopify=shopify)
    _age(c, *gids)
    result = await run_pincode_backfill(c, NOW, pause=0)
    assert result["flagged"] == 25 and result["checked"] == 25
    assert len(alerts.texts) == 1
    text = alerts.texts[0]
    assert "25 flagged" in text
    assert text.count("#") == 20  # exactly the first 20 names are listed


async def test_cancelled_and_dispatched_are_skipped(alerts: Alerts) -> None:
    shopify = FakeShopify(
        {
            GID: _order(cancelled_at="2026-12-20T00:00:00Z", **BAD),
            GID2: _order(GID2, fulfillment_status="FULFILLED", **BAD),
        }
    )
    c = await _seed(GID, GID2, shopify=shopify)
    _age(c, GID, GID2)
    result = await run_pincode_backfill(c, NOW, pause=0)
    assert result == {"checked": 2, "ok": 0, "flagged": 0, "skipped": 2, "errors": 0}
    assert shopify.added == [] and alerts.texts == []
    assert _state(c).status == "skipped" and _state(c, GID2).status == "skipped"


async def test_a_raising_row_is_gave_up_counted_and_the_loop_finishes(alerts: Alerts) -> None:
    shopify = FakeShopify(
        {GID: ValueError("bad"), GID2: _named(GID2, "#1002", **BAD), GID3: _order(GID3)}
    )
    c = await _seed(GID, GID2, GID3, shopify=shopify)
    _age(c, GID, GID2, GID3)
    result = await run_pincode_backfill(c, NOW, pause=0)
    assert result == {"checked": 2, "ok": 1, "flagged": 1, "skipped": 0, "errors": 1}
    assert _state(c).status == "gave_up"
    assert len(alerts.texts) == 1 and "1 flagged" in alerts.texts[0]


async def test_zero_flagged_sends_no_alert(alerts: Alerts) -> None:
    c = await _seed(shopify=FakeShopify({GID: _order()}))
    _age(c, GID)
    assert (await run_pincode_backfill(c, NOW, pause=0))["ok"] == 1
    assert alerts.texts == []


async def test_summary_alert_failure_is_counted_not_raised(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = Alerts(boom=True)
    monkeypatch.setattr("app.jobs.pincode_backfill.alert_owner_text", fake)
    c = await _seed(shopify=FakeShopify({GID: _named(GID, "#1001", **BAD)}))
    _age(c, GID)
    result = await run_pincode_backfill(c, NOW, pause=0)
    assert result["flagged"] == 1 and result["errors"] == 1
    assert len(fake.texts) == 1


async def test_summary_alert_reporting_failed_is_counted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("app.jobs.pincode_backfill.alert_owner_text", Alerts(["failed"]))
    c = await _seed(shopify=FakeShopify({GID: _named(GID, "#1001", **BAD)}))
    _age(c, GID)
    assert (await run_pincode_backfill(c, NOW, pause=0))["errors"] == 1


async def test_suppressed_summary_is_not_an_error(alerts: Alerts) -> None:
    alerts.outcomes = ["suppressed"]
    c = await _seed(shopify=FakeShopify({GID: _named(GID, "#1001", **BAD)}))
    _age(c, GID)
    assert (await run_pincode_backfill(c, NOW, pause=0))["errors"] == 0


async def test_missing_whatsapp_config_suppresses_the_summary(alerts: Alerts) -> None:
    c = await _seed(shopify=FakeShopify({GID: _named(GID, "#1001", **BAD)}))
    await c.config.set_secret("whatsapp:access_token", "")
    _age(c, GID)
    result = await run_pincode_backfill(c, NOW, pause=0)
    assert result["flagged"] == 1 and result["errors"] == 0
    assert alerts.texts == []


async def test_a_row_that_stays_unchecked_does_not_spin_forever(
    alerts: Alerts, monkeypatch: pytest.MonkeyPatch
) -> None:
    c = await _seed(shopify=FakeShopify({GID: ValueError("bad")}))
    _age(c, GID)

    async def record_fails(*args: object) -> None:
        raise OSError("db down")

    monkeypatch.setattr(c.ingest, "record_pincode_check", record_fails)
    calls = 0
    real_find = c.ingest.find_unchecked_pincode

    async def counting_find(*args, **kwargs):  # type: ignore[no-untyped-def]
        nonlocal calls
        calls += 1
        assert calls < 10, "loop is spinning"
        return await real_find(*args, **kwargs)

    monkeypatch.setattr(c.ingest, "find_unchecked_pincode", counting_find)
    result = await run_pincode_backfill(c, NOW, pause=0)
    assert result["errors"] == 1 and result["checked"] == 0
    assert calls == 2  # one batch with the row, one batch with no unseen row => stop


async def test_batches_past_100_rows_are_all_processed(alerts: Alerts) -> None:
    gids = [f"gid://shopify/Order/{500 + i}" for i in range(103)]
    c = await _seed(*gids, shopify=FakeShopify({g: _order(g) for g in gids}))
    _age(c, *gids)
    result = await run_pincode_backfill(c, NOW, pause=0)
    assert result["ok"] == 103 and result["checked"] == 103


async def test_pause_defaults_to_a_fifth_of_a_second_and_sleeps_between_rows(
    alerts: Alerts, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert inspect.signature(run_pincode_backfill).parameters["pause"].default == 0.2
    slept: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        slept.append(seconds)

    monkeypatch.setattr("app.jobs.pincode_backfill.asyncio.sleep", fake_sleep)
    c = await _seed(GID, GID2, shopify=FakeShopify({GID: _order(), GID2: _order(GID2)}))
    _age(c, GID, GID2)
    await run_pincode_backfill(c, NOW)
    assert slept == [0.2, 0.2]


async def test_check_order_still_returns_just_the_status(alerts: Alerts) -> None:
    c = await _seed(shopify=FakeShopify({GID: _order()}))
    assert await check_order(c, GID, NOW, warn=False, alert=False) == "ok"


async def test_now_defaults_to_the_current_time(alerts: Alerts) -> None:
    c = await _seed(shopify=FakeShopify({GID: _order()}))
    _age(c, GID)
    assert (await run_pincode_backfill(c, pause=0))["ok"] == 1


def test_script_refuses_to_run_without_a_database(monkeypatch: pytest.MonkeyPatch) -> None:
    from scripts.backfill_pincode_check import main

    monkeypatch.delenv("DATABASE_URL", raising=False)
    with pytest.raises(SystemExit, match="DATABASE_URL"):
        main()


# --- F1: an empty directory flags nothing ---


async def test_an_empty_directory_exits_early_without_tagging_or_alerting(alerts: Alerts) -> None:
    shopify = FakeShopify({GID: _named(GID, "#1001", **BAD)})
    c = await _seed(shopify=shopify)
    await c.ingest.replace_pincode_directory([])
    _age(c, GID)
    result = await run_pincode_backfill(c, NOW, pause=0)
    assert result == {
        "checked": 0,
        "ok": 0,
        "flagged": 0,
        "skipped": 0,
        "errors": 0,
        "directory_empty": 1,
    }
    assert shopify.added == [] and alerts.texts == [] and shopify.calls == []
    assert GID not in c.ingest._pincode  # type: ignore[attr-defined]


async def test_directory_emptied_mid_backfill_stops_without_giving_up(
    alerts: Alerts, monkeypatch: pytest.MonkeyPatch
) -> None:
    shopify = FakeShopify({GID: _named(GID, "#1001", **BAD), GID2: _named(GID2, "#1002", **BAD)})
    c = await _seed(GID, GID2, shopify=shopify)
    _age(c, GID, GID2)
    answers = [True]

    async def loaded() -> bool:
        return answers.pop(0) if answers else False

    monkeypatch.setattr(c.ingest, "pincode_directory_loaded", loaded)
    result = await run_pincode_backfill(c, NOW, pause=0)
    assert result["directory_empty"] == 1 and result["checked"] == 0 and result["errors"] == 0
    assert len(shopify.calls) == 2  # the first row (fetch + authorised fetch), then stop
    assert GID not in c.ingest._pincode and GID2 not in c.ingest._pincode  # type: ignore[attr-defined]
    assert shopify.added == [] and alerts.texts == []


def test_backfill_shares_the_sweep_window() -> None:
    from app.jobs import pincode_backfill, pincode_check

    assert pincode_backfill.CHECK_WINDOW is pincode_check.CHECK_WINDOW
    assert not hasattr(pincode_backfill, "_WINDOW")


def test_script_says_clearly_when_the_directory_is_empty() -> None:
    from scripts.backfill_pincode_check import format_counts

    line = format_counts({"checked": 0, "errors": 0, "directory_empty": 1})
    assert line.startswith("pincode directory is empty")
    assert "nothing was checked" in line
    assert format_counts({"checked": 2, "errors": 0}) == "checked=2, errors=0"


async def test_an_unlisted_pincode_counts_as_flagged_without_a_warning(alerts: Alerts) -> None:
    # 395099 is absent from the directory but 395xxx is a Gujarat prefix: soft ``unlisted``.
    unlisted = {"shipping_address": _address(zip="395099")}
    shopify = FakeShopify({GID: _named(GID, "#1001", **unlisted), GID2: _named(GID2, "#1002")})
    c = await _seed(GID, GID2, shopify=shopify)
    _age(c, GID, GID2)
    result = await run_pincode_backfill(c, NOW, pause=0)
    assert result == {"checked": 2, "ok": 1, "flagged": 1, "skipped": 0, "errors": 0}
    assert shopify.added == [(GID, ["pincode-unlisted"])]
    assert _state(c).status == "unlisted"
    assert _state(c).warn_due_at is None
    assert _state(c).alerted_at == NOW  # claimed, so the sweep can never alert it later
    assert len(alerts.texts) == 1 and "#1001" in alerts.texts[0] and "#1002" not in alerts.texts[0]
