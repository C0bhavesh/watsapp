from datetime import UTC, datetime, timedelta

import httpx
import pytest

from app.admin import template_cache as tc
from app.channels.whatsapp_templates import MetaTemplateDef, TemplateFetchError
from app.config.crypto import SecretVault
from app.config.service import ConfigService
from app.store.memory import InMemoryConfigRepo

NOW = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)
HTTP = httpx.AsyncClient()


def _def(name: str = "order_shipped") -> MetaTemplateDef:
    return MetaTemplateDef(name=name, language="en", body="Hi {{1}}")


@pytest.fixture
def config(master_key: str) -> ConfigService:
    return ConfigService(InMemoryConfigRepo(), SecretVault(master_key))


async def _configure_whatsapp(config: ConfigService) -> None:
    for k in ("access_token", "app_secret", "verify_token"):
        await config.set_secret(f"whatsapp:{k}", "v")
    for k, v in (("phone_number_id", "1"), ("waba_id", "2"), ("api_version", "v23.0")):
        await config.set_plain(f"whatsapp:{k}", v)


class Fetcher:
    def __init__(self, result: object) -> None:
        self.result = result
        self.calls = 0

    async def __call__(self, http: httpx.AsyncClient, cfg: object) -> object:
        self.calls += 1
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


async def _seed(
    config: ConfigService,
    fetched_ago: timedelta,
    attempt_ago: timedelta | None = None,
    names: tuple[str, ...] = ("order_shipped",),
) -> None:
    snap = tc.CatalogSnapshot(
        templates={n: {"en": _def(n)} for n in names},
        fetched_at=NOW - fetched_ago,
        last_attempt_at=None if attempt_ago is None else NOW - attempt_ago,
    )
    await config.set_plain(tc.CATALOG_KEY, snap.to_json())


def test_snapshot_round_trip_and_corrupt_input() -> None:
    snap = tc.CatalogSnapshot(templates={"a": {"en": _def("a")}}, fetched_at=NOW)
    assert tc.CatalogSnapshot.from_json(snap.to_json()) == snap
    for raw in (None, "", "not json", "[]", '{"templates": 5}'):
        empty = tc.CatalogSnapshot.from_json(raw)
        assert empty.templates == {} and empty.fetched_at is None


async def test_first_call_fetches_and_stores(config: ConfigService, monkeypatch) -> None:
    await _configure_whatsapp(config)
    fetch = Fetcher({"order_shipped": {"en": _def()}})
    monkeypatch.setattr(tc, "fetch_template_catalog", fetch)
    cat = await tc.get_catalog(config, HTTP, {"order_shipped"}, now=NOW)
    assert "order_shipped" in cat and fetch.calls == 1
    stored = tc.CatalogSnapshot.from_json(await config.get_plain(tc.CATALOG_KEY))
    assert stored.fetched_at == NOW


async def test_fresh_cache_is_served_without_fetch(config: ConfigService, monkeypatch) -> None:
    await _configure_whatsapp(config)
    await _seed(config, fetched_ago=timedelta(hours=1))
    fetch = Fetcher({})
    monkeypatch.setattr(tc, "fetch_template_catalog", fetch)
    cat = await tc.get_catalog(config, HTTP, {"order_shipped"}, now=NOW)
    assert "order_shipped" in cat and fetch.calls == 0


async def test_ttl_expiry_refreshes(config: ConfigService, monkeypatch) -> None:
    await _configure_whatsapp(config)
    await _seed(config, fetched_ago=timedelta(hours=7))
    fetch = Fetcher({"fresh": {"en": _def("fresh")}})
    monkeypatch.setattr(tc, "fetch_template_catalog", fetch)
    cat = await tc.get_catalog(config, HTTP, {"order_shipped"}, now=NOW)
    assert set(cat) == {"fresh"} and fetch.calls == 1


async def test_miss_refreshes_at_most_hourly(config: ConfigService, monkeypatch) -> None:
    await _configure_whatsapp(config)
    fetch = Fetcher({"order_shipped": {"en": _def()}})
    monkeypatch.setattr(tc, "fetch_template_catalog", fetch)
    await _seed(config, fetched_ago=timedelta(minutes=30))
    await tc.get_catalog(config, HTTP, {"retired_one"}, now=NOW)
    assert fetch.calls == 0  # missed, but fetched < 1h ago
    await _seed(config, fetched_ago=timedelta(minutes=61))
    await tc.get_catalog(config, HTTP, {"retired_one"}, now=NOW)
    assert fetch.calls == 1


async def test_failure_serves_stale_and_throttles_retries(
    config: ConfigService, monkeypatch
) -> None:
    await _configure_whatsapp(config)
    await _seed(config, fetched_ago=timedelta(hours=9))
    fetch = Fetcher(TemplateFetchError("meta error status=500"))
    monkeypatch.setattr(tc, "fetch_template_catalog", fetch)
    cat = await tc.get_catalog(config, HTTP, {"order_shipped"}, now=NOW)
    assert "order_shipped" in cat and fetch.calls == 1  # stale served
    again = await tc.get_catalog(config, HTTP, {"order_shipped"}, now=NOW + timedelta(minutes=1))
    assert "order_shipped" in again and fetch.calls == 1  # inside 5 min retry window
    await tc.get_catalog(config, HTTP, {"order_shipped"}, now=NOW + timedelta(minutes=6))
    assert fetch.calls == 2


async def test_not_configured_returns_empty_and_writes_nothing(
    config: ConfigService, monkeypatch
) -> None:
    fetch = Fetcher({})
    monkeypatch.setattr(tc, "fetch_template_catalog", fetch)
    assert await tc.get_catalog(config, HTTP, {"x"}, now=NOW) == {}
    assert fetch.calls == 0
    assert await config.get_plain(tc.CATALOG_KEY) is None


async def test_refresh_raises_when_not_configured(config: ConfigService) -> None:
    with pytest.raises(tc.WhatsAppNotConfigured):
        await tc.refresh_catalog(config, HTTP, now=NOW)


async def test_refresh_forces_fetch_even_when_fresh(config: ConfigService, monkeypatch) -> None:
    await _configure_whatsapp(config)
    await _seed(config, fetched_ago=timedelta(minutes=1), attempt_ago=timedelta(seconds=5))
    fetch = Fetcher({"a": {"en": _def("a"), "hi": _def("a")}})
    monkeypatch.setattr(tc, "fetch_template_catalog", fetch)
    snap = await tc.refresh_catalog(config, HTTP, now=NOW)
    assert fetch.calls == 1 and tc.catalog_size(snap.templates) == 2
