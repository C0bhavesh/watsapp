from datetime import UTC, datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.deps import get_container, reset_container
from app.health_middleware import WebhookHealthMiddleware


@pytest.fixture(autouse=True)
def _fresh(master_key: str, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("APP_MASTER_KEY", master_key)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    reset_container()
    yield
    reset_container()


def _app() -> FastAPI:
    app = FastAPI()
    app.add_middleware(WebhookHealthMiddleware)

    @app.post("/webhook/whatsapp")
    async def boom() -> None:
        raise RuntimeError("kaboom")

    @app.post("/webhooks/shopify")
    async def five_hundred():  # type: ignore[no-untyped-def]
        from fastapi.responses import JSONResponse

        return JSONResponse({"x": 1}, status_code=503)

    @app.get("/admin/thing")
    async def other() -> None:
        raise RuntimeError("not watched")

    return app


async def _count(kinds: list[str]) -> int:
    c = get_container()
    return await c.health.count_events(kinds, datetime.now(UTC) - timedelta(minutes=1))


async def test_unhandled_exception_on_webhook_is_recorded_and_reraised() -> None:
    client = TestClient(_app(), raise_server_exceptions=False)
    assert client.post("/webhook/whatsapp").status_code == 500
    assert await _count(["webhook_5xx"]) == 1


async def test_5xx_response_on_webhook_is_recorded() -> None:
    client = TestClient(_app(), raise_server_exceptions=False)
    assert client.post("/webhooks/shopify").status_code == 503
    assert await _count(["webhook_5xx"]) == 1


async def test_non_webhook_paths_are_not_recorded() -> None:
    client = TestClient(_app(), raise_server_exceptions=False)
    client.get("/admin/thing")
    assert await _count(["webhook_5xx", "db_error"]) == 0


def test_unhandled_exception_is_reraised_to_the_server() -> None:
    client = TestClient(_app(), raise_server_exceptions=True)
    with pytest.raises(RuntimeError, match="kaboom"):
        client.post("/webhook/whatsapp")


def _break_recording(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken() -> None:
        raise ConnectionError("container down")

    monkeypatch.setattr("app.health_middleware.get_container", broken)


def test_recording_failure_leaves_5xx_response_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _break_recording(monkeypatch)
    client = TestClient(_app(), raise_server_exceptions=False)
    response = client.post("/webhooks/shopify")
    assert response.status_code == 503
    assert response.json() == {"x": 1}


def test_recording_failure_still_reraises_the_original_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _break_recording(monkeypatch)
    client = TestClient(_app(), raise_server_exceptions=True)
    with pytest.raises(RuntimeError, match="kaboom"):
        client.post("/webhook/whatsapp")
