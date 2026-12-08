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


_CONFIRM_PROMPT = "Reply YES to confirm cancellation of tavas1234."


@pytest.mark.parametrize("text", ["yes", "sure", "haan", "done", "fine", "cool", "हाँ", "हां", "હા"])
@pytest.mark.parametrize("last", [None, _CONFIRM_PROMPT])
def test_bare_affirmatives_go_to_the_ai(text: str, last: str | None) -> None:
    assert is_pure_acknowledgement(text, last) is False


@pytest.mark.parametrize("text", ["ok yes", "ok done", "ok sure", "ok हां", "ठीक है हां"])
def test_ok_combined_with_affirmative_is_suppressed(text: str) -> None:
    assert is_pure_acknowledgement(text) is True


@pytest.mark.parametrize("text", ["\U0001f44d\U0001f3fd", "\U0001f64f\U0001f3fb", "❤️"])
def test_skin_tone_and_variation_selector_emoji_are_acknowledgements(text: str) -> None:
    assert is_pure_acknowledgement(text) is True


@pytest.mark.parametrize("text", ["✅", "ok ✅", "\U0001f44d cancel", "ok 123", "ok :)"])
def test_ambiguous_or_mixed_content_is_not_suppressed(text: str) -> None:
    assert is_pure_acknowledgement(text) is False


def test_question_tail_boundary_is_exactly_120_chars() -> None:
    at_boundary = "?" + "x" * 119  # "?" at index -120
    beyond = "?" + "x" * 120  # "?" at index -121
    assert is_pure_acknowledgement("ok", at_boundary) is False
    assert is_pure_acknowledgement("ok", beyond) is True
