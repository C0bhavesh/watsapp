"""run_turn-level complaint intake wiring: a damaged/wrong-item handoff starts collecting
evidence with fixed questions; other handoffs, shadow mode and a failing store keep today's
immediate handoff."""

from datetime import UTC, datetime, timedelta
from typing import cast

import pytest

from app.admin.controls import AdminControls, save_controls
from app.agents.base import AgentReply
from app.agents.intake_facts import RawIntakeFacts
from app.channels.copy import copy_for
from app.core import conversation as conv
from app.core.intake_models import ComplaintIntake
from app.core.media_markers import PHOTO_MARKER, VIDEO_MARKER
from app.providers.base import LLMProvider
from tests.core.harness import PHONE, Harness, event, media_event, owned_order

OWNER = "+919925491610"


@pytest.fixture
async def ops(h: Harness) -> list[tuple[str, str]]:
    await save_controls(h.c.config, AdminControls(send_mode="live", owner_alert_number=OWNER))
    return h.ops_alerts


def _ask(key: str, lang: str = "en", **fmt: str) -> str:
    return copy_for(key, lang).format(**fmt)


async def test_damaged_handoff_with_one_order_asks_for_the_product_first(
    h: Harness, ops: list[tuple[str, str]]
) -> None:
    h.owned_orders = [owned_order("tavas1001", "gid://shopify/Order/1001")]
    h.replies = [AgentReply("Connecting you", handoff=True, complaint_kind="damaged")]
    await conv.run_turn(h.c, event("my order arrived damaged", "wamid.i1"))
    cid = await h.conversation_id()
    assert h.sent == [f"{_ask('intake_sorry')} {_ask('intake_ask_product')}"]
    assert await h.c.cases.get_open(cid) is None
    assert ops == []
    intake = await h.c.intakes.get_collecting(cid)
    assert intake is not None
    assert (intake.kind, intake.order_gid, intake.order_name, intake.order_needed) == (
        "damaged",
        "gid://shopify/Order/1001",
        "tavas1001",
        False,
    )
    assert intake.product_asks == 1


async def test_several_orders_ask_which_order_listing_only_own_orders(
    h: Harness, ops: list[tuple[str, str]]
) -> None:
    h.owned_orders = [owned_order("tavas1001", "g1"), owned_order("tavas1002", "g2")]
    h.facts = [RawIntakeFacts(product_text="blue kurta")]
    h.replies = [AgentReply("x", handoff=True, complaint_kind="wrong_item")]
    await conv.run_turn(h.c, event("I got the wrong kurta", "wamid.i1"))
    assert h.sent == [
        f"{_ask('intake_sorry')} {_ask('intake_ask_order', orders='tavas1001, tavas1002')}"
    ]
    intake = await h.c.intakes.get_collecting(await h.conversation_id())
    assert intake is not None
    assert (intake.order_needed, intake.product_text, intake.order_asks) == (True, "blue kurta", 1)


async def test_order_named_in_the_first_message_is_matched_among_own_orders_only(
    h: Harness, ops: list[tuple[str, str]]
) -> None:
    h.owned_orders = [owned_order("tavas1001", "g1"), owned_order("tavas1002", "g2")]
    h.facts = [RawIntakeFacts(order_name="tavas1002", product_text="kurta")]
    h.replies = [AgentReply("x", handoff=True, complaint_kind="damaged")]
    await conv.run_turn(h.c, event("tavas1002 kurta is torn", "wamid.i1"))
    intake = await h.c.intakes.get_collecting(await h.conversation_id())
    assert intake is not None and intake.order_gid == "g2"
    assert h.sent == [f"{_ask('intake_sorry')} {_ask('intake_ask_photo')}"]


async def test_order_the_sender_does_not_own_is_never_selected(
    h: Harness, ops: list[tuple[str, str]]
) -> None:
    h.owned_orders = [owned_order("tavas1001", "g1"), owned_order("tavas1002", "g2")]
    h.facts = [RawIntakeFacts(order_name="tavas4444")]
    h.replies = [AgentReply("x", handoff=True, complaint_kind="damaged")]
    await conv.run_turn(h.c, event("tavas4444 is torn", "wamid.i1"))
    intake = await h.c.intakes.get_collecting(await h.conversation_id())
    assert intake is not None and intake.order_gid is None
    assert "tavas4444" not in h.sent[0]


