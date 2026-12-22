"""Pure pincode check for the order address (spec 2026-12-21 sections 3 and 5).

HARD flags (invalid pincode, wrong state) can reach the customer; the SOFT flags only tag the
order and alert the owner: ``city_mismatch`` (typed city not among the pincode's place names,
because postal area names differ from the city people type) and ``unlisted`` (a well-formed
pincode missing from the directory whose 3-digit prefix is used by the customer's own state: the
public directory misses real pincodes, so absence alone is no proof of a bad address). No I/O:
directory rows, prefix state codes and admin aliases are passed in.

``unknown`` is never produced here: ``pincode_sync.check_address`` returns it when the directory
holds no rows at all (not loaded, or emptied), because an unknown pincode is then no evidence. It
never tags, alerts, warns or blocks, and it is never recorded as a completed check.
"""

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Final, Literal

from app.core.address_rules import province_code_for
from app.core.city_match import normalize_city
from app.shopify.models import ShippingAddress

PINCODE_INVALID_TAG: Final = "pincode-invalid"
PINCODE_MISMATCH_TAG: Final = "pincode-mismatch"
PINCODE_UNLISTED_TAG: Final = "pincode-unlisted"
PINCODE_REVIEW_TAG: Final = "pincode-review"
ADDRESS_FAILED_TAG: Final = "address-failed"
PINCODE_REVIEW_ACTION: Final = "pincode_review"
PINCODE_TAGS: Final = (PINCODE_INVALID_TAG, PINCODE_MISMATCH_TAG, PINCODE_UNLISTED_TAG)
# The tags a hard flag can stand on (the review button and the warning need one of these).
PINCODE_HARD_TAGS: Final = (PINCODE_INVALID_TAG, PINCODE_MISMATCH_TAG)

PincodeStatus = Literal["ok", "invalid", "state_mismatch", "city_mismatch", "unlisted", "unknown"]
UNKNOWN: Final = "unknown"
_HARD: Final = frozenset({"invalid", "state_mismatch"})

_PINCODE_RE: Final = re.compile(r"[1-9][0-9]{5}")  # ASCII digits only, like address_rules
_PREFIX_RE: Final = re.compile(r"[0-9]{3}")
_OFFICE_SUFFIX_RE: Final = re.compile(r"\b[hsb]\.?\s?o\b\.?", re.IGNORECASE)
# Shopify may send DN, DD or DH for the merged Dadra and Nagar Haveli and Daman and Diu territory.
_STATE_CODE_CANONICAL: Final = {"DD": "DN", "DH": "DN"}
_NOISE_WORDS: Final = frozenset({"urban", "rural", "city", "district", "dist", "taluka", "tehsil"})


@dataclass(frozen=True)
class PincodeRow:
    pincode: str
    office_name: str
    district: str
    state_code: str
    state_name: str


@dataclass(frozen=True)
class PincodeResult:
    status: PincodeStatus
    expected_state: str | None
    expected_place: str | None


def _canonical_state(code: str) -> str:
    return _STATE_CODE_CANONICAL.get(code, code)


def is_valid_pincode(pincode: str) -> bool:
    return _PINCODE_RE.fullmatch(pincode) is not None


def is_pincode_prefix(prefix: str) -> bool:
    """Exactly three ASCII digits: the only shape a store may query by prefix."""
    return _PREFIX_RE.fullmatch(prefix) is not None


def is_hard(status: str) -> bool:
    return status in _HARD


def tags_for(status: PincodeStatus) -> tuple[str, ...]:
    if status == "invalid":
        return (PINCODE_INVALID_TAG,)
    if status in ("state_mismatch", "city_mismatch"):
        return (PINCODE_MISMATCH_TAG,)
    if status == "unlisted":
        return (PINCODE_UNLISTED_TAG,)
    return ()


def name_key(raw: str | None) -> str:
    """Comparable form of a place name: office suffixes (H.O/S.O/B.O) and noise words such as
    "urban"/"city" dropped, then the shared city normaliser (so Bangalore == Bengaluru)."""
    if not raw:
        return ""
    stripped = _OFFICE_SUFFIX_RE.sub(" ", raw)
    words = [w for w in re.findall(r"[a-z]+", stripped.lower()) if w not in _NOISE_WORDS]
    return normalize_city(" ".join(words))


def accepted_names(rows: Iterable[PincodeRow], aliases: Iterable[str]) -> frozenset[str]:
    names = {name_key(r.district) for r in rows}
    names |= {name_key(r.office_name) for r in rows}
    names |= {name_key(a) for a in aliases}
    return frozenset(n for n in names if n)


def _address_state(address: ShippingAddress) -> str | None:
    return address.province_code or (
        province_code_for(address.province) if address.province else None
    )


def check_pincode(
    address: ShippingAddress,
    rows: Sequence[PincodeRow],
    aliases: Sequence[str],
    *,
    prefix_states: Iterable[str] = (),
) -> PincodeResult:
    """``prefix_states``: state codes of the directory pincodes sharing this pincode's first three
    digits; only consulted when ``rows`` is empty (pass it only for a loaded directory)."""
    pincode = (address.zip or "").strip()
    state = _address_state(address)
    if not is_valid_pincode(pincode):
        return PincodeResult("invalid", None, None)
    if not rows:
        # Missing from the directory: soft only with positive evidence that the pincode fits the
        # customer's own state. An unmappable state is no such evidence, so it stays hard.
        known = {_canonical_state(code) for code in prefix_states}
        if state is not None and _canonical_state(state) in known:
            return PincodeResult("unlisted", None, None)
        return PincodeResult("invalid", None, None)
    expected_state, expected_place = rows[0].state_name, rows[0].district
    # An unmappable state gives no evidence either way; never hard-flag on it.
    row_states = {_canonical_state(r.state_code) for r in rows}
    if state is not None and _canonical_state(state) not in row_states:
        return PincodeResult("state_mismatch", expected_state, expected_place)
    if name_key(address.city) not in accepted_names(rows, aliases):
        return PincodeResult("city_mismatch", expected_state, expected_place)
    return PincodeResult("ok", expected_state, expected_place)
