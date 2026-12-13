"""Deterministic keyword triage for support cases (labels + the threat flag).

The LLM decides WHETHER something needs a human (the shared handoff contract); this module only
labels the case and flags threat/abuse language so it can be marked URGENT. Conservative phrase
lists: a miss falls back to category "other", never to a wrong specific label.
"""

import re
import unicodedata

from app.core.case_models import CaseCategory

# Phrases precise enough for both detectors.
_SHARED = (
    r"\byou( people)? (cheated|are cheating|have cheated)\b",
    r"\blegal action\b",
    r"\btake you to court\b",
    r"\bconsumer (court|forum)\b",
    r"dhokha|dhokebaaz|धोखा|वकील",
)

_THREAT_PATTERNS = tuple(
    re.compile(p)
    for p in (
        r"\b(this|you( people)?|your (company|site|website|store))\s+(is|are)?\s*(a\s+)?"
        r"(scams?|frauds?|fakes?)\b",
        r"\bcheat(ed|ing)?\b.{0,10}\b(me|us|customers)\b",
        r"\bfraud(s|ulent)? (company|site|people)\b",
        r"\b(call|calling|going to|complain\w* to|inform\w*|file .{0,15}with)\s+(the\s+)?"
        r"(police|consumer (court|forum|helpline)|cyber)\b",
        r"\blegal notice\b",
        r"\bmy lawyer\b",
        *_SHARED,
        r"\b(post|put|daal\w*|viral|expose)\b.{0,25}\bsocial media\b",
        r"\bsocial media\b.{0,25}\bdaal\w*",
        r"\breport (you|your company|your site) to\b",
        r"\bworst service\b",
        r"\bfake company\b",
        r"\bunprofessional\b",
        r"(?<!kya )\b(aap|tum|ye|yeh)( log)? (fraud\w*|scam\w*|chor(?:i|s)?)\b",
        r"\bpolice (me|mein|main|ko)\b.{0,20}\b(complaint|report|bol)\w*",
    )
)

# The strict detector that alone forces a human case even when the LLM did not hand off. Every
# accusation needs the speaker's own framing ("this is a scam", "you are a fraud company"), and
# lawyer/legal-notice/police need an action, so questions such as "is this a fraud site",
# "legal notice format" or "the police station" never match. The softer phrases ("social
# media", "unprofessional", "worst service", "fake") stay broad-only: they still mark an
# LLM-triggered case urgent via categorize_case.
_STRONG_THREAT_PATTERNS = tuple(
    re.compile(p)
    for p in (
        r"\b(this|you( people)?|your (company|site|website|store))\s+(is|are)\s+(a\s+)?"
        r"(scams?|frauds?)\b",
        r"\byou(?:'re| are)( people)? (?:a )?fraud(?:s|ulent)?(?: company| site| people)?\b",
        r"\b(call|calling|going to|complain\w* to|inform\w*|file .{0,15}with)\s+(the\s+)?"
        r"(police(?! station)|consumer (court|forum|helpline)|cyber)\b",
        r"\b(send|sending|sent|file|filing|issue|issuing|serve|serving)\s+(you\s+)?(a\s+)?"
        r"legal notice\b",
        r"\blegal notice (will|is going to|shall)\b",
        r"\bmy lawyer(?:'ll| will| is going to| has| shall)\b",
        *_SHARED,
    )
)

_DAMAGED = (
    "damaged",
    "damage",
    "broken",
    "torn",
    "defective",
    "wrong item",
    "wrong product",
    "stained",
    "kharab",
    "faata",
    "फटा",
    "खराब",
)
_REFUND = (
    "refund",
    "money back",
    "charged twice",
    "double charged",
    "deducted",
    "paisa wapas",
    "पैसे वापस",
    "रिफंड",
)
_COURIER = (
    "courier",
    "not picked",
    "pickup",
    "pick up",
    "lost",
    "rto",
    "returned to origin",
    "returned to sender",
    "reship",
    "stuck",
    "not delivered",
    "parcel",
)
_PERSON = (
    "human",
    "real person",
    "talk to someone",
    "speak to someone",
    "agent",
    "customer care",
    "insaan",
    "manager",
)
_WORD_BOUNDED = frozenset({"agent", "human", "lost", "rto", "stuck", "pickup"})


def _norm(text: str) -> str:
    return re.sub(r"[\s\-_]+", " ", unicodedata.normalize("NFKC", text).lower()).strip()


def _has(text: str, phrases: tuple[str, ...]) -> bool:
    for p in phrases:
        if p in _WORD_BOUNDED:
            if re.search(rf"\b{re.escape(p)}\b", text):
                return True
        elif p in text:
            return True
    return False


def _is_threat(normalized: str) -> bool:
    return any(p.search(normalized) for p in _THREAT_PATTERNS)


def is_threat_language(text: str) -> bool:
    return _is_threat(_norm(text))


def is_strong_threat_language(text: str) -> bool:
    """Legal/police/court escalation, a direct scam/fraud/cheating accusation, or the Hindi
    terms -- precise enough to open a case on its own, unlike the broad ``is_threat_language``."""
    normalized = _norm(text)
    return any(p.search(normalized) for p in _STRONG_THREAT_PATTERNS)


def categorize_case(text: str) -> CaseCategory:
    t = _norm(text)
    if _is_threat(t):
        return "angry"
    if _has(t, _DAMAGED):
        return "damaged"
    if _has(t, _REFUND):
        return "refund"
    if _has(t, _COURIER):
        return "courier"
    if _has(t, _PERSON):
        return "person_requested"
    return "other"


def asks_for_person(text: str) -> bool:
    """An explicit request for a person: such a complaint is an immediate handoff, never a
    collect-first intake (spec 2026-12-09)."""
    return _has(_norm(text), _PERSON)