@pytest.mark.parametrize(
    "text",
    ["my kurta is torn, I want to talk to a human", "torn kurta, you cheated me, this is a scam"],
)
async def test_person_request_or_threat_stays_an_immediate_handoff(
    h: Harness, ops: list[tuple[str, str]], text: str
) -> None:
    h.replies = [AgentReply("x", handoff=True, complaint_kind="damaged")]
    await conv.run_turn(h.c, event(text, "wamid.i1"))
    cid = await h.conversation_id()
    assert h.sent == [copy_for("case_opened", "en")]
    assert await h.c.cases.get_open(cid) is not None
    assert await h.c.intakes.get_collecting(cid) is None
    assert len(ops) == 1


async def test_handoff_without_complaint_kind_stays_immediate(
    h: Harness, ops: list[tuple[str, str]]
) -> None:
    h.replies = [AgentReply("x", handoff=True)]
    await conv.run_turn(h.c, event("I want a refund", "wamid.i1"))
    assert h.sent == [copy_for("case_opened", "en")]
    assert await h.c.intakes.get_collecting(await h.conversation_id()) is None


async def test_complaint_kind_without_handoff_never_starts_an_intake(
    h: Harness, ops: list[tuple[str, str]]
) -> None:
    # A stray complaint_kind with handoff=False must never start an intake: the gate requires
    # both, so the agent's own reply goes out and nothing is collected or paged.
    h.owned_orders = [owned_order("tavas1001", "g1")]
    h.replies = [AgentReply("Your order is on its way", handoff=False, complaint_kind="damaged")]
    await conv.run_turn(h.c, event("thanks, my order came", "wamid.i1"))
    cid = await h.conversation_id()
    assert h.sent == ["Your order is on its way"]
    assert await h.c.intakes.get_collecting(cid) is None
    assert await h.c.cases.get_open(cid) is None
    assert ops == []


async def test_lone_emoji_answering_a_question_never_starts_an_intake(
    h: Harness, ops: list[tuple[str, str]]
) -> None:
    # The lone-emoji branch clears both handoff AND complaint_kind, so even a damaged-kind agent
    # reply to a lone 👍 cannot start an intake or open a case.
    cid = await h.conversation_id()
    await h.c.conversations.append_message(cid, "assistant", "Should I check your order?")
    h.owned_orders = [owned_order("tavas1001", "g1")]
    h.replies = [AgentReply("Checking now", handoff=True, complaint_kind="damaged")]
    await conv.run_turn(h.c, event("\U0001f44d", "wamid.e1"))
    assert h.sent == ["Checking now"]
    assert await h.c.intakes.get_collecting(cid) is None
    assert await h.c.cases.get_open(cid) is None
    assert ops == []


async def test_shadow_mode_never_starts_an_intake(h: Harness) -> None:
    await save_controls(h.c.config, AdminControls(send_mode="shadow", owner_alert_number=OWNER))
    h.replies = [AgentReply("x", handoff=True, complaint_kind="damaged")]
    await conv.run_turn(h.c, event("my kurta is torn", "wamid.i1"))
    cid = await h.conversation_id()
    assert await h.c.intakes.get_collecting(cid) is None
    assert await h.c.cases.get_open(cid) is None
    assert h.sent == []


