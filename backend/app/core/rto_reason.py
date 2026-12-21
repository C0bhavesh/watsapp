"""Pure mapping from the courier's last-scan text to the customer-facing RTO reason
(spec 2026-12-18 section 7). Rules are checked in order; anything unrecognised is the generic
reason so we never state a cause we cannot read from the scan."""

import re
from dataclasses import dataclass
from typing import Final


@dataclass(frozen=True)
class RtoReason:
    en: str
    hi: str


_REFUSED: Final = RtoReason("the delivery was refused", "डिलीवरी लेने से मना कर दिया गया")
_ADDRESS: Final = RtoReason("the address could not be found", "पता नहीं मिल पाया")
_UNREACHABLE: Final = RtoReason("we could not reach you on phone", "फ़ोन पर आपसे संपर्क नहीं हो पाया")
_NOT_AVAILABLE: Final = RtoReason("you were not available at the address", "आप पते पर उपलब्ध नहीं थे")
_OTHER: Final = RtoReason(
    "the courier could not complete the delivery", "कूरियर डिलीवरी पूरी नहीं कर सका"
)

# Word-boundary / customer-context patterns: a bare substring ("reject" in "rejected by hub",
# "absent" in a manifest note, "unavailable" in "address unavailable") must NOT imply a customer
# cause. Rules are checked in order; the address rule claims "address unavailable" before the
# availability rule can.
_RULES: Final[tuple[tuple[re.Pattern[str], RtoReason], ...]] = (
    (
        re.compile(
            r"\brefus(?:e|ed|al|ing)\b|\bnot interested\b"
            r"|(?:customer|consignee|recipient)\s+reject"
        ),
        _REFUSED,
    ),
    (
        re.compile(
            r"incorrect address|wrong address|incomplete address"
            r"|address (?:not found|incomplete|incorrect|issue|unavailable|unclear)"
            r"|consignee (?:not found|unknown)|no such (?:address|consignee)"
        ),
        _ADDRESS,
    ),
    (
        re.compile(
            r"unreachable|not reachable|not responding|no response|switched off"
            r"|could not (?:contact|reach)"
        ),
        _UNREACHABLE,
    ),
    (
        re.compile(
            r"\bnot available\b|(?:customer|consignee|recipient)\s+unavailable"
            r"|door (?:locked|closed)|premises closed|shop closed"
            r"|(?:customer|consignee|recipient|self)\s+absent|nobody (?:available|home)"
        ),
        _NOT_AVAILABLE,
    ),
)


def rto_reason(last_scan_text: str | None) -> RtoReason:
    text = (last_scan_text or "").lower()
    for pattern, reason in _RULES:
        if pattern.search(text):
            return reason
    return _OTHER


def is_address_failure(text: str | None) -> bool:
    """True when the scan text resolves to the address reason (same rules, same order)."""
    return rto_reason(text) is _ADDRESS
