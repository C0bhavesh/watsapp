"""Deterministic detector for pure acknowledgement messages ("ok", "hm", a thumbs-up).

Such messages get no reply: answering them produced the robotic "Take your time... Have a
wonderful day" chains in production (2026-12-08). Runs before the LLM, so a suppressed message
costs nothing. Conservative by design: any "?", any non-ack word or any digit means the message
is real content and goes to the normal pipeline.
"""

import re
import unicodedata

# Words that, on their own or combined, carry no request. Latin (en/hinglish), Devanagari, Gujarati.
_ACK_TOKENS = frozenset(
    {
        "ok", "okay", "okk", "okkk", "okie", "k", "kk", "hm", "hmm", "hmmm", "mm", "mmm",
        "thanks", "thank", "you", "so", "much", "thx", "ty", "tysm", "thankyou", "noted",
        "theek", "thik", "hai", "accha", "acha", "achha", "haan", "han", "ji", "got", "it",
        "done", "fine", "cool", "alright", "sure", "yes", "yep", "yup", "bye",
        "didi", "bhaiya", "bhai", "sir", "madam", "maam", "dear",
        "ठीक", "है", "ओके", "धन्यवाद", "शुक्रिया", "जी", "हाँ", "अच्छा",
        "ઓકે", "આભાર", "ઠીક", "છે", "હા", "સારું",
    }
)
# A message needs at least one of these to count as an acknowledgement ("didi" alone is a greeting).
_CORE_TOKENS = frozenset(
    {
        "ok", "okay", "okk", "okkk", "okie", "k", "kk", "hm", "hmm", "hmmm", "mm", "mmm",
        "thanks", "thank", "thx", "ty", "tysm", "thankyou", "noted", "theek", "thik", "accha",
        "acha", "achha", "haan", "han", "got", "done", "fine", "cool", "alright", "sure",
        "yes", "yep", "yup", "bye",
        "ठीक", "ओके", "धन्यवाद", "शुक्रिया", "अच्छा", "ઓકે", "આભાર", "ઠીક", "સારું",
    }
)
_ACK_EMOJI = frozenset("👍🙏😊😋😀🙂👌❤💖✅🤝😍🥰😄😁🙌💐🌸👏☺✨")
_VARIATION_AND_JOINERS = {"️": "", "‍": "", "​": ""}
_TOKEN_RE = re.compile(r"[a-z0-9ऀ-ॿ઀-૿]+")
# A question counts only when it is near the END of the bot's last message.
_QUESTION_TAIL_CHARS = 120


def _normalise(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).lower()
    for src, dst in _VARIATION_AND_JOINERS.items():
        text = text.replace(src, dst)
    return text


def is_pure_acknowledgement(text: str, last_assistant_text: str | None = None) -> bool:
    """True when ``text`` is only an acknowledgement and needs no reply.

    ``last_assistant_text`` is the bot's previous message: if it ended with a question, a bare
    "ok" is an ANSWER to it and must reach the normal pipeline.
    """
    if not text.strip():
        return False
    if "?" in text or "？" in text:
        return False
    if last_assistant_text is not None and "?" in last_assistant_text[-_QUESTION_TAIL_CHARS:]:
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
