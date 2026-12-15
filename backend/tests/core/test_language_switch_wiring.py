"""run_turn-level language switch (Task 10): "hindi"/"english" is stored, acked and ends the turn;
a Devanagari question switches and still reaches the agent in Hindi; the chat language (the
customer's preference first) drives the turn's fixed copy and the agent context."""

import json
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta

import pytest

from app.admin.controls import AdminControls, save_controls
from app.channels.copy import copy_for
from app.core import conversation as conv
from app.store.base import OutboundDraft
from tests.core.harness import PHONE, Harness, event

FGID = "gid://shopify/Fulfillment/42"
_HI_PARAMS = {"customer_name": "सुमन"}


async def _sent_v2_dispatched(h: Harness) -> None:
    row_id = await h.c.ingest.enqueue_outbound(
        OutboundDraft(
            dedupe_key=f"fulfillment_shipped:{FGID}",
            kind="fulfillment_shipped",
            phone_e164=PHONE,
            payload_json=json.dumps(
                {
                    "template": "v2_dispatched",
                    "language": "en",
                    "body_params": {"customer_name": "Suman"},
                    "body_params_hi": _HI_PARAMS,
                    "url_suffix": "AWB1",
                }
            ),
        )
    )
    assert row_id is not None
    await h.c.ingest.mark_outbound_sent(row_id, "wamid.orig")


@pytest.fixture(autouse=True)
async def _templates_v2_on(h: Harness) -> None:
    # The language switch is part of the v2 rollout: off (the default) is the pre-v2 bot.
    await h.c.config.set_plain("templates_v2", "on")


def _resends(h: Harness) -> list[str]:
    return [k for k in h.c.ingest.outbound if k.startswith("lang_resend:")]


async def _assistant_messages(h: Harness) -> list[str]:
    thread = await h.c.conversations.find_messages_by_user_id(PHONE, limit=20)
    return [m.content for m in thread if m.role == "assistant"]


async def test_hindi_keyword_stores_resends_acks_and_skips_the_agent(h: Harness) -> None:
    await _sent_v2_dispatched(h)

    await conv.run_turn(h.c, event("hindi", "m1"))

    ack = copy_for("language_switched", "hi")
    assert await h.c.ingest.get_customer_language(PHONE) == "hi"
    assert _resends(h) == [f"lang_resend:{FGID}"]
    resend = json.loads(h.c.ingest.outbound[f"lang_resend:{FGID}"].payload_json)
    assert resend["language"] == "hi" and resend["body_params"] == _HI_PARAMS
    assert h.sent == [ack]
    assert h.contexts == []
    assert await _assistant_messages(h) == [ack]
    assert await h.unanswered() == []


async def test_second_hindi_keyword_acks_again_without_a_second_resend(h: Harness) -> None:
    await _sent_v2_dispatched(h)
    await conv.run_turn(h.c, event("hindi", "m1"))

    await conv.run_turn(h.c, event("hindi", "m2"))

    ack = copy_for("language_switched", "hi")
    assert _resends(h) == [f"lang_resend:{FGID}"]
    assert h.sent == [ack, ack]
    assert h.contexts == []


async def test_english_keyword_stores_en_and_resends_nothing(h: Harness) -> None:
    await h.c.ingest.set_customer_language(PHONE, "hi")
    await _sent_v2_dispatched(h)

    await conv.run_turn(h.c, event("english", "m1"))

    assert await h.c.ingest.get_customer_language(PHONE) == "en"
    assert _resends(h) == []
    assert h.sent == [copy_for("language_switched", "en")]
    assert h.contexts == []


async def test_devanagari_question_switches_and_the_agent_answers_in_hindi(h: Harness) -> None:
    await _sent_v2_dispatched(h)

    await conv.run_turn(h.c, event("मेरा ऑर्डर कहाँ है?", "m1"))

    assert await h.c.ingest.get_customer_language(PHONE) == "hi"
    assert _resends(h) == [f"lang_resend:{FGID}"]
    assert len(h.contexts) == 1
    assert h.contexts[0].language == "hi"
    assert h.sent == ["reply1"]


async def test_hinglish_changes_nothing(h: Harness) -> None:
    await _sent_v2_dispatched(h)

    await conv.run_turn(h.c, event("mera order kab aayega", "m1"))

    assert await h.c.ingest.get_customer_language(PHONE) is None
    assert _resends(h) == []
    assert h.contexts[0].language == "en"


async def test_hindi_customer_gets_hindi_context_without_a_switch(h: Harness) -> None:
    await h.c.ingest.set_customer_language(PHONE, "hi")

    await conv.run_turn(h.c, event("where is my order", "m1"))

    assert h.contexts[0].language == "hi"


async def test_no_preference_uses_the_default_language(h: Harness) -> None:
    await save_controls(
        h.c.config, AdminControls(send_mode="live", default_language="gu", templates_v2="on")
    )

    await conv.run_turn(h.c, event("where is my order", "m1"))

    assert h.contexts[0].language == "gu"


async def test_muted_chat_stores_the_preference_but_sends_and_queues_nothing(
    h: Harness,
) -> None:
    await _sent_v2_dispatched(h)
    await h.c.conversations.set_ai_muted(await h.conversation_id(), True)

    await conv.run_turn(h.c, event("hindi", "m1"))

    assert await h.c.ingest.get_customer_language(PHONE) == "hi"
    assert _resends(h) == []
    assert h.sent == []
    assert await _assistant_messages(h) == []


async def test_paused_chat_stores_the_preference_but_sends_nothing(h: Harness) -> None:
    await _sent_v2_dispatched(h)
    until = datetime.now(UTC) + timedelta(hours=1)
    await h.c.conversations.pause_until(await h.conversation_id(), until)

    await conv.run_turn(h.c, event("hindi", "m1"))

    assert await h.c.ingest.get_customer_language(PHONE) == "hi"
    assert _resends(h) == []
    assert h.sent == []


