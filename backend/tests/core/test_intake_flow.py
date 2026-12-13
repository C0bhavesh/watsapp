from datetime import UTC, datetime, timedelta

import pytest

from app.channels.copy import copy_for
from app.core.intake_flow import (
    MAX_ASKS,
    STALL_AFTER,
    IntakeDecision,
    IntakeFacts,
    decide_intake,
    intake_reply,
    match_owned_order,
    missing_items,
    should_collect_first,
    stall_due,
)
from app.core.intake_models import ComplaintIntake

T0 = datetime(2026, 12, 9, 10, 0, tzinfo=UTC)
NOW = T0 + timedelta(minutes=5)


def _intake(**overrides: object) -> ComplaintIntake:
    base: dict[str, object] = dict(
        id=1,
        conversation_id=7,
        phone_e164="+919999999999",
        kind="damaged",
        order_needed=False,
        order_gid="gid://shopify/Order/1001",
        order_name="tavas1001",
        product_text=None,
        photo_count=0,
        video_count=0,
        order_asks=0,
        product_asks=0,
        photo_asks=0,
        video_asks=0,
        started_at=T0,
        last_customer_msg_at=T0,
        status="collecting",
        handed_over_reason=None,
        case_id=None,
    )
    base.update(overrides)
    return ComplaintIntake(**base)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("overrides", "facts", "action", "reason"),
    [
        # one order auto-selected: product is the first question
        ({}, IntakeFacts(), "ask_product", None),
        # several orders and none chosen: order first
        (
            {"order_needed": True, "order_gid": None, "order_name": None},
            IntakeFacts(),
            "ask_order",
            None,
        ),
        # customer names their order: next is product
        (
            {"order_needed": True, "order_gid": None, "order_name": None},
            IntakeFacts(order_gid="g2", order_name="tavas1002"),
            "ask_product",
            None,
        ),
        # no linked order at all: order is never asked
        (
            {"order_needed": False, "order_gid": None, "order_name": None},
            IntakeFacts(),
            "ask_product",
            None,
        ),
        ({"product_text": "kurta"}, IntakeFacts(), "ask_photo", None),
        ({"product_text": "kurta"}, IntakeFacts(photos=1), "ask_video", None),
        (
            {"product_text": "kurta", "photo_count": 1},
            IntakeFacts(videos=1),
            "hand_over",
            "complete",
        ),
        # declining the last missing item: nothing left to ask, handed over as declined
        (
            {"product_text": "kurta", "photo_count": 1},
            IntakeFacts(declined=frozenset({"video"})),
            "hand_over",
            "customer_declined",
        ),
        # declining one item keeps collecting the rest
        ({"product_text": "kurta"}, IntakeFacts(declined=frozenset({"photo"})), "ask_video", None),
        # a previously declined item is never asked again
        ({"product_text": "kurta", "declined": ("photo",)}, IntakeFacts(), "ask_video", None),
        # declined plus the rest asked out: still reported as declined, not stalled
        (
            {"product_text": "kurta", "declined": ("photo",), "video_asks": 2},
            IntakeFacts(),
            "hand_over",
            "customer_declined",
        ),
        # declined plus the rest received: declined, not complete
        (
            {"product_text": "kurta", "declined": ("photo",)},
            IntakeFacts(videos=1),
            "hand_over",
            "customer_declined",
        ),
        # escalation wins over a decline in the same message
        (
            {"product_text": "kurta"},
            IntakeFacts(declined=frozenset({"photo"}), wants_person=True),
            "hand_over",
            "escalated",
        ),
        # a counter of 1 still asks
        ({"product_asks": 1}, IntakeFacts(), "ask_product", None),
        # the order asked twice moves on to the product
        (
            {"order_needed": True, "order_gid": None, "order_name": None, "order_asks": 2},
            IntakeFacts(),
            "ask_product",
            None,
        ),
        # declining an item already received is ignored
        (
            {"product_text": "kurta", "photo_count": 1},
            IntakeFacts(declined=frozenset({"photo"})),
            "ask_video",
            None,
        ),
        ({}, IntakeFacts(wants_person=True), "hand_over", "escalated"),
        ({}, IntakeFacts(threat=True), "hand_over", "escalated"),
        # an item asked MAX_ASKS times is skipped
        ({"product_asks": MAX_ASKS}, IntakeFacts(), "ask_photo", None),
        # everything asked twice and still missing: stalled
        (
            {"product_asks": 2, "photo_asks": 2, "video_asks": 2},
            IntakeFacts(),
            "hand_over",
            "stalled",
        ),
    ],
)
def test_decide_intake_table(
    overrides: dict[str, object], facts: IntakeFacts, action: str, reason: str | None
) -> None:
    decision = decide_intake(_intake(**overrides), facts, NOW)
    assert decision.action == action
    assert decision.reason == reason


