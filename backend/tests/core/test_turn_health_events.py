import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from app.admin.controls import AdminControls, save_controls
from app.channels.whatsapp_inbound import InboundText
from app.core import conversation as conv
from app.deps import get_container, reset_container

EVENT = InboundText(
    message_id="m1", wa_id="919000000000", text="where is my order", timestamp="1"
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
    await c.config.set_plain("whatsapp:phone_number_id", "1")
    await c.config.set_plain("whatsapp:waba_id", "2")
    await c.config.set_plain("whatsapp:api_version", "v23.0")
    await save_controls(c.config, AdminControls(send_mode="live"))
    yield
    reset_container()


async def _count(kind: str) -> int:
    return await get_container().health.count_events(
        [kind], datetime.now(UTC) - timedelta(minutes=1)
    )


async def test_timeout_records_turn_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    async def slow(c, event):  # type: ignore[no-untyped-def]
        await asyncio.sleep(5)

    monkeypatch.setattr(conv, "_run_turn", slow)
    await conv.run_turn(get_container(), EVENT, budget_seconds=0.05)
    assert await _count("turn_timeout") == 1


async def test_exception_records_turn_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    async def boom(c, event):  # type: ignore[no-untyped-def]
        raise RuntimeError("x")

    monkeypatch.setattr(conv, "_run_turn", boom)
    await conv.run_turn(get_container(), EVENT)
    assert await _count("turn_fallback") == 1


async def test_slow_completed_turn_records_slow_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fine(c, event):  # type: ignore[no-untyped-def]
        return None

    monkeypatch.setattr(conv, "_run_turn", fine)
    monkeypatch.setattr(conv, "SLOW_TURN_SECONDS", -1.0)
    await conv.run_turn(get_container(), EVENT)
    assert await _count("slow_turn") == 1


async def test_fast_turn_records_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fine(c, event):  # type: ignore[no-untyped-def]
        return None

    monkeypatch.setattr(conv, "_run_turn", fine)
    await conv.run_turn(get_container(), EVENT)
    assert await _count("slow_turn") == 0 and await _count("turn_timeout") == 0
    assert await _count("turn_fallback") == 0


async def test_llm_not_configured_fallback_is_recorded(monkeypatch: pytest.MonkeyPatch) -> None:
    async def no_llm(settings, config):  # type: ignore[no-untyped-def]
        return None

    async def fake_send(*a, **k):  # type: ignore[no-untyped-def]
        from app.channels.whatsapp_sender import SendResult

        return SendResult(ok=True, status_code=200, wamid="w", error=None)

    monkeypatch.setattr(conv, "active_llm", no_llm)
    monkeypatch.setattr(conv, "send_text", fake_send)
    monkeypatch.setattr(conv, "send_typing_indicator", fake_send)
    await conv.run_turn(get_container(), EVENT)
    assert await _count("turn_fallback") == 1


async def test_agent_dispatch_exception_records_agent_exception_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.channels.whatsapp_sender import SendResult

    c = get_container()
    # "vertex" is an env-auth provider -- active_llm resolves without a stored key.
    await c.config.set_plain("llm:active_provider", "vertex")
    sent: list[str] = []

    async def fake_classify(*a: object, **k: object) -> str:
        return "customer_support"

    async def fake_assemble(self: object) -> dict[str, str]:
        return {}

    async def boom_agent(context: object, intent: str, container: object) -> None:
        raise KeyError("prompt formatting")

    async def fake_send_text(http, cfg, to, body, timeout=20.0):  # type: ignore[no-untyped-def]
        sent.append(body)
        return SendResult(ok=True, status_code=200, wamid="w", error=None)

    async def fake_typing(*a: object, **k: object) -> None:
        return None

    monkeypatch.setattr(conv, "classify_intent", fake_classify)
    monkeypatch.setattr(conv.KnowledgeLoader, "assemble_all", fake_assemble)
    monkeypatch.setattr(conv, "_run_agent", boom_agent)
    monkeypatch.setattr(conv, "send_text", fake_send_text)
    monkeypatch.setattr(conv, "send_typing_indicator", fake_typing)

    await conv.run_turn(c, EVENT)

    assert await _count("turn_fallback") == 1
    assert [e[2] for e in c.health._events] == ["agent_exception"]  # type: ignore[attr-defined]
    assert len(sent) == 1  # degraded to the fixed copy, still delivered
