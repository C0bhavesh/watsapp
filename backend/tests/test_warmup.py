import httpx
import pytest

from app.deps import get_container, reset_container


@pytest.fixture(autouse=True)
def _fresh(master_key: str, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("APP_MASTER_KEY", master_key)
    reset_container()
    yield
    reset_container()


async def _call_warmup() -> httpx.Response:
    from app.main import app as fastapi_app

    transport = httpx.ASGITransport(app=fastapi_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.get("/warmup")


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


async def test_warmup_survives_a_db_failure(
    master_key: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("APP_MASTER_KEY", master_key)
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@localhost:5432/db")
    reset_container()
    c = get_container()

    class _BoomPool:
        def acquire(self) -> object:
            raise RuntimeError("db down")

    monkeypatch.setattr(c, "pool", _BoomPool())

    resp = await _call_warmup()

    assert resp.status_code == 200
    assert resp.json() == {"ok": True}
    reset_container()
