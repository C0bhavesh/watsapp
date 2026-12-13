import pytest

from app.core.ack_detector import (
    bot_asked_question,
    classify_lone_emoji,
    is_pure_acknowledgement,
)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("\U0001f44e", "negative"),  # thumbs down
        ("\U0001f44e\U0001f3fd", "negative"),  # thumbs down + skin tone
        ("\U0001f621\U0001f621", "negative"),  # two angry faces
        ("\U0001f494", "negative"),  # broken heart
        ("☹️", "negative"),  # frowning face with variation selector
        ("\U0001f44d\U0001f44e", "negative"),  # thumbs up + down: negative wins
        ("\U0001f624 !!", "negative"),  # steam face + punctuation
        ("\U0001f44d", "positive"),  # thumbs up
        ("\U0001f64f\U0001f3fb", "positive"),  # folded hands + skin tone
        ("❤️", "positive"),  # red heart
        ("\U0001f44d .", "positive"),
        ("\U0001f914", "neutral"),  # thinking face
        ("\U0001f389", "neutral"),  # party popper
        ("\U0001f602", "neutral"),  # tears of joy
        ("\U0001f62d", "neutral"),  # loudly crying
    ],
)
def test_lone_emoji_is_classified(text: str, expected: str) -> None:
    assert classify_lone_emoji(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   ",
        "ok \U0001f44e",
        "\U0001f44e bad product",
        "\U0001f44e?",
        "1️⃣",  # keycap one: contains a digit
        "no",
        "?",
        "...",
    ],
)
def test_anything_but_a_lone_emoji_is_not_classified(text: str) -> None:
    assert classify_lone_emoji(text) is None


@pytest.mark.parametrize(
    ("last", "asked"),
    [
        (None, False),
        ("Your order is shipped.", False),
        ("Should I check tavas1234?", True),
        ("Did you know? " + ("Your order ships soon. " * 20), False),
    ],
)
def test_bot_asked_question_only_counts_the_tail(last: str | None, asked: bool) -> None:
    assert bot_asked_question(last) is asked


def test_pure_acknowledgement_behaviour_is_unchanged() -> None:
    assert is_pure_acknowledgement("\U0001f44d") is True
    assert is_pure_acknowledgement("\U0001f44e") is False
    assert is_pure_acknowledgement("ok", "Should I check your order?") is False
