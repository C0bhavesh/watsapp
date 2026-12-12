"""Wiring tests for the typing indicator in the conversation turn.

The indicator must fire ONLY when a reply will actually be sent (live, or an allowlisted number
in allowlist mode) and never for off / shadow / not-allowlisted / paused conversations. A typing
failure must never break the turn, and the background task must not leak.
"""

import pytest

from app.admin.controls import AdminControls, save_controls
from app.agents.base import AgentReply
from app.channels.whatsapp_inbound import InboundText
from app.channels.whatsapp_sender import SendResult
from app.core.conversation import run_turn
from app.deps import get_container, reset_container


async def _setup(
    monkeypatch: pytest.MonkeyPatch,
    master_key: str,
    send_mode: str,
    allowlist: list[str] | None = None,
) -> object:
    monkeypatch.setenv("APP_MASTER_KEY", master_key)
    reset_container()
    c = get_container()
    await c.config.set_secret("whatsapp:access_token", "tok")
    await c.config.set_secret("whatsapp:app_secret", "sec")
    await c.config.set_secret("whatsapp:verify_token", "vtok")
    await c.config.set_plain("whatsapp:phone_number_id", "123")
    await c.config.set_plain("whatsapp:waba_id", "456")
    await c.config.set_plain("whatsapp:api_version", "v23.0")
    await save_controls(
        c.config, AdminControls(send_mode=send_mode, allowlist_phones=allowlist or [])
    )
    # "vertex" is an env-auth provider -- active_llm resolves without a stored key.
    await c.config.set_plain("llm:active_provider", "vertex")

    async def fake_classify(*a: object, **k: object) -> str:
        return "customer_support"

    async def fake_assemble(self: object) -> dict[str, str]:
        return {}

    async def fake_run_agent(context: object, intent: str, container: object) -> AgentReply:
        return AgentReply(text="hi there", handoff=False)

    async def fake_send_text(
        http: object, cfg: object, to: str, body: str, timeout: float = 20.0
    ) -> SendResult:
        return SendResult(ok=True, status_code=200, wamid="wamid.out", error=None)

    monkeypatch.setattr("app.core.conversation.classify_intent", fake_classify)
    monkeypatch.setattr("app.core.conversation.KnowledgeLoader.assemble_all", fake_assemble)
    monkeypatch.setattr("app.core.conversation._run_agent", fake_run_agent)
    monkeypatch.setattr("app.core.conversation.send_text", fake_send_text)
    return c


def _record_typing(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []

    async def fake_typing(
        http: object, cfg: object, message_id: str, timeout: float = 3.0
    ) -> None:
        calls.append(message_id)

    monkeypatch.setattr("app.core.conversation.send_typing_indicator", fake_typing)
    return calls


def _event(message_id: str) -> InboundText:
    return InboundText(
        message_id=message_id, wa_id="919999999999", text="where is my order",
        timestamp="1699999999",
    )


async def test_typing_fires_in_live_mode(monkeypatch: pytest.MonkeyPatch, master_key: str) -> None:
    c = await _setup(monkeypatch, master_key, "live")
    calls = _record_typing(monkeypatch)
    await run_turn(c, _event("wamid.in.1"))  # type: ignore[arg-type]
    assert calls == ["wamid.in.1"]
    reset_container()


async def test_typing_fires_for_allowlisted_number(
    monkeypatch: pytest.MonkeyPatch, master_key: str
) -> None:
    c = await _setup(monkeypatch, master_key, "allowlist", allowlist=["+919999999999"])
    calls = _record_typing(monkeypatch)
    await run_turn(c, _event("wamid.in.2"))  # type: ignore[arg-type]
    assert calls == ["wamid.in.2"]
    reset_container()


async def test_typing_suppressed_in_shadow_mode(
    monkeypatch: pytest.MonkeyPatch, master_key: str
) -> None:
    c = await _setup(monkeypatch, master_key, "shadow")
    calls = _record_typing(monkeypatch)
    await run_turn(c, _event("wamid.in.3"))  # type: ignore[arg-type]
    assert calls == []
    reset_container()


async def test_typing_suppressed_for_non_allowlisted_number(
    monkeypatch: pytest.MonkeyPatch, master_key: str
) -> None:
    c = await _setup(monkeypatch, master_key, "allowlist", allowlist=["+911111111111"])
    calls = _record_typing(monkeypatch)
    await run_turn(c, _event("wamid.in.4"))  # type: ignore[arg-type]
    assert calls == []
    reset_container()


async def test_typing_suppressed_when_send_mode_off(
    monkeypatch: pytest.MonkeyPatch, master_key: str
) -> None:
    c = await _setup(monkeypatch, master_key, "off")
    calls = _record_typing(monkeypatch)
    await run_turn(c, _event("wamid.in.5"))  # type: ignore[arg-type]
    assert calls == []
    reset_container()


async def test_typing_failure_does_not_break_the_turn(
    monkeypatch: pytest.MonkeyPatch, master_key: str
) -> None:
    c = await _setup(monkeypatch, master_key, "live")
    sent: list[str] = []

    async def fake_send_text(
        http: object, cfg: object, to: str, body: str, timeout: float = 20.0
    ) -> SendResult:
        sent.append(body)
        return SendResult(ok=True, status_code=200, wamid="wamid.out", error=None)

    async def boom_typing(
        http: object, cfg: object, message_id: str, timeout: float = 3.0
    ) -> None:
        raise RuntimeError("typing blew up")

    monkeypatch.setattr("app.core.conversation.send_text", fake_send_text)
    monkeypatch.setattr("app.core.conversation.send_typing_indicator", boom_typing)

    # Must not raise even though the typing task blows up; the reply still goes out.
    await run_turn(c, _event("wamid.in.6"))  # type: ignore[arg-type]
    assert sent == ["hi there"]
    reset_container()
