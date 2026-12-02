import asyncio
import sys

import httpx
import pytest

import app.warmup as warmup_module
from app.deps import get_container, reset_container


@pytest.fixture(autouse=True)
def _fresh(master_key: str, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("APP_MASTER_KEY", master_key)
    reset_container()
    yield
    reset_container()


async def _call_warmup(method: str = "GET") -> httpx.Response:
    from app.main import app as fastapi_app

    transport = httpx.ASGITransport(app=fastapi_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.request(method, "/warmup")


async def test_warmup_ok_without_database_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    reset_container()
    resp = await _call_warmup()
    assert resp.status_code == 200
    assert resp.json() == {"ok": True}


async def test_warmup_is_unauthenticated() -> None:
    # No admin login/cookie -> still 200 (ops primer, not an admin route).
    resp = await _call_warmup()
    assert resp.status_code == 200


async def test_warmup_runs_select_1_through_the_pool(
    master_key: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("APP_MASTER_KEY", master_key)
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@localhost:5432/db")
    reset_container()
    c = get_container()
    executed: list[str] = []

    class _FakeConn:
        async def execute(self, sql: str, *args: object) -> None:
            executed.append(sql)

    class _FakeAcquire:
        async def __aenter__(self) -> _FakeConn:
            return _FakeConn()

        async def __aexit__(self, *_: object) -> bool:
            return False

    class _FakePool:
        def acquire(self) -> _FakeAcquire:
            return _FakeAcquire()

    monkeypatch.setattr(c, "pool", _FakePool())

    resp = await _call_warmup()

    assert resp.status_code == 200
    assert resp.json() == {"ok": True}
    assert executed == ["SELECT 1"]
    reset_container()


def _set_pool(monkeypatch: pytest.MonkeyPatch, pool: object) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@localhost:5432/db")
    reset_container()
    monkeypatch.setattr(get_container(), "pool", pool)


class _SlowPool:
    class _Acq:
        async def __aenter__(self) -> "_SlowPool._Acq":
            return self

        async def __aexit__(self, *_: object) -> bool:
            return False

        async def execute(self, sql: str, *args: object) -> None:
            await asyncio.sleep(5)

    def acquire(self) -> "_SlowPool._Acq":
        return _SlowPool._Acq()


async def test_warmup_returns_503_when_select_1_raises(
    master_key: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # Changed in the final-review wave: a dead pool used to be hidden behind 200 {"ok": true}.
    monkeypatch.setenv("APP_MASTER_KEY", master_key)

    class _BoomPool:
        def acquire(self) -> object:
            raise RuntimeError("secret-db-detail")

    _set_pool(monkeypatch, _BoomPool())
    with caplog.at_level("WARNING", logger="app.warmup"):
        resp = await _call_warmup()

    assert resp.status_code == 503
    assert resp.json() == {"ok": False, "db": "down"}
    assert "secret-db-detail" not in " ".join(r.getMessage() for r in caplog.records)
    reset_container()


async def test_warmup_returns_503_when_select_1_times_out(
    master_key: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("APP_MASTER_KEY", master_key)
    monkeypatch.setattr(warmup_module, "_DB_TIMEOUT_SECONDS", 0.05)
    _set_pool(monkeypatch, _SlowPool())

    resp = await _call_warmup()

    assert resp.status_code == 503
    assert resp.json() == {"ok": False, "db": "down"}
    reset_container()


async def test_warmup_db_timeout_is_three_seconds() -> None:
    assert warmup_module._DB_TIMEOUT_SECONDS == 3.0


async def test_warmup_still_attempts_litellm_import(
    master_key: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("APP_MASTER_KEY", master_key)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setitem(sys.modules, "litellm", None)  # forces ImportError on import
    reset_container()
    with caplog.at_level("WARNING", logger="app.warmup"):
        resp = await _call_warmup()
    assert resp.status_code == 200
    assert any("litellm import failed" in r.getMessage() for r in caplog.records)


async def test_warmup_head_ok_without_database_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    reset_container()
    resp = await _call_warmup("HEAD")
    assert resp.status_code == 200
    assert resp.content == b""


async def test_warmup_head_runs_select_1_and_returns_200(monkeypatch: pytest.MonkeyPatch) -> None:
    executed: list[str] = []

    class _Pool:
        class _Acq:
            async def __aenter__(self) -> "_Pool._Acq":
                return self

            async def __aexit__(self, *_: object) -> bool:
                return False

            async def execute(self, sql: str, *args: object) -> None:
                executed.append(sql)

        def acquire(self) -> "_Pool._Acq":
            return _Pool._Acq()

    _set_pool(monkeypatch, _Pool())
    resp = await _call_warmup("HEAD")
    assert resp.status_code == 200
    assert executed == ["SELECT 1"]


async def test_warmup_head_returns_503_when_select_1_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _BoomPool:
        def acquire(self) -> object:
            raise RuntimeError("boom")

    _set_pool(monkeypatch, _BoomPool())
    resp = await _call_warmup("HEAD")
    assert resp.status_code == 503
    assert resp.content == b""


async def test_warmup_head_returns_503_when_select_1_times_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(warmup_module, "_DB_TIMEOUT_SECONDS", 0.05)
    _set_pool(monkeypatch, _SlowPool())
    resp = await _call_warmup("HEAD")
    assert resp.status_code == 503


async def test_warmup_get_still_503_when_select_1_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    class _BoomPool:
        def acquire(self) -> object:
            raise RuntimeError("boom")

    _set_pool(monkeypatch, _BoomPool())
    resp = await _call_warmup("GET")
    assert resp.status_code == 503
    assert resp.json() == {"ok": False, "db": "down"}
