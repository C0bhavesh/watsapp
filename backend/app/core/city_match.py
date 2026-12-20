"""Pure city comparison for the "In Your City" message (spec 2026-12-18 section 6.1).

A false match would tell a customer a parcel is in their city when it is not, so the rule is
strict: normalise both sides, then require equality. No match means no message."""

import re
from typing import Final

_HUB_WORDS: Final = frozenset({"hub", "gateway", "dc"})
_ALIASES: Final = {
    "bangalore": "bengaluru",
    "gurgaon": "gurugram",
    "bombay": "mumbai",
    "baroda": "vadodara",
    "calcutta": "kolkata",
    "madras": "chennai",
    "pondicherry": "puducherry",
    "trivandrum": "thiruvananthapuram",
    "mysore": "mysuru",
    "allahabad": "prayagraj",
}
_NON_LETTERS = re.compile(r"[^a-z]+")


def normalize_city(raw: str | None) -> str:
    if not raw:
        return ""
    words = [w for w in _NON_LETTERS.split(raw.lower()) if w and w not in _HUB_WORDS]
    joined = " ".join(words)
    return _ALIASES.get(joined, joined)


def cities_match(scan_city: str | None, delivery_city: str | None) -> bool:
    scan, delivery = normalize_city(scan_city), normalize_city(delivery_city)
    return bool(scan) and scan == delivery
