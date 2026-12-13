"""run_turn-level greeting menu: one list menu on a greeting, deterministic row taps."""

from datetime import UTC, datetime

import pytest

from app.admin.controls import AdminControls, save_controls
from app.agents.base import AgentContext, AgentReply
from app.channels.copy import copy_for
from app.channels.whatsapp_sender import SendResult
from app.core import conversation as conv
from app.core.greeting_menu import buy_reply, menu_transcript
from app.deps import Container
from app.store.base import MappingUpsert
from tests.core.harness import PHONE, Harness, event

OWNER = "+919925491610"


@pytest.fixture
def lists(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, tuple[tuple[str, str], ...]]]:
    sent: list[tuple[str, tuple[tuple[str, str], ...]]] = []

    async def fake_send_list(
        http: object,
        cfg: object,
        to: str,
        body_text: str,
        button_text: str,
        section_title: str,
        rows: object,
        timeout: float = 20.0,
    ) -> SendResult:
        sent.append((body_text, tuple(rows)))  # type: ignore[arg-type]
        return SendResult(ok=True, status_code=200, wamid="wamid.list", error=None)

    monkeypatch.setattr(conv, "send_list", fake_send_list)
    return sent


@pytest.fixture
def intents(h: Harness, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    seen: list[str] = []

    async def agent(context: AgentContext, intent: str, c: Container) -> AgentReply:
        seen.append(intent)
        h.contexts.append(context)
        return AgentReply(text=f"agent:{intent}")

    async def no_orders(*args: object, **kwargs: object) -> list[object]:
        return []

    async def no_recovery(*args: object, **kwargs: object) -> tuple[list[object], None]:
        return [], None

    monkeypatch.setattr(conv, "_run_agent", agent)
    monkeypatch.setattr(conv, "resolve_by_phone", no_orders)
    monkeypatch.setattr(conv, "_recover_order_by_name", no_recovery)
    return seen


@pytest.fixture
def classified(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []

    async def fake_classify(*args: object, **kwargs: object) -> str:
        calls.append("called")
        return "customer_support"

    monkeypatch.setattr(conv, "classify_intent", fake_classify)
    return calls


async def _last_assistant(h: Harness) -> str:
    thread = await h.c.conversations.find_messages_by_user_id(PHONE, limit=20)
    return [m.content for m in thread if m.role == "assistant"][-1]


async def _seed_order(h: Harness) -> None:
    mapping = MappingUpsert(
        order_gid="gid://shopify/Order/9",
        order_name="tavas3733",
        order_number_int=3733,
        phone_e164=PHONE,
        customer_name="A",
        email=None,
        language="en",
        financial_status_at_create="PENDING",
        is_cod=True,
    )
    await h.c.ingest.ingest_order_created("wh-menu-1", "orders/create", mapping, None)


@pytest.mark.parametrize("text", ["Hi, I'd like some help with my order.", "hii"])
async def test_greeting_gets_one_list_menu_and_no_llm(
    h: Harness, lists: list[object], intents: list[str], classified: list[str], text: str
) -> None:
    await conv.run_turn(h.c, event(text, "wamid.g1"))
    assert len(lists) == 1
    assert [row_id for row_id, _t in lists[0][1]] == [  # type: ignore[index]
        "menu:track",
        "menu:return",
        "menu:buy",
        "menu:team",
    ]
    assert h.sent == []
    assert intents == [] and classified == []
    assert await _last_assistant(h) == menu_transcript("en")


async def test_greeting_in_shadow_mode_is_persisted_but_not_sent(
    h: Harness, lists: list[object]
) -> None:
    await save_controls(h.c.config, AdminControls(send_mode="shadow"))
    await conv.run_turn(h.c, event("hi", "wamid.g2"))
    assert lists == []
    assert await _last_assistant(h) == menu_transcript("en")


async def test_greeting_with_an_open_case_goes_to_the_agent(
    h: Harness, lists: list[object], intents: list[str]
) -> None:
    cid = await h.conversation_id()
    await h.c.cases.open_case(cid, PHONE, "courier", "normal", datetime.now(UTC))
    await conv.run_turn(h.c, event("hi", "wamid.g3"))
    assert lists == []
    assert intents == ["customer_support"]


async def test_free_text_after_the_menu_is_classified_as_today(
    h: Harness, lists: list[object], intents: list[str], classified: list[str]
) -> None:
    await conv.run_turn(h.c, event("hi", "wamid.g4"))
    await conv.run_turn(h.c, event("do you have this in blue", "wamid.g5"))
    assert classified == ["called"]
    assert intents == ["customer_support"]


async def test_track_tap_without_orders_asks_for_the_order_number(
    h: Harness, intents: list[str], classified: list[str]
) -> None:
    await conv.run_turn(h.c, event("Track my order", "wamid.t1"), menu_choice="track")
    assert h.sent == [copy_for("menu_track_ask_order", "en")]
    assert intents == [] and classified == []


async def test_track_tap_with_orders_uses_order_tracking_without_the_router(
    h: Harness, intents: list[str], classified: list[str]
) -> None:
    await _seed_order(h)
    await conv.run_turn(h.c, event("Track my order", "wamid.t2"), menu_choice="track")
    assert intents == ["order_tracking"]
    assert classified == []
    assert h.sent == ["agent:order_tracking"]


async def test_return_tap_uses_the_policy_agent_without_the_router(
    h: Harness, intents: list[str], classified: list[str]
) -> None:
    await conv.run_turn(h.c, event("Return or exchange", "wamid.t3"), menu_choice="return")
    assert intents == ["policy"]
    assert classified == []


async def test_buy_tap_sends_the_fixed_reply_with_the_store_link(
    h: Harness, intents: list[str], classified: list[str]
) -> None:
    await conv.run_turn(h.c, event("Help choosing or buying", "wamid.t4"), menu_choice="buy")
    assert h.sent == [buy_reply("en", "https://thetavas.com")]
    assert intents == [] and classified == []


async def test_team_tap_opens_a_case_acks_and_pages_the_owner(
    h: Harness, intents: list[str], classified: list[str]
) -> None:
    await save_controls(h.c.config, AdminControls(send_mode="live", owner_alert_number=OWNER))
    await conv.run_turn(h.c, event("Talk to the team", "wamid.t5"), menu_choice="team")
    assert h.sent == [copy_for("case_opened", "en")]
    assert await h.c.cases.get_open(await h.conversation_id()) is not None
    assert len(h.ops_alerts) == 1
    assert intents == [] and classified == []