async def test_shadow_mode_stores_and_persists_the_ack_without_sending(h: Harness) -> None:
    await save_controls(h.c.config, AdminControls(send_mode="shadow", templates_v2="on"))
    await _sent_v2_dispatched(h)

    await conv.run_turn(h.c, event("hindi", "m1"))

    assert await h.c.ingest.get_customer_language(PHONE) == "hi"
    assert _resends(h) == []
    assert h.sent == []
    assert await _assistant_messages(h) == [copy_for("language_switched", "hi")]


async def test_switch_failure_degrades_to_the_normal_turn(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def boom(*a: object) -> str | None:
        raise RuntimeError("db down")

    monkeypatch.setattr(h.c.ingest, "get_customer_language", boom)

    await conv.run_turn(h.c, event("hindi", "m1"))

    assert len(h.contexts) == 1
    assert h.contexts[0].language == "en"
    assert h.sent == ["reply1"]


async def test_typed_cancel_uses_the_customer_preference(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    async def fake_offer(
        c: object,
        cfg: object,
        wa_id: str,
        lang: str,
        *,
        before_send: Callable[[], Awaitable[None]] | None = None,
    ) -> bool:
        calls.append(lang)
        if before_send is not None:
            await before_send()
        return True

    monkeypatch.setattr(conv, "offer_cancel", fake_offer)
    await h.c.ingest.set_customer_language(PHONE, "hi")

    await conv.run_turn(h.c, event("cancel my order", "m1"))

    assert calls == ["hi"]


async def test_hindi_customer_gets_hindi_fallback_when_no_llm(h: Harness) -> None:
    await h.c.ingest.set_customer_language(PHONE, "hi")
    await h.c.config.set_plain("llm:active_provider", "")

    await conv.run_turn(h.c, event("where is my order", "m1"))

    assert h.sent == [copy_for("error_fallback", "hi")]


async def test_hindi_customer_gets_hindi_emoji_question(h: Harness) -> None:
    await h.c.ingest.set_customer_language(PHONE, "hi")

    await conv.run_turn(h.c, event("😡", "m1"))

    assert h.sent == [copy_for("emoji_sorry", "hi")]


@pytest.mark.parametrize(
    "controls",
    [
        AdminControls(send_mode="shadow", templates_v2="on"),
        AdminControls(send_mode="allowlist", allowlist_phones=[], templates_v2="on"),
    ],
)
async def test_suppressed_sender_stores_the_preference_but_spends_no_resend(
    h: Harness, controls: AdminControls
) -> None:
    # A lang_resend row the drain would suppress forever would burn the one-time dedupe key.
    await save_controls(h.c.config, controls)
    await _sent_v2_dispatched(h)

    await conv.run_turn(h.c, event("hindi", "m1"))

    assert await h.c.ingest.get_customer_language(PHONE) == "hi"
    assert _resends(h) == []
    assert await _assistant_messages(h) == [copy_for("language_switched", "hi")]


async def test_allowlisted_sender_gets_the_resend(h: Harness) -> None:
    await save_controls(
        h.c.config,
        AdminControls(send_mode="allowlist", allowlist_phones=[PHONE], templates_v2="on"),
    )
    await _sent_v2_dispatched(h)

    await conv.run_turn(h.c, event("hindi", "m1"))

    assert _resends(h) == [f"lang_resend:{FGID}"]


async def test_switch_off_keyword_is_not_stored_acked_or_resent(h: Harness) -> None:
    await h.c.config.set_plain("templates_v2", "off")
    await _sent_v2_dispatched(h)

    await conv.run_turn(h.c, event("hindi", "m1"))

    assert await h.c.ingest.get_customer_language(PHONE) is None
    assert _resends(h) == []
    assert copy_for("language_switched", "hi") not in h.sent
    assert len(h.contexts) == 1  # the agent answers, as before the v2 rollout


async def test_switch_off_ignores_a_stored_preference(h: Harness) -> None:
    await h.c.ingest.set_customer_language(PHONE, "hi")
    await h.c.config.set_plain("templates_v2", "off")

    await conv.run_turn(h.c, event("where is my order", "m1"))

    assert h.contexts[0].language == "en"


async def test_typed_devanagari_cancel_queues_no_hindi_resend(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    # An English customer with a sent v2_cod types "रद्द": the cancel buttons answer, and the
    # Devanagari word must not also queue a Hindi copy of the COD template.
    ogid = "gid://shopify/Order/77"
    row_id = await h.c.ingest.enqueue_outbound(
        OutboundDraft(
            dedupe_key=f"order_created:{ogid}",
            kind="order_created",
            phone_e164=PHONE,
            payload_json=json.dumps(
                {
                    "template": "v2_cod",
                    "language": "en",
                    "body_params": {"customer_name": "Suman"},
                    "body_params_hi": _HI_PARAMS,
                }
            ),
        )
    )
    assert row_id is not None
    await h.c.ingest.mark_outbound_sent(row_id, "wamid.cod")
    offers: list[str] = []

    async def fake_offer(
        c: object,
        cfg: object,
        wa_id: str,
        lang: str,
        *,
        before_send: Callable[[], Awaitable[None]] | None = None,
    ) -> bool:
        offers.append(lang)
        if before_send is not None:
            await before_send()
        return True

    monkeypatch.setattr(conv, "offer_cancel", fake_offer)

    for text, mid in (("रद्द", "m1"), ("कैंसल", "m2")):
        await conv.run_turn(h.c, event(text, mid))

    assert _resends(h) == []
    assert len(offers) == 2
    assert h.contexts == []
