"""Customer language switch detection (spec 2026-12-15 §7). Pure, no I/O.

A switch is a deliberate request: the keyword alone or at the start of a short message
("hindi", "hindi please", "हिंदी"), or a message written mostly in Devanagari. Hinglish
(Roman-script Hindi) never switches.
"""

import re
from typing import Literal

Lang = Literal["en", "hi"]

_HI_KEYWORDS = ("hindi", "हिंदी", "हिन्दी")
_EN_KEYWORDS = ("english", "इंग्लिश")
_MAX_KEYWORD_MESSAGE_WORDS = 4
_DEVANAGARI_THRESHOLD = 0.6
_PUNCT_RE = re.compile(r"[^\w\sऀ-ॿ]")


def _words(text: str) -> list[str]:
    return _PUNCT_RE.sub(" ", text.casefold()).split()


def _keyword_lang(words: list[str]) -> Lang | None:
    if not words or len(words) > _MAX_KEYWORD_MESSAGE_WORDS:
        return None
    if words[0] in _HI_KEYWORDS:
        return "hi"
    if words[0] in _EN_KEYWORDS:
        return "en"
    return None


def _mostly_devanagari(text: str) -> bool:
    letters = [ch for ch in text if ch.isalpha()]
    if not letters:
        return False
    deva = sum(1 for ch in letters if "ऀ" <= ch <= "ॿ")
    return deva / len(letters) >= _DEVANAGARI_THRESHOLD


def detect_language_switch(text: str) -> Lang | None:
    keyword = _keyword_lang(_words(text))
    if keyword is not None:
        return keyword
    return "hi" if _mostly_devanagari(text) else None


def is_language_keyword_only(text: str) -> bool:
    words = _words(text)
    return len(words) == 1 and _keyword_lang(words) is not None
