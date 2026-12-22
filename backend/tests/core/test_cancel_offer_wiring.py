"""run_turn-level typed "cancel": a short cancel message is answered by offer_cancel (buttons),
never by the agent -- but only when a reply will actually be sent and no human/mute owns the chat.
"""

import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta

import pytest

from app.admin.controls import AdminControls, save_controls
from app.core import cancel_offer
from app.core import conversation as conv
from tests.core.harness import Harness, event


@pytest.fixture
def offers(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    calls: list[tuple[str, str]] = []

    async def fake_offer(
        c: object,
        cfg: object,
        wa_id: str,
        lang: str,
        *,
        controls: object | None = None,
        before_send: Callable[[], Awaitable[None]] | None = None,
    ) -> bool:
        calls.append((wa_id, lang))
        if before_send is not None:
            await before_send()
        return True

    monkeypatch.setattr(conv, "offer_cancel", fake_offer)
    return calls


async def test_typed_cancel_is_answered_by_the_offer_not_the_agent(
    h: Harness, offers: list[tuple[str, str]]
) -> None:
    await conv.run_turn(h.c, event("cancel my order", "m1"))

    assert offers == [("919999999999", "en")]
    assert h.contexts == []
    assert h.sent == []
    assert await h.unanswered() == []


async def test_typed_cancel_uses_the_default_language(
    h: Harness, offers: list[tuple[str, str]]
) -> None:
    await save_controls(h.c.config, AdminControls(send_mode="live", default_language="hi"))

    await conv.run_turn(h.c, event("रद्द", "m1"))

    assert offers == [("919999999999", "hi")]


async def test_other_text_still_goes_to_the_agent(
    h: Harness, offers: list[tuple[str, str]]
) -> None:
    await conv.run_turn(h.c, event("where is my order", "m1"))

    assert offers == []
    assert len(h.contexts) == 1


async def test_muted_chat_gets_no_cancel_buttons(h: Harness, offers: list[tuple[str, str]]) -> None:
    await h.c.conversations.set_ai_muted(await h.conversation_id(), True)

    await conv.run_turn(h.c, event("cancel", "m1"))

    assert offers == []
    assert h.sent == []


async def test_paused_chat_gets_no_cancel_buttons(
    h: Harness, offers: list[tuple[str, str]]
) -> None:
    until = datetime.now(UTC) + timedelta(hours=1)
    await h.c.conversations.pause_until(await h.conversation_id(), until)

    await conv.run_turn(h.c, event("cancel", "m1"))

    assert offers == []


async def test_open_case_chat_gets_no_cancel_buttons(
    h: Harness, offers: list[tuple[str, str]]
) -> None:
    cid = await h.conversation_id()
    await h.c.cases.open_case(cid, "+919999999999", "courier", "normal", datetime.now(UTC))

    await conv.run_turn(h.c, event("cancel", "m1"))

    assert offers == []
    assert len(h.contexts) == 1


async def test_shadow_mode_never_sends_cancel_buttons(
    h: Harness, offers: list[tuple[str, str]]
) -> None:
    await save_controls(h.c.config, AdminControls(send_mode="shadow"))

    await conv.run_turn(h.c, event("cancel", "m1"))

    assert offers == []


async def test_offer_failure_degrades_to_the_agent(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken_offer(c: object, cfg: object, wa_id: str, lang: str, **k: object) -> bool:
        raise RuntimeError("boom")

    monkeypatch.setattr(conv, "offer_cancel", broken_offer)

    await conv.run_turn(h.c, event("cancel", "m1"))

    assert len(h.contexts) == 1
    assert h.sent == ["reply1"]


async def test_offer_failure_logs_the_exception_type_only(
    h: Harness, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # An exception message can carry the customer's phone or order details: log the type only.
    async def broken_offer(c: object, cfg: object, wa_id: str, lang: str, **k: object) -> bool:
        raise RuntimeError("customer +919999999999 order tavas3733")

    monkeypatch.setattr(conv, "offer_cancel", broken_offer)

    with caplog.at_level(logging.DEBUG):
        await conv.run_turn(h.c, event("cancel", "m1"))

    records = [r for r in caplog.records if "typed cancel offer failed" in r.getMessage()]
    assert len(records) == 1
    assert "RuntimeError" in records[0].getMessage()
    assert records[0].exc_info is None
    assert "+919999999999" not in caplog.text


async def test_batched_messages_are_checked_together(
    h: Harness, offers: list[tuple[str, str]]
) -> None:
    await conv.run_turn(h.c, event("hello", "m1"), siblings=[event("cancel please", "m2")])

    assert offers == [("919999999999", "en")]
    assert h.contexts == []
    assert await h.unanswered() == []


async def test_declined_offer_lets_the_agent_answer(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A Shopify outage: offer_cancel sends nothing, never calls before_send, and returns False.
    async def declining_offer(c: object, cfg: object, wa_id: str, lang: str, **k: object) -> bool:
        return False

    monkeypatch.setattr(conv, "offer_cancel", declining_offer)

    await conv.run_turn(h.c, event("cancel", "m1"))

    assert len(h.contexts) == 1
    assert h.sent == ["reply1"]
    assert await h.unanswered() == []


async def test_real_offer_during_shopify_outage_falls_back_to_the_agent(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.shopify.errors import ShopifyUnavailable

    async def down(*a: object, **k: object) -> list[object]:
        raise ShopifyUnavailable("down")

    monkeypatch.setattr(cancel_offer, "resolve_by_phone", down)

    await conv.run_turn(h.c, event("cancel my order", "m1"))

    assert len(h.contexts) == 1
    assert h.sent == ["reply1"]
