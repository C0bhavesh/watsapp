"""The shared run_turn harness fixture `h` (auto-discovered by pytest for tests/core).

A test module that defines its own `h` fixture (e.g. test_arrival_storage.py) overrides this one.
"""

from collections.abc import AsyncIterator

import pytest

from app.admin.controls import AdminControls, save_controls
from app.agents.base import AgentContext, AgentReply
from app.agents.intake_facts import RawIntakeFacts
from app.channels.whatsapp_sender import SendResult
from app.core import conversation as conv
from app.core import turn_batching as tb
from app.core.pincode_check import PincodeRow
from app.deps import get_container, reset_container
from app.shopify.models import AuthorizedOrder
from tests.core.harness import Harness


@pytest.fixture
async def h(master_key: str, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Harness]:
    monkeypatch.setenv("APP_MASTER_KEY", master_key)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    reset_container()
    c = get_container()
    await c.config.set_secret("whatsapp:access_token", "tok")
    await c.config.set_secret("whatsapp:app_secret", "sec")
    await c.config.set_secret("whatsapp:verify_token", "vtok")
    await c.config.set_plain("whatsapp:phone_number_id", "123")
    await c.config.set_plain("whatsapp:waba_id", "456")
    await c.config.set_plain("whatsapp:api_version", "v23.0")
    await save_controls(c.config, AdminControls(send_mode="live"))
    await c.config.set_plain("llm:active_provider", "vertex")
    # The pincode gate is real: seed the directory rows the address tests' Surat addresses match.
    await c.ingest.replace_pincode_directory(
        [PincodeRow(z, "Adajan S.O", "Surat", "GJ", "Gujarat") for z in ("395001", "395007")]
    )
    harness = Harness(c=c)
    fake_time = harness.time
    monkeypatch.setattr(tb, "_sleep", fake_time.sleep)
    monkeypatch.setattr(tb, "_clock", fake_time.clock)

    async def fake_classify(*a: object, **k: object) -> str:
        return "customer_support"

    async def fake_assemble(self: object) -> dict[str, str]:
        return {}

    async def fake_run_agent(context: AgentContext, intent: str, container: object) -> AgentReply:
        harness.contexts.append(context)
        if harness.on_agent is not None:
            await harness.on_agent(len(harness.contexts))
        if harness.replies:
            return harness.replies.pop(0)
        return AgentReply(text=f"reply{len(harness.contexts)}", handoff=False)

    async def fake_send_text(
        http: object, cfg: object, to: str, body: str, timeout: float = 20.0
    ) -> SendResult:
        harness.sent.append(body)
        return SendResult(
            ok=True, status_code=200, wamid=f"wamid.out.{len(harness.sent)}", error=None
        )

    async def fake_send_ops_alert(
        http: object, cfg: object, to: str, text: str, timeout: float = 10.0
    ) -> SendResult:
        harness.ops_alerts.append((to, text))
        return SendResult(ok=True, status_code=200, wamid="wamid.ops", error=None)

    async def fake_typing(http: object, cfg: object, message_id: str, timeout: float = 3.0) -> None:
        harness.typing.append(message_id)

    monkeypatch.setattr(conv, "classify_intent", fake_classify)
    monkeypatch.setattr(conv.KnowledgeLoader, "assemble_all", fake_assemble)
    monkeypatch.setattr(conv, "_run_agent", fake_run_agent)
    monkeypatch.setattr(conv, "send_text", fake_send_text)
    monkeypatch.setattr(conv, "send_ops_alert", fake_send_ops_alert)
    monkeypatch.setattr(conv, "send_typing_indicator", fake_typing)

    async def fake_facts(*a: object, **k: object) -> RawIntakeFacts:
        return harness.facts.pop(0) if harness.facts else RawIntakeFacts()

    async def fake_orders(c: object, wa_id: str, text: str) -> list[AuthorizedOrder]:
        return list(harness.owned_orders)

    monkeypatch.setattr(conv, "extract_intake_facts", fake_facts)
    monkeypatch.setattr(conv, "_intake_orders", fake_orders)
    yield harness
    reset_container()
