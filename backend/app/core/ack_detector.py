"""Deterministic detector for pure acknowledgement messages ("ok", "hm", a thumbs-up).

Such messages get no reply: answering them produced the robotic "Take your time... Have a
wonderful day" chains in production (2026-12-08). Runs before the LLM, so a suppressed message
costs nothing. Conservative by design: any "?", any non-ack word or any digit means the message
is real content and goes to the normal pipeline.
"""

import re
import unicodedata
from typing import Literal

# Words that, on their own or combined, carry no request. Latin (en/hinglish), Devanagari, Gujarati.
_ACK_TOKENS = frozenset(
    {
        "ok",
        "okay",
        "okk",
        "okkk",
        "okie",
        "k",
        "kk",
        "hm",
        "hmm",
        "hmmm",
        "mm",
        "mmm",
        "thanks",
        "thank",
        "you",
        "so",
        "much",
        "thx",
        "ty",
        "tysm",
        "thankyou",
        "noted",
        "theek",
        "thik",
        "hai",
        "accha",
        "acha",
        "achha",
        "haan",
        "han",
        "ji",
        "got",
        "it",
        "done",
        "fine",
        "cool",
        "alright",
        "sure",
        "yes",
        "yep",
        "yup",
        "bye",
        "didi",
        "bhaiya",
        "bhai",
        "sir",
        "madam",
        "maam",
        "dear",
        "ठीक",
        "है",
        "ओके",
        "धन्यवाद",
        "शुक्रिया",
        "जी",
        "हाँ",
        "हां",
        "अच्छा",
        "ઓકે",
        "આભાર",
        "ઠીક",
        "છે",
        "હા",
        "સારું",
    }
)
# A message needs at least one of these to count as an acknowledgement ("didi" alone is a greeting).
# Bare affirmatives (yes/sure/haan/done/...) are deliberately NOT core: alone they can be an answer
# to a confirmation prompt, so they go to the AI. They stay in _ACK_TOKENS so "ok yes" is
# suppressed.
_CORE_TOKENS = frozenset(
    {
        "ok",
        "okay",
        "okk",
        "okkk",
        "okie",
        "k",
        "kk",
        "hm",
        "hmm",
        "hmmm",
        "mm",
        "mmm",
        "thanks",
        "thank",
        "thx",
        "ty",
        "tysm",
        "thankyou",
        "noted",
        "theek",
        "thik",
        "accha",
        "acha",
        "achha",
        "got",
        "alright",
        "bye",
        "ठीक",
        "ओके",
        "धन्यवाद",
        "शुक्रिया",
        "अच्छा",
        "ઓકે",
        "આભાર",
        "ઠીક",
        "સારું",
    }
)
# No check-mark: it can mean "done/confirmed", so it is never a pure acknowledgement.
_ACK_EMOJI = frozenset("👍🙏😊😋😀🙂👌❤💖🤝😍🥰😄😁🙌💐🌸👏☺✨")
# Variation selector, zero-width joiner, zero-width space and the five skin-tone modifiers.
_STRIP_TABLE = {
    cp: None for cp in (0xFE0F, 0x200D, 0x200B, 0x1F3FB, 0x1F3FC, 0x1F3FD, 0x1F3FE, 0x1F3FF)
}
# Latin/digits, Devanagari (U+0900-U+097F) and Gujarati (U+0A80-U+0AFF).
_TOKEN_RE = re.compile(r"[a-z0-9\u0900-\u097f\u0a80-\u0aff]+")
# A question counts only when it is near the END of the bot's last message.
_QUESTION_TAIL_CHARS = 120

LoneEmoji = Literal["positive", "negative", "neutral"]
# A lone emoji from this set gets one fixed "what went wrong?" reply (spec 2026-12-09, 1.5).
NEGATIVE_EMOJI = frozenset("👎😡😠🤬😤💔😞😔😢☹🙁😒😩😫")
# Separators allowed around a lone emoji ("👍 !").
_EMOJI_SEPARATORS = frozenset(" \t\r\n.,!~*_-")


def _is_emoji(ch: str) -> bool:
    cp = ord(ch)
    return (
        0x1F000 <= cp <= 0x1FAFF
        or 0x2600 <= cp <= 0x27BF
        or 0x2B00 <= cp <= 0x2BFF
        or unicodedata.category(ch) == "So"
    )


def bot_asked_question(last_assistant_text: str | None) -> bool:
    """True when the bot's previous message ended (within its tail) with a question."""
    return last_assistant_text is not None and "?" in last_assistant_text[-_QUESTION_TAIL_CHARS:]


def classify_lone_emoji(text: str) -> LoneEmoji | None:
    """Classify a message made ONLY of emoji; ``None`` for anything else.

    A lone emoji never opens a case: a negative one gets one fixed question, a positive or
    neutral one gets no reply unless it answers a bot question. Any letter, digit or "?" makes
    the message real content (``None``) for the normal pipeline.
    """
    chars = [ch for ch in _normalise(text) if ch not in _EMOJI_SEPARATORS]
    if not chars or not all(_is_emoji(ch) for ch in chars):
        return None
    if any(ch in NEGATIVE_EMOJI for ch in chars):
        return "negative"
    if all(ch in _ACK_EMOJI for ch in chars):
        return "positive"
    return "neutral"


def _normalise(text: str) -> str:
    return unicodedata.normalize("NFKC", text).lower().translate(_STRIP_TABLE)


def is_pure_acknowledgement(text: str, last_assistant_text: str | None = None) -> bool:
    """True when ``text`` is only an acknowledgement and needs no reply.

    ``last_assistant_text`` is the bot's previous message: if it ended with a question, a bare
    "ok" is an ANSWER to it and must reach the normal pipeline.
    """
    if not text.strip():
        return False
    if "?" in text:
        return False
    if bot_asked_question(last_assistant_text):
        return False
    normalised = _normalise(text)
    saw_emoji = any(ch in _ACK_EMOJI for ch in normalised)
    stripped = "".join(" " if ch in _ACK_EMOJI else ch for ch in normalised)
    tokens = _TOKEN_RE.findall(stripped)
    leftovers = re.sub(r"[\s.,!~*_\-]+", "", _TOKEN_RE.sub("", stripped))
    if leftovers:
        return False  # some other symbol/emoji we do not recognise: treat as content
    if not tokens:
        return saw_emoji
    if any(tok not in _ACK_TOKENS for tok in tokens):
        return False
    return any(tok in _CORE_TOKENS for tok in tokens) or saw_emoji
