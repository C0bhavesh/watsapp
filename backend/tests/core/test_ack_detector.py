import pytest

from app.core.ack_detector import is_pure_acknowledgement


@pytest.mark.parametrize(
    "text",
    [
        "Ok didi",
        "ok",
        "Okay",
        "OKK",
        "Hm 😋",
        "hmm",
        "👍",
        "🙏",
        "thanks",
        "Thank you",
        "thank you so much",
        "thx",
        "ok thanks",
        "Ok didi\n👍",
        "theek hai",
        "accha",
        "ठीक है",
        "ओके",
        "धन्यवाद",
        "ઓકે",
        "આભાર",
        "ok.",
        "Ok!!",
    ],
)
def test_pure_acknowledgements_are_detected(text: str) -> None:
    assert is_pure_acknowledgement(text) is True


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   ",
        "ok but where is my order",
        "ok?",
        "thanks, one more thing",
        "tavas1234",
        "123",
        "no",
        "cancel my order",
        "ok I want to cancel",
        "hello",
        "Hi",
    ],
)
def test_real_messages_are_not_acknowledgements(text: str) -> None:
    assert is_pure_acknowledgement(text) is False


def test_ok_answering_a_bot_question_is_not_suppressed() -> None:
    assert is_pure_acknowledgement("ok", "Should I check the status of tavas1234?") is False


def test_ok_after_a_statement_is_suppressed() -> None:
    assert is_pure_acknowledgement("ok", "Your order is shipped. Happy shopping!") is True


def test_question_far_back_in_the_last_bot_message_does_not_count() -> None:
    long_tail = "Did you know? " + ("Your order ships soon. " * 20)
    assert is_pure_acknowledgement("ok", long_tail) is True
