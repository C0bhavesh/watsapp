"""Regression replay of the 2026-12-07/08 production chats (support-case handoff, Task 11).

Each test re-creates one screenshot conversation end to end through ``run_turn`` and asserts what
the customer would actually have seen (``h.sent``), not internal flags alone.
"""

import dataclasses
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from app.admin.controls import AdminControls, save_controls
from app.agents import order_tracking
from app.agents.base import AgentContext, AgentReply
from app.channels.copy import copy_for
from app.core import conversation as conv
from app.providers.base import CompletionResult, Message
from app.shopify.models import Order
from app.store.base import MappingUpsert
from app.store.memory import InMemoryCaseStore, InMemoryIngestStore
from tests.core.harness import PHONE, Harness, event

OWNER = "+919925491610"
WA_ID = "919999999999"
CANCELLED_GID = "gid://shopify/Order/6026"


@pytest.fixture
async def ops(h: Harness) -> list[tuple[str, str]]:
    await save_controls(h.c.config, AdminControls(send_mode="live", owner_alert_number=OWNER))
    return h.ops_alerts


async def test_image_1_pure_acknowledgements_after_a_closing_line_get_no_reply(
    h: Harness,
) -> None:
    cid = await h.conversation_id()
    await h.c.conversations.append_message(
        cid,
        "assistant",
        "Agar aapko size ya kisi cheez mein confusion ho to batana. Happy shopping!",
    )
    for n, text in enumerate(["Ok didi", "Hm \U0001f60b", "\U0001f44d"]):
        await conv.run_turn(h.c, event(text, f"wamid.ack{n}"))
    assert h.sent == []
    assert h.contexts == []
    assert await h.unanswered() == []


class _EchoNotesProvider:
    """Fake LLM that answers a cancellation-reason question with exactly what the order_tracking
    prompt was told, and records the system prompt it was given."""

    def __init__(self, notes: str | None) -> None:
        self.notes = notes
        self.system_prompts: list[str] = []

    async def complete(
        self,
        model: str,
        messages: list[Message],
        api_key: str,
        timeout: float,
        *,
        extra_params: dict[str, object] | None = None,
    ) -> CompletionResult:
        self.system_prompts.append(messages[0].content)
        payload = {"reply": self.notes or "no records", "handoff": False}
        return CompletionResult(text=json.dumps(payload), model=model)


async def test_image_3_cancel_reason_question_is_answered_from_our_records_without_a_case(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    ingest = h.c.ingest
    assert isinstance(ingest, InMemoryIngestStore)
    order = Order(
        gid=CANCELLED_GID,
        name="tavas6026",
        email=None,
        phone=PHONE,
        shipping_phone=None,
        billing_phone=None,
        financial_status="PENDING",
        fulfillment_status=None,
        cancelled_at="2026-12-06T16:41:00Z",
        tags=(),
        payment_gateway_names=("cash_on_delivery",),
        total=None,
        customer_locale=None,
    )
    await ingest.upsert_order_mirror(order)
    ingest.mappings[CANCELLED_GID] = MappingUpsert(
        order_gid=CANCELLED_GID,
        order_name="tavas6026",
        order_number_int=6026,
        phone_e164=PHONE,
        customer_name=None,
        email=None,
        language="en",
        financial_status_at_create="PENDING",
        is_cod=True,
    )
    await ingest.record_order_action(CANCELLED_GID, "cancel_requested", WA_ID, None, "ok", None)

    provider = _EchoNotesProvider(None)

    async def classify_tracking(*a: object, **k: object) -> str:
        return "order_tracking"

    async def real_order_tracking(
        context: AgentContext, intent: str, container: object
    ) -> AgentReply:
        h.contexts.append(context)
        provider.notes = context.cancel_notes
        return await order_tracking.run(dataclasses.replace(context, provider=provider))

    monkeypatch.setattr(conv, "classify_intent", classify_tracking)
    monkeypatch.setattr(conv, "_run_agent", real_order_tracking)

    await conv.run_turn(h.c, event("Reason for cancellation", "wamid.reason"))

    assert len(h.sent) == 1
    assert "tavas6026" in h.sent[0]
    assert "own request" in h.sent[0]
    # The cancellation record also reached the prompt the model saw.
    assert "own request" in provider.system_prompts[0]
    cid = await h.conversation_id()
    assert await h.c.cases.get_open(cid) is None
    assert await h.c.conversations.get_paused_until(cid) is None
    assert h.ops_alerts == []


async def test_image_4_5_anita_follow_ups_inside_the_ack_window_stay_silent(
    h: Harness, ops: list[tuple[str, str]]
) -> None:
    h.replies = [
        AgentReply("Sorry, the parcel is running late. Connecting you to the team.", handoff=True)
    ]
    await conv.run_turn(h.c, event("my parcel is late", "wamid.a1"))
    cid = await h.conversation_id()
    assert h.sent == [copy_for("case_opened", "en")]
    first = await h.c.cases.get_open(cid)
    assert first is not None
    assert len(ops) == 1

    h.replies = [AgentReply("x", handoff=True), AgentReply("y", handoff=True)]
    await conv.run_turn(h.c, event("But this was told last week", "wamid.a2"))
    await conv.run_turn(h.c, event("I will put this on social media", "wamid.a3"))

    assert h.sent == [copy_for("case_opened", "en")]
    assert len(ops) == 1
    assert await h.unanswered() == []
    still = await h.c.cases.get_open(cid)
    assert still is not None and still.id == first.id
    # Documented behaviour (plan "Spec deviations" #4): the first message was not a threat, so
    # the case is normal and a later threat does NOT upgrade it (urgency upgrade is deferred).
    assert still.urgency == "normal"


async def test_follow_up_after_a_human_reply_is_answered_then_a_later_complaint_gets_reack(
    h: Harness, ops: list[tuple[str, str]]
) -> None:
    h.replies = [AgentReply("x", handoff=True)]
    await conv.run_turn(h.c, event("my courier lost the parcel", "wamid.b1"))
    cid = await h.conversation_id()
    case = await h.c.cases.get_open(cid)
    assert case is not None and case.last_ack_at is not None
    await h.c.cases.record_human_reply(cid, PHONE, datetime.now(UTC))

    h.replies = [AgentReply("Pickup is scheduled for today", handoff=False)]
    await conv.run_turn(h.c, event("It still shows pick up scheduled?", "wamid.b2"))
    assert h.sent[-1] == "Pickup is scheduled for today"
    assert await h.c.conversations.get_paused_until(cid) is None

    store = h.c.cases
    assert isinstance(store, InMemoryCaseStore)
    current = await store.get_open(cid)
    assert current is not None and current.last_ack_at is not None
    store._cases[current.id] = replace(
        current, last_ack_at=current.last_ack_at - timedelta(hours=7)
    )
    h.replies = [AgentReply("x", handoff=True)]
    await conv.run_turn(h.c, event("Very unprofessional site yours", "wamid.b3"))

    assert h.sent == [
        copy_for("case_opened", "en"),
        "Pickup is scheduled for today",
        copy_for("case_still_open", "en"),
    ]
    assert len(ops) == 1
