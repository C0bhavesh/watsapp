"""Greeting menu (chat quality improvements, 2026-12-09): pure detection, row ids and copy.

201 production chats opened with WhatsApp's pre-filled "Hi, I'd like some help with my order.";
87% of those senders had no order under their phone, and asking them for an order ID lost most of
them. A greeting now gets ONE fixed list menu (no LLM), and a tapped row is routed
deterministically by core/conversation.py. Conservative: any digit, "?" or non-Latin word means
real content, which goes to the normal pipeline.
"""

import json
import re
import unicodedata
from dataclasses import dataclass
from typing import Final, Literal

from app.channels.copy import copy_for

MenuChoice = Literal["track", "return", "buy", "team"]
MENU_ROW_PREFIX: Final = "menu:"
MENU_CHOICES: Final[tuple[MenuChoice, ...]] = ("track", "return", "buy", "team")
_ROW_COPY_KEYS: Final[dict[MenuChoice, str]] = {
    "track": "menu_row_track",
    "return": "menu_row_return",
    "buy": "menu_row_buy",
    "team": "menu_row_team",
}

# The WhatsApp pre-filled opener after _normalise (apostrophes dropped, punctuation to spaces).
_PREFILLED_OPENER: Final = "hi id like some help with my order"
# hi / hii / hiii, hello / helo / hellooo, hlo, hey.
_GREETING_WORD_RE: Final = re.compile(r"(?:h+i+|hel+o+|hlo+|hey+)\Z")
# Words that may follow the greeting word without making it a request.
_FILLERS: Final = frozenset({"there", "ji", "sir", "maam", "mam", "dear", "team"})


def _normalise(text: str) -> str:
    folded = unicodedata.normalize("NFKC", text).lower()
    folded = folded.replace("’", "").replace("'", "")
    return " ".join(re.sub(r"[^a-z0-9]+", " ", folded).split())


def is_greeting(text: str) -> bool:
    """True for the pre-filled opener or a bare greeting ("hi", "hello ji")."""
    if "?" in text or any(ch.isdigit() for ch in text):
        return False
    if any(ch.isalpha() and not ch.isascii() for ch in text):
        return False
    normalised = _normalise(text)
    if normalised == _PREFILLED_OPENER:
        return True
    tokens = normalised.split()
    if not tokens or len(tokens) > 2:
        return False
    if not _GREETING_WORD_RE.match(tokens[0]):
        return False
    return all(token in _FILLERS for token in tokens[1:])


def parse_menu_row_id(row_id: str) -> MenuChoice | None:
    """The menu choice for a tapped row id ("menu:track"), or None for any other id."""
    if not row_id.startswith(MENU_ROW_PREFIX):
        return None
    tail = row_id[len(MENU_ROW_PREFIX) :]
    for choice in MENU_CHOICES:
        if tail == choice:
            return choice
    return None


@dataclass(frozen=True)
class MenuMessage:
    body: str
    button: str
    section_title: str
    rows: tuple[tuple[str, str], ...]


def menu_message(language: str) -> MenuMessage:
    return MenuMessage(
        body=copy_for("menu_body", language),
        button=copy_for("menu_button", language),
        section_title=copy_for("menu_section", language),
        rows=tuple(
            (f"{MENU_ROW_PREFIX}{choice}", copy_for(_ROW_COPY_KEYS[choice], language))
            for choice in MENU_CHOICES
        ),
    )


def menu_transcript(language: str) -> str:
    """The text persisted for the menu turn: what the admin thread and the LLM history see."""
    menu = menu_message(language)
    return "\n".join([menu.body, *(f"- {title}" for _row_id, title in menu.rows)])


def store_link_from_business(raw: str) -> str | None:
    """The https store website from the owner-editable business knowledge JSON, or None."""
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    website = data.get("website")
    if not isinstance(website, str):
        return None
    link = website.strip()
    return link if link.startswith("https://") and " " not in link else None


def buy_reply(language: str, store_link: str | None) -> str:
    if store_link:
        return copy_for("menu_buy", language).format(store_link=store_link)
    return copy_for("menu_buy_no_link", language)