def test_asking_increments_only_that_items_counter_and_stamps_the_message_time() -> None:
    decision = decide_intake(_intake(), IntakeFacts(), NOW)
    assert decision.intake.product_asks == 1
    assert (decision.intake.photo_asks, decision.intake.video_asks) == (0, 0)
    assert decision.intake.last_customer_msg_at == NOW
    assert decision.intake.status == "collecting"


def test_facts_never_overwrite_collected_values_and_media_adds_up() -> None:
    intake = _intake(product_text="kurta", photo_count=1)
    decision = decide_intake(
        intake,
        IntakeFacts(order_gid="other", order_name="tavas9999", product_text="saree", photos=2),
        NOW,
    )
    assert decision.intake.order_gid == "gid://shopify/Order/1001"
    assert decision.intake.product_text == "kurta"
    assert decision.intake.photo_count == 3


def test_progressed_is_set_only_when_a_missing_item_arrives() -> None:
    assert decide_intake(_intake(), IntakeFacts(product_text="kurta"), NOW).progressed is True
    assert decide_intake(_intake(), IntakeFacts(), NOW).progressed is False
    extra_photo = decide_intake(_intake(photo_count=1), IntakeFacts(photos=1), NOW)
    assert extra_photo.progressed is False


def test_missing_items_follows_the_checklist_order() -> None:
    assert missing_items(_intake(order_needed=True, order_gid=None)) == [
        "order",
        "product",
        "photo",
        "video",
    ]


@pytest.mark.parametrize(
    ("kind", "text", "expected"),
    [
        ("damaged", "my kurta arrived torn", True),
        ("wrong_item", "I got the wrong colour", True),
        (None, "my kurta arrived torn", False),
        ("damaged", "torn kurta, this is a scam", False),
        ("damaged", "torn kurta, I want to talk to a human", False),
        ("damaged", "very unprofessional, the kurta is torn", False),
    ],
)
def test_should_collect_first(kind: str | None, text: str, expected: bool) -> None:
    assert should_collect_first(kind, text) is expected  # type: ignore[arg-type]


OWNED = [("tavas1001", "g1"), ("tavas1002", "g2")]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("tavas1002", ("tavas1002", "g2")),
        ("TAVAS1001", ("tavas1001", "g1")),
        ("#1002", ("tavas1002", "g2")),
        ("1001", ("tavas1001", "g1")),
        ("tavas1003", None),
        ("", None),
        (None, None),
        ("abc", None),
    ],
)
def test_match_owned_order(raw: str | None, expected: tuple[str, str] | None) -> None:
    assert match_owned_order(raw, OWNED) == expected


def test_stall_due_boundary() -> None:
    intake = _intake(last_customer_msg_at=T0)
    assert stall_due(intake, T0 + STALL_AFTER - timedelta(seconds=1)) is False
    assert stall_due(intake, T0 + STALL_AFTER) is True
    assert stall_due(_intake(status="handed_over"), T0 + timedelta(days=1)) is False


