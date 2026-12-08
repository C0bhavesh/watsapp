"""Deterministic keyword triage for support cases (labels + the threat flag).

The LLM decides WHETHER something needs a human (the shared handoff contract); this module only
labels the case and flags threat/abuse language so it can be marked URGENT. Conservative phrase
lists: a miss falls back to category "other", never to a wrong specific label.
"""

import unicodedata

from app.core.case_models import CaseCategory

_THREAT_PHRASES = (
    "social media", "consumer court", "consumer forum", "legal action", "lawyer", "police",
    "cheat", "scam", "fraud", "fake company", "unprofessional", "worst service", "report you",
    "dhokha", "dhokebaaz", "धोखा", "वकील",
)
_DAMAGED = ("damaged", "damage", "broken", "torn", "defective", "wrong item", "wrong product",
            "stained", "kharab", "faata", "फटा", "खराब")
_REFUND = ("refund", "money back", "charged twice", "double charged", "deducted", "paisa wapas",
           "पैसे वापस", "रिफंड")
_COURIER = ("courier", "not picked", "pickup", "pick up", "lost", "rto", "returned to origin",
            "returned to sender", "reship", "stuck", "not delivered", "parcel")
_PERSON = ("human", "real person", "talk to someone", "speak to someone", "agent", "customer care",
           "insaan", "manager")


def _norm(text: str) -> str:
    return unicodedata.normalize("NFKC", text).lower()


def _has(text: str, phrases: tuple[str, ...]) -> bool:
    return any(p in text for p in phrases)


def is_threat_language(text: str) -> bool:
    return _has(_norm(text), _THREAT_PHRASES)


def categorize_case(text: str) -> CaseCategory:
    t = _norm(text)
    if _has(t, _THREAT_PHRASES):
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
