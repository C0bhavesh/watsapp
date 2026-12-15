import pytest

from app.core.language_pref import detect_language_switch, is_language_keyword_only


@pytest.mark.parametrize(
    "text",
    ["hindi", "Hindi", " HINDI ", "hindi.", "हिंदी", "हिन्दी", "hindi please", "hindi me bhejo"],
)
def test_hindi_keyword_switches_to_hindi(text: str) -> None:
    assert detect_language_switch(text) == "hi"


@pytest.mark.parametrize("text", ["english", "English", "ENGLISH!", "इंग्लिश", "english please"])
def test_english_keyword_switches_to_english(text: str) -> None:
    assert detect_language_switch(text) == "en"


def test_devanagari_message_switches_to_hindi() -> None:
    assert detect_language_switch("मेरा ऑर्डर कहाँ है") == "hi"


@pytest.mark.parametrize(
    "text",
    [
        "mera order kab aayega",  # Hinglish stays English: no switch
        "where is my order",
        "",
        "#TAVAS4012 मेरा",  # mostly Latin/digits: below the Devanagari threshold
        "I don't speak hindi well but ok",  # keyword must be a standalone short request
    ],
)
def test_no_switch(text: str) -> None:
    assert detect_language_switch(text) is None


@pytest.mark.parametrize("text", ["hindi", " Hindi. ", "हिंदी", "english"])
def test_keyword_only(text: str) -> None:
    assert is_language_keyword_only(text) is True


@pytest.mark.parametrize("text", ["hindi me bhejo", "मेरा ऑर्डर कहाँ है", "where is my order"])
def test_not_keyword_only(text: str) -> None:
    assert is_language_keyword_only(text) is False


@pytest.mark.parametrize(
    "text",
    [
        "hindi nahi aati",
        "english nahi aati",
        "no hindi",
        "not english",
        "don't want hindi",
        "dont want hindi",
        "hindi mat bhejo",
        "Hindi nahin",
        "हिंदी नहीं आती",
        "इंग्लिश नहीं",
        "नहीं",
        "नहीं।",
    ],
)
def test_negated_language_request_does_not_switch(text: str) -> None:
    assert detect_language_switch(text) is None


def test_devanagari_message_with_a_negation_but_no_keyword_still_switches() -> None:
    # "My order has not arrived": a Hindi message, not a refusal of a language.
    assert detect_language_switch("मेरा ऑर्डर नहीं आया") == "hi"


@pytest.mark.parametrize("text", ["इंग्लिश।", "इंग्लिश॥", "हिंदी।"])
def test_danda_is_stripped_like_punctuation(text: str) -> None:
    expected = "en" if text.startswith("इंग्लिश") else "hi"
    assert detect_language_switch(text) == expected
    assert is_language_keyword_only(text) is True