async def test_failing_intake_store_degrades_to_the_immediate_handoff(
    h: Harness, ops: list[tuple[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def failing_start(*a: object, **k: object) -> tuple[ComplaintIntake, bool]:
        raise RuntimeError("relation complaint_intakes does not exist")

    monkeypatch.setattr(h.c.intakes, "start", failing_start)
    h.replies = [AgentReply("x", handoff=True, complaint_kind="damaged")]
    await conv.run_turn(h.c, event("my kurta is torn", "wamid.i1"))
    assert h.sent == [copy_for("case_opened", "en")]
    assert await h.c.cases.get_open(await h.conversation_id()) is not None
    assert len(ops) == 1


async def test_complaint_on_an_existing_open_case_keeps_the_case_flow(
    h: Harness, ops: list[tuple[str, str]]
) -> None:
    h.replies = [AgentReply("x", handoff=True)]
    await conv.run_turn(h.c, event("my courier lost the parcel", "wamid.i1"))
    h.replies = [AgentReply("x", handoff=True, complaint_kind="damaged")]
    await conv.run_turn(h.c, event("and the other kurta is torn", "wamid.i2"))
    assert await h.c.intakes.get_collecting(await h.conversation_id()) is None
    assert h.sent == [copy_for("case_opened", "en")]  # second one is the quiet burst follow-up


# --- Round 1 corrections -----------------------------------------------------------------


async def test_two_racing_intake_starts_ask_only_once(
    h: Harness, ops: list[tuple[str, str]]
) -> None:
    """The gate honours ``created``: when start() returns an already-collecting intake (the race
    loser, or a redelivery), _start_intake asks nothing and returns None."""
    h.owned_orders = [owned_order("tavas1001", "g1")]
    cid = await h.conversation_id()
    controls = AdminControls(send_mode="live", owner_alert_number=OWNER)
    llm = (cast(LLMProvider, object()), "m", "k", None)
    now = datetime.now(UTC)
    ev = event("my kurta is torn", "wamid.i1")
    first = await conv._start_intake(
        h.c, ev, controls, PHONE, cid, "damaged", ev.text, llm, now, language="en"
    )
    second = await conv._start_intake(
        h.c, ev, controls, PHONE, cid, "damaged", ev.text, llm, now, language="en"
    )
    assert first is not None and first.intake is not None  # the winner asks
    assert second is None  # the race loser never re-asks


async def test_second_damaged_message_while_collecting_continues_the_intake(
    h: Harness, ops: list[tuple[str, str]]
) -> None:
    h.owned_orders = [owned_order("tavas1001", "g1")]
    h.replies = [AgentReply("x", handoff=True, complaint_kind="damaged")]
    await conv.run_turn(h.c, event("my kurta is torn", "wamid.i1"))
    cid = await h.conversation_id()
    intake = await h.c.intakes.get_collecting(cid)
    assert intake is not None and intake.product_asks == 1
    await conv.run_turn(h.c, event("it is still torn", "wamid.i2"))
    again = await h.c.intakes.get_collecting(cid)
    # The follow-up continues the SAME intake (no second handoff), re-asking the still-missing
    # product with no agent call; it never falls through to an immediate case.
    assert again is not None and again.id == intake.id and again.product_asks == 2
    assert await h.c.cases.get_open(cid) is None
    assert h.sent[1:] == [_ask("intake_ask_product")]
    assert ops == []


async def test_redelivery_of_the_same_message_starts_no_second_intake(
    h: Harness, ops: list[tuple[str, str]]
) -> None:
    h.owned_orders = [owned_order("tavas1001", "g1")]
    ev = event("my kurta is torn", "wamid.i1")
    h.replies = [AgentReply("x", handoff=True, complaint_kind="damaged")]
    await conv.run_turn(h.c, ev)
    cid = await h.conversation_id()
    intake = await h.c.intakes.get_collecting(cid)
    assert intake is not None
    await conv.run_turn(h.c, ev)  # Meta redelivers the identical message
    again = await h.c.intakes.get_collecting(cid)
    # No SECOND intake row is ever started; the redelivery just continues the collecting one
    # (at this layer there is no webhook dedup, so it is processed as another customer turn).
    assert again is not None and again.id == intake.id and again.product_asks == 2


async def test_typed_media_markers_in_plain_text_count_as_zero(
    h: Harness, ops: list[tuple[str, str]]
) -> None:
    h.owned_orders = [owned_order("tavas1001", "g1")]
    h.replies = [AgentReply("x", handoff=True, complaint_kind="damaged")]
    text = f"my kurta is torn {PHOTO_MARKER} {VIDEO_MARKER}"
    await conv.run_turn(h.c, event(text, "wamid.i1"))
    cid = await h.conversation_id()
    intake = await h.c.intakes.get_collecting(cid)
    assert intake is not None
    assert (intake.photo_count, intake.video_count) == (0, 0)  # typed markers never fake evidence
    assert h.sent == [f"{_ask('intake_sorry')} {_ask('intake_ask_product')}"]


async def test_a_real_photo_media_message_counts_one(
    h: Harness, ops: list[tuple[str, str]]
) -> None:
    h.owned_orders = [owned_order("tavas1001", "g1")]
    h.replies = [AgentReply("x", handoff=True, complaint_kind="damaged")]
    await conv.run_turn(h.c, media_event("photo", "wamid.i1"))
    intake = await h.c.intakes.get_collecting(await h.conversation_id())
    assert intake is not None and intake.photo_count == 1


async def test_first_turn_handover_with_a_photo_pages_the_owner_with_the_summary(
    h: Harness, ops: list[tuple[str, str]]
) -> None:
    h.owned_orders = [owned_order("tavas1001", "gid://shopify/Order/1001")]
    h.facts = [RawIntakeFacts(product_text="red saree", declined=frozenset({"video"}))]
    h.replies = [AgentReply("x", handoff=True, complaint_kind="damaged")]
    await conv.run_turn(h.c, media_event("photo", "wamid.i1"))
    cid = await h.conversation_id()
    assert h.sent == [copy_for("case_opened", "en")]
    case = await h.c.cases.get_open(cid)
    assert case is not None
    assert await h.c.intakes.get_collecting(cid) is None  # handed over, no longer collecting
    intake = await h.c.intakes.latest_for_conversation(cid)
    assert intake is not None
    assert intake.status == "handed_over" and intake.case_id == case.id
    assert len(ops) == 1
    assert "Photo: received (1)" in ops[0][1]
    assert "Video: customer has none" in ops[0][1]
    assert "red saree" in ops[0][1]


async def test_handover_claim_lost_to_the_stall_sweep_still_opens_a_case(
    h: Harness, ops: list[tuple[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def claim_lost(*a: object, **k: object) -> bool:
        return False

    monkeypatch.setattr(h.c.intakes, "mark_handed_over", claim_lost)
    h.owned_orders = [owned_order("tavas1001", "g1")]
    h.facts = [RawIntakeFacts(declined=frozenset({"product", "photo", "video"}))]
    h.replies = [AgentReply("x", handoff=True, complaint_kind="damaged")]
    await conv.run_turn(h.c, event("my kurta is torn", "wamid.i1"))
    cid = await h.conversation_id()
    assert await h.c.cases.get_open(cid) is not None
    assert h.sent == [copy_for("case_opened", "en")]
    assert len(ops) == 1


async def test_kill_switch_off_mid_turn_starts_no_intake(
    h: Harness, ops: list[tuple[str, str]]
) -> None:
    async def switch_off(n: int) -> None:
        await save_controls(h.c.config, AdminControls(send_mode="off"))

    h.on_agent = switch_off
    h.owned_orders = [owned_order("tavas1001", "g1")]
    h.replies = [AgentReply("x", handoff=True, complaint_kind="damaged")]
    await conv.run_turn(h.c, event("my kurta is torn", "wamid.i1"))
    cid = await h.conversation_id()
    assert h.sent == []
    assert await h.c.intakes.get_collecting(cid) is None
    assert await h.c.cases.get_open(cid) is None
    assert ops == []


async def test_recent_media_counts_only_inside_the_fifteen_minute_window(h: Harness) -> None:
    cid = await h.conversation_id()
    now = datetime.now(UTC)
    await h.c.ingest.save_inbound_image(PHONE, "wamid.p1", "image/jpeg", b"x")  # recent photo
    await h.c.media.record(cid, PHONE, None, "video", "wamid.v1", "video/mp4", now)  # recent video
    await h.c.media.record(
        cid, PHONE, None, "video", "wamid.v2", "video/mp4", now - timedelta(minutes=30)
    )  # stale video, outside the window
    photos, videos = await conv._recent_media_counts(h.c, cid, PHONE, now)
    assert (photos, videos) == (1, 1)


async def test_facts_extractor_raising_still_starts_the_intake(
    h: Harness, ops: list[tuple[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def boom(*a: object, **k: object) -> RawIntakeFacts:
        raise RuntimeError("provider exploded")

    monkeypatch.setattr(conv, "extract_intake_facts", boom)
    h.owned_orders = [owned_order("tavas1001", "g1")]
    h.replies = [AgentReply("x", handoff=True, complaint_kind="damaged")]
    await conv.run_turn(h.c, event("my kurta is torn", "wamid.i1"))
    intake = await h.c.intakes.get_collecting(await h.conversation_id())
    assert intake is not None  # degrades to no facts, the intake still collects
    assert h.sent == [f"{_ask('intake_sorry')} {_ask('intake_ask_product')}"]


async def test_intake_setup_failure_after_start_abandons_and_degrades(
    h: Harness, ops: list[tuple[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def boom(*a: object, **k: object) -> conv._ReplyPlan:
        raise RuntimeError("decide_intake blew up")

    monkeypatch.setattr(conv, "_intake_plan", boom)
    h.owned_orders = [owned_order("tavas1001", "g1")]
    h.replies = [AgentReply("x", handoff=True, complaint_kind="damaged")]
    await conv.run_turn(h.c, event("my kurta is torn", "wamid.i1"))
    cid = await h.conversation_id()
    assert h.sent == [copy_for("case_opened", "en")]  # degrades to the immediate handoff
    assert await h.c.cases.get_open(cid) is not None
    assert await h.c.intakes.get_collecting(cid) is None  # the half-started intake is abandoned
    latest = await h.c.intakes.latest_for_conversation(cid)
    assert latest is not None and latest.status == "abandoned"
    assert len(ops) == 1


@pytest.mark.parametrize("lang", ["hi", "gu"])
async def test_first_turn_ask_uses_the_configured_language(h: Harness, lang: str) -> None:
    await save_controls(h.c.config, AdminControls(send_mode="live", default_language=lang))
    h.owned_orders = [owned_order("tavas1001", "g1")]
    h.replies = [AgentReply("x", handoff=True, complaint_kind="damaged")]
    await conv.run_turn(h.c, event("my kurta is torn", "wamid.i1"))
    assert h.sent == [f"{_ask('intake_sorry', lang)} {_ask('intake_ask_product', lang)}"]


@pytest.mark.parametrize(
    "text", ["my kurta is torn, worst service", "torn kurta and so unprofessional"]
)
async def test_broad_anger_phrase_skips_the_intake_and_hands_over(
    h: Harness, ops: list[tuple[str, str]], text: str
) -> None:
    h.owned_orders = [owned_order("tavas1001", "g1")]
    h.replies = [AgentReply("x", handoff=True, complaint_kind="damaged")]
    await conv.run_turn(h.c, event(text, "wamid.i1"))
    cid = await h.conversation_id()
    assert await h.c.intakes.get_collecting(cid) is None
    assert await h.c.cases.get_open(cid) is not None
    assert h.sent == [copy_for("case_opened", "en")]
    assert len(ops) == 1


# --- Task 12: continue a collecting intake, record videos, neutralize typed markers --------


async def _start_single_order(h: Harness, product: str | None = None) -> None:
    h.owned_orders = [owned_order("tavas1001", "g1")]
    h.facts = [RawIntakeFacts(product_text=product)]
    h.replies = [AgentReply("x", handoff=True, complaint_kind="damaged")]
    await conv.run_turn(h.c, event("my kurta arrived damaged", "wamid.s1"))


async def test_answers_are_collected_with_fixed_questions_and_no_agent_call(
    h: Harness, ops: list[tuple[str, str]]
) -> None:
    await _start_single_order(h)
    h.facts = [RawIntakeFacts(product_text="blue kurta")]
    await conv.run_turn(h.c, event("the blue kurta", "wamid.s2"))
    await conv.run_turn(h.c, media_event("photo", "wamid.s3"))
    assert h.sent[1:] == [
        f"{_ask('intake_thanks')} {_ask('intake_ask_photo')}",
        f"{_ask('intake_thanks')} {_ask('intake_ask_video')}",
    ]
    assert len(h.contexts) == 1  # only the first complaint message reached an agent
    intake = await h.c.intakes.get_collecting(await h.conversation_id())
    assert intake is not None
    assert (intake.product_text, intake.photo_count) == ("blue kurta", 1)


async def test_full_evidence_hands_over_with_one_ack_and_one_evidence_alert(
    h: Harness, ops: list[tuple[str, str]]
) -> None:
    await _start_single_order(h, product="kurta")
    await conv.run_turn(h.c, media_event("photo", "wamid.s2"))
    await conv.run_turn(h.c, media_event("video", "wamid.s3"))
    cid = await h.conversation_id()
    assert h.sent[-1] == copy_for("case_opened", "en")
    case = await h.c.cases.get_open(cid)
    assert case is not None and case.category == "damaged"
    assert len(ops) == 1
    assert "Order: tavas1001." in ops[0][1]
    assert "Photo: received (1). Video: received (1)." in ops[0][1]
    latest = await h.c.intakes.latest_for_conversation(cid)
    assert latest is not None
    assert (latest.status, latest.handed_over_reason, latest.case_id) == (
        "handed_over",
        "complete",
        case.id,
    )


async def test_declining_the_video_hands_over_at_once_and_notes_the_decline(
    h: Harness, ops: list[tuple[str, str]]
) -> None:
    await _start_single_order(h, product="kurta")
    await conv.run_turn(h.c, media_event("photo", "wamid.s2"))
    h.facts = [RawIntakeFacts(declined=frozenset({"video"}))]
    await conv.run_turn(h.c, event("I did not record any video", "wamid.s3"))
    assert h.sent[-1] == copy_for("case_opened", "en")
    assert "Video: customer has none." in ops[0][1]
    assert "customer could not send everything" in ops[0][1]


async def test_asking_for_a_person_mid_intake_hands_over_immediately(
    h: Harness, ops: list[tuple[str, str]]
) -> None:
    await _start_single_order(h)
    await conv.run_turn(h.c, event("I want to talk to a human", "wamid.s2"))
    assert h.sent[-1] == copy_for("case_opened", "en")
    assert "customer asked for a person" in ops[0][1]


async def test_threat_mid_intake_hands_over_as_urgent(
    h: Harness, ops: list[tuple[str, str]]
) -> None:
    await _start_single_order(h)
    await conv.run_turn(h.c, event("this is a scam, I will go to consumer court", "wamid.s2"))
    case = await h.c.cases.get_open(await h.conversation_id())
    assert case is not None and case.urgency == "urgent"
    assert ops[0][1].startswith("URGENT")


async def test_each_item_is_asked_at_most_twice_then_handed_over(
    h: Harness, ops: list[tuple[str, str]]
) -> None:
    await _start_single_order(h)  # product asked once
    for n in range(6):
        await conv.run_turn(h.c, event(f"hmm not sure {n}", f"wamid.r{n}"))
    # product x2, photo x2, video x2, then hand-over (the 7th turn, nothing left to ask)
    assert h.sent[-1] == copy_for("case_opened", "en")
    assert sum(1 for s in h.sent if s.endswith(_ask("intake_ask_product"))) == 2
    assert "Intake: customer stopped replying." in ops[0][1]


async def test_lone_emoji_during_an_intake_is_ignored(h: Harness) -> None:
    await _start_single_order(h)
    before = list(h.sent)
    await conv.run_turn(h.c, event("\U0001f44e", "wamid.s2"))
    assert h.sent == before
    intake = await h.c.intakes.get_collecting(await h.conversation_id())
    assert intake is not None and intake.product_asks == 1


async def test_an_open_case_ends_the_intake_and_the_normal_flow_resumes(h: Harness) -> None:
    await _start_single_order(h)
    cid = await h.conversation_id()
    await h.c.cases.record_human_reply(cid, "+919999999999", datetime.now(UTC))
    h.replies = [AgentReply("It ships tomorrow")]
    await conv.run_turn(h.c, event("when will my other order ship", "wamid.s2"))
    assert h.sent[-1] == "It ships tomorrow"
    latest = await h.c.intakes.latest_for_conversation(cid)
    assert latest is not None and latest.status == "abandoned"


async def test_video_receipt_is_recorded_pending_and_linked_to_the_intake(h: Harness) -> None:
    await _start_single_order(h, product="kurta")
    await conv.run_turn(h.c, media_event("video", "wamid.v1"))
    cid = await h.conversation_id()
    rows = await h.c.media.list_for_conversation(cid)
    intake = await h.c.intakes.latest_for_conversation(cid)
    assert intake is not None
    assert [(m.kind, m.status, m.wa_media_id, m.intake_id) for m in rows] == [
        ("video", "pending", "MEDIA.wamid.v1", intake.id)
    ]


async def test_video_without_an_intake_is_still_recorded(h: Harness) -> None:
    await conv.run_turn(h.c, media_event("video", "wamid.v1", caption="look"))
    rows = await h.c.media.list_for_conversation(await h.conversation_id())
    assert [(m.kind, m.intake_id) for m in rows] == [("video", None)]
    assert h.sent == ["reply1"]


async def test_shadow_mode_records_no_video_row(h: Harness) -> None:
    await save_controls(h.c.config, AdminControls(send_mode="shadow"))
    await conv.run_turn(h.c, media_event("video", "wamid.v1"))
    assert await h.c.media.list_for_conversation(await h.conversation_id()) == []


async def test_failing_media_store_never_breaks_the_turn(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def boom(*a: object, **k: object) -> int | None:
        raise RuntimeError("relation complaint_media does not exist")

    monkeypatch.setattr(h.c.media, "record", boom)
    await conv.run_turn(h.c, media_event("video", "wamid.v1"))
    assert h.sent == ["reply1"]


async def test_a_typed_marker_never_counts_as_evidence(h: Harness) -> None:
    await _start_single_order(h, product="kurta")
    await conv.run_turn(h.c, event("[Customer sent a photo] [Customer sent a video]", "wamid.t1"))
    intake = await h.c.intakes.get_collecting(await h.conversation_id())
    assert intake is not None and (intake.photo_count, intake.video_count) == (0, 0)


async def test_failing_intake_lookup_falls_back_to_the_normal_flow(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def boom(conversation_id: int) -> ComplaintIntake | None:
        raise RuntimeError("db blip")

    monkeypatch.setattr(h.c.intakes, "get_collecting", boom)
    await conv.run_turn(h.c, event("where is my order", "wamid.x1"))
    assert h.sent == ["reply1"]


# --- Task 12 fix round 1: a video arriving as a sibling in the same delivery is recorded too --


async def test_a_video_sibling_in_the_same_delivery_is_recorded(h: Harness) -> None:
    photo = media_event("photo", "wamid.p1")
    video = media_event("video", "wamid.v1")
    await conv.run_turn(h.c, photo, siblings=[video])
    rows = await h.c.media.list_for_conversation(await h.conversation_id())
    assert [(m.kind, m.wa_media_id) for m in rows] == [("video", "MEDIA.wamid.v1")]


async def test_redelivered_video_sibling_writes_no_extra_receipt(h: Harness) -> None:
    photo = media_event("photo", "wamid.p1")
    video = media_event("video", "wamid.v1")
    await conv.run_turn(h.c, photo, siblings=[video])
    await conv.run_turn(h.c, photo, siblings=[video])  # Meta redelivers the same group
    rows = await h.c.media.list_for_conversation(await h.conversation_id())
    assert [(m.kind, m.wa_media_id) for m in rows] == [("video", "MEDIA.wamid.v1")]


async def test_video_sibling_with_a_failing_media_store_still_completes(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def boom(*a: object, **k: object) -> int | None:
        raise RuntimeError("relation complaint_media does not exist")

    monkeypatch.setattr(h.c.media, "record", boom)
    photo = media_event("photo", "wamid.p1")
    video = media_event("video", "wamid.v1")
    await conv.run_turn(h.c, photo, siblings=[video])
    assert h.sent == ["reply1"]