def _decision(action: str, progressed: bool = False) -> IntakeDecision:
    return IntakeDecision(action, _intake(), None, progressed)  # type: ignore[arg-type]


def test_first_question_is_prefixed_with_the_apology() -> None:
    text = intake_reply(_decision("ask_product"), "en", [], first_turn=True)
    assert text == f"{copy_for('intake_sorry', 'en')} {copy_for('intake_ask_product', 'en')}"


def test_progress_is_thanked_and_a_repeat_is_bare() -> None:
    thanked = intake_reply(_decision("ask_photo", True), "hi", [], first_turn=False)
    assert thanked == f"{copy_for('intake_thanks', 'hi')} {copy_for('intake_ask_photo', 'hi')}"
    bare = intake_reply(_decision("ask_photo", False), "hi", [], first_turn=False)
    assert bare == copy_for("intake_ask_photo", "hi")


def test_order_question_lists_at_most_five_orders() -> None:
    names = [f"tavas10{n:02d}" for n in range(8)]
    text = intake_reply(_decision("ask_order"), "en", names, first_turn=False)
    assert "tavas1000, tavas1001, tavas1002, tavas1003, tavas1004." in text
    assert "tavas1005" not in text


def test_hand_over_reply_is_the_case_ack() -> None:
    assert intake_reply(_decision("hand_over"), "gu", [], first_turn=False) == copy_for(
        "case_opened", "gu"
    )


def test_a_decline_is_persisted_on_the_new_intake_and_only_for_missing_items() -> None:
    intake = _intake(product_text="kurta", photo_count=1)
    decision = decide_intake(intake, IntakeFacts(declined=frozenset({"video", "photo"})), NOW)
    assert decision.intake.declined == ("video",)
    kept = decide_intake(_intake(declined=("video",)), IntakeFacts(), NOW)
    assert kept.intake.declined == ("video",)


def test_declining_alone_is_not_progress() -> None:
    decision = decide_intake(_intake(), IntakeFacts(declined=frozenset({"photo"})), NOW)
    assert decision.progressed is False


def test_missing_items_skips_declined_items() -> None:
    assert missing_items(_intake(declined=("photo",))) == ["product", "video"]


def test_a_counter_of_one_rises_to_two() -> None:
    decision = decide_intake(_intake(product_asks=1), IntakeFacts(), NOW)
    assert decision.intake.product_asks == 2


def test_negative_media_counts_are_clamped() -> None:
    decision = decide_intake(
        _intake(photo_count=2, video_count=1), IntakeFacts(photos=-5, videos=-5), NOW
    )
    assert (decision.intake.photo_count, decision.intake.video_count) == (2, 1)


def test_the_input_intake_is_not_mutated() -> None:
    intake = _intake()
    before = repr(intake)
    decide_intake(intake, IntakeFacts(product_text="kurta", photos=1), NOW)
    assert repr(intake) == before


def test_naive_datetimes_are_rejected() -> None:
    naive = datetime(2026, 12, 9, 10, 5)
    with pytest.raises(ValueError):
        decide_intake(_intake(), IntakeFacts(), naive)
    with pytest.raises(ValueError):
        stall_due(_intake(), naive)
    with pytest.raises(ValueError):
        stall_due(_intake(last_customer_msg_at=datetime(2026, 12, 9, 10, 0)), NOW)
    with pytest.raises(ValueError):
        decide_intake(
            _intake(last_customer_msg_at=datetime(2026, 12, 9, 10, 0)), IntakeFacts(), NOW
        )


@pytest.mark.parametrize("status", ["handed_over", "abandoned"])
def test_deciding_on_a_closed_intake_is_a_caller_bug(status: str) -> None:
    with pytest.raises(ValueError):
        decide_intake(_intake(status=status), IntakeFacts(), NOW)


def test_two_owned_orders_with_the_same_digits_do_not_match() -> None:
    owned = [("tavas1001", "g1"), ("TAVAS-1001", "g9")]
    assert match_owned_order("1001", owned) is None
