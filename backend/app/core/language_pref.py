"""Customer language switch detection (spec 2026-12-15 §7). Pure, no I/O.

A switch is a deliberate request: the keyword alone or at the start of a short message
("hindi", "hindi please", "हिंदी"), or a message written mostly in Devanagari. Hinglish
(Roman-script Hindi) never switches. A negated request ("hindi nahi aati", "no english") or a
bare "no" ("नहीं") never switches either: refusing a language is not asking for it.
"""

import re
from typing import Literal

Lang = Literal["en", "hi"]

_HI_KEYWORDS = ("hindi", "हिंदी", "हिन्दी")
_EN_KEYWORDS = ("english", "इंग्लिश")
_MAX_KEYWORD_MESSAGE_WORDS = 4
_DEVANAGARI_THRESHOLD = 0.6
# Keeps word characters, whitespace and the Devanagari block (its vowel signs are not \w), except
# the danda/double danda (U+0964/U+0965), which are sentence punctuation.
_PUNCT_RE = re.compile(r"[^\w\s\u0900-\u0963\u0966-\u097f]")
_APOSTROPHE_RE = re.compile(r"['\u2019]")
# "na" is left out on purpose: "hindi mein bhejo na" is an emphatic please, not a refusal.
_NEGATIONS = frozenset(
    {
        "no",
        "not",
        "dont",
        "doesnt",
        "cant",
        "cannot",
        "never",
        "nahi",
        "nahin",
        "nhi",
        "nai",
        "mat",
        "नहीं",
        "नही",
        "मत",
    }
)


def _words(text: str) -> list[str]:
    # Apostrophes are dropped (not spaced) so "don't" stays one word, "dont".
    return _PUNCT_RE.sub(" ", _APOSTROPHE_RE.sub("", text.casefold())).split()


def _is_negated(words: list[str]) -> bool:
    """A language keyword next to a negation, or a message that is only negations."""
    negations = [w for w in words if w in _NEGATIONS]
    if not negations:
        return False
    if len(negations) == len(words):
        return True
    return any(w in _HI_KEYWORDS or w in _EN_KEYWORDS for w in words)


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
    words = _words(text)
    if _is_negated(words):
        return None
    keyword = _keyword_lang(words)
    if keyword is not None:
        return keyword
    return "hi" if _mostly_devanagari(text) else None


def is_language_keyword_only(text: str) -> bool:
    words = _words(text)
    return len(words) == 1 and _keyword_lang(words) is not None
