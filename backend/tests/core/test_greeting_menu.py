import pytest

from app.channels.copy import SUPPORTED_LANGUAGES, copy_for
from app.core.greeting_menu import (
    MENU_CHOICES,
    buy_reply,
    is_greeting,
    menu_message,
    menu_transcript,
    parse_menu_row_id,
    store_link_from_business,
)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Hi, I'd like some help with my order.", True),
        ("hi i’d like some help with my order", True),
        ("HI", True),
        ("hii", True),
        ("Hiiii!!", True),
        ("hello", True),
        ("Hello \U0001F44B", True),
        ("hlo", True),
        ("hey", True),
        ("hi there", True),
        ("hello ji", True),
        ("hi team", True),
        ("", False),
        ("   ", False),
        ("hi where is my order", False),
        ("hi?", False),
        ("hi 3733", False),
        ("tavas3733", False),
        ("high", False),
        ("hilo", False),
        ("help", False),
        ("hi मेरा ऑर्डर", False),
        ("ok", False),
        ("Hi, I'd like some help with my order. It is late", False),
    ],
)
def test_is_greeting(text: str, expected: bool) -> None:
    assert is_greeting(text) is expected


@pytest.mark.parametrize(
    ("row_id", "expected"),
    [
        ("menu:track", "track"),
        ("menu:return", "return"),
        ("menu:buy", "buy"),
        ("menu:team", "team"),
        ("menu:TRACK", None),
        ("menu:", None),
        ("menu:track:x", None),
        (" menu:track", None),
        ("order:confirm:gid://shopify/Order/1", None),
        ("", None),
    ],
)
def test_parse_menu_row_id(row_id: str, expected: str | None) -> None:
    assert parse_menu_row_id(row_id) == expected


@pytest.mark.parametrize("language", SUPPORTED_LANGUAGES)
def test_menu_message_has_the_four_rows_in_order(language: str) -> None:
    menu = menu_message(language)
    assert [row_id for row_id, _title in menu.rows] == [f"menu:{c}" for c in MENU_CHOICES]
    assert menu.body == copy_for("menu_body", language)
    transcript = menu_transcript(language)
    assert transcript.startswith(menu.body)
    for _row_id, title in menu.rows:
        assert f"- {title}" in transcript


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ('{"website": "https://thetavas.com"}', "https://thetavas.com"),
        ('{"website": " https://thetavas.com "}', "https://thetavas.com"),
        ('{"website": "http://thetavas.com"}', None),
        ('{"website": ""}', None),
        ('{"website": 5}', None),
        ("[]", None),
        ("not json", None),
    ],
)
def test_store_link_from_business(raw: str, expected: str | None) -> None:
    assert store_link_from_business(raw) == expected


def test_buy_reply_with_and_without_a_link() -> None:
    with_link = buy_reply("en", "https://thetavas.com")
    assert with_link.endswith("https://thetavas.com")
    assert buy_reply("en", None) == copy_for("menu_buy_no_link", "en")
