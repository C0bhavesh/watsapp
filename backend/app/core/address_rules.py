"""Deterministic address rules for the address confirmation / change flow.

Pure functions over ``ShippingAddress`` -- no I/O, no framework, no store imports. The LLM only
supplies ``AddressChanges`` (what the customer typed); merge, validation and the read-back text
are decided here. Shopify's ``orderUpdate`` writes ``provinceCode`` (not a free-text state), so a
changed state must map through ``INDIA_STATE_CODES`` or the customer is asked for the state.
"""

import re
from dataclasses import dataclass, replace
from typing import Final, Literal

from app.core.phone import normalize_phone
from app.shopify.models import ShippingAddress

ADDRESS_CONFIRMED_TAG: Final = "address-confirmed"
ADDRESS_UPDATED_TAG: Final = "address-updated"
ADDRESS_CONFIRM_ACTION: Final = "address_confirm"
ADDRESS_UPDATE_ACTION: Final = "address_update"

AddressProblem = Literal["address1", "city", "state", "pincode", "phone"]

_PINCODE_RE: Final = re.compile(r"[1-9][0-9]{5}")
_INDIAN_MOBILE_RE: Final = re.compile(r"\+91[6-9][0-9]{9}")
_WHITESPACE_RE: Final = re.compile(r"\s+")

# Casefolded state / union-territory name -> Shopify provinceCode for India.
INDIA_STATE_CODES: Final[dict[str, str]] = {
    "andaman and nicobar islands": "AN",
    "andhra pradesh": "AP",
    "arunachal pradesh": "AR",
    "assam": "AS",
    "bihar": "BR",
    "chandigarh": "CH",
    "chhattisgarh": "CG",
    "dadra and nagar haveli": "DN",
    "daman and diu": "DD",
    "dadra and nagar haveli and daman and diu": "DN",
    "the dadra and nagar haveli and daman and diu": "DN",
    "delhi": "DL",
    "new delhi": "DL",
    "goa": "GA",
    "gujarat": "GJ",
    "haryana": "HR",
    "himachal pradesh": "HP",
    "jammu and kashmir": "JK",
    "jharkhand": "JH",
    "karnataka": "KA",
    "kerala": "KL",
    "ladakh": "LA",
    "lakshadweep": "LD",
    "madhya pradesh": "MP",
    "maharashtra": "MH",
    "manipur": "MN",
    "meghalaya": "ML",
    "mizoram": "MZ",
    "nagaland": "NL",
    "odisha": "OR",
    "orissa": "OR",
    "puducherry": "PY",
    "pondicherry": "PY",
    "punjab": "PB",
    "rajasthan": "RJ",
    "sikkim": "SK",
    "tamil nadu": "TN",
    "telangana": "TS",
    "tripura": "TR",
    "uttar pradesh": "UP",
    "uttarakhand": "UK",
    "west bengal": "WB",
    # Devanagari and Gujarati spellings of the commonly ordered-from states (the agent is told
    # to write the state in English; these catch the cases where the model copies the script).
    "गुजरात": "GJ",
    "महाराष्ट्र": "MH",
    "दिल्ली": "DL",
    "राजस्थान": "RJ",
    "कर्नाटक": "KA",
    "तमिलनाडु": "TN",
    "उत्तर प्रदेश": "UP",
    "मध्य प्रदेश": "MP",
    "पश्चिम बंगाल": "WB",
    "पंजाब": "PB",
    "हरियाणा": "HR",
    "केरल": "KL",
    "ગુજરાત": "GJ",
    "મહારાષ્ટ્ર": "MH",
    "દિલ્હી": "DL",
    "રાજસ્થાન": "RJ",
    "કર્ણાટક": "KA",
    "તમિલનાડુ": "TN",
    "ઉત્તર પ્રદેશ": "UP",
    "મધ્ય પ્રદેશ": "MP",
    "પશ્ચિમ બંગાળ": "WB",
    "પંજાબ": "PB",
    "હરિયાણા": "HR",
    "કેરળ": "KL",
}


@dataclass(frozen=True)
class AddressChanges:
    """The fields a customer stated in chat (None = not stated). Facts only, from the LLM."""

    address1: str | None = None
    address2: str | None = None
    city: str | None = None
    state: str | None = None
    pincode: str | None = None
    phone: str | None = None

    def is_empty(self) -> bool:
        return all(
            value is None
            for value in (
                self.address1,
                self.address2,
                self.city,
                self.state,
                self.pincode,
                self.phone,
            )
        )


def _clean(value: str | None) -> str:
    return _WHITESPACE_RE.sub(" ", value or "").strip()


def province_code_for(state: str) -> str | None:
    return INDIA_STATE_CODES.get(_clean(state).casefold())


def merge_address(
    current: ShippingAddress, changes: AddressChanges, default_phone: str | None = None
) -> ShippingAddress:
    """Overlay the stated fields on the live address. A blank current phone falls back to
    ``default_phone`` (the verified chat number); a stated phone always wins."""
    merged = current
    if changes.address1 is not None:
        merged = replace(merged, address1=_clean(changes.address1))
    if changes.address2 is not None:
        merged = replace(merged, address2=_clean(changes.address2) or None)
    if changes.city is not None:
        merged = replace(merged, city=_clean(changes.city))
    if changes.state is not None:
        state = _clean(changes.state)
        merged = replace(merged, province=state, province_code=province_code_for(state))
    if changes.pincode is not None:
        merged = replace(merged, zip=_WHITESPACE_RE.sub("", changes.pincode))
    if changes.phone is not None:
        merged = replace(merged, phone=_clean(changes.phone))
    elif not _clean(merged.phone) and default_phone:
        merged = replace(merged, phone=default_phone)
    return merged


def validate_address(address: ShippingAddress) -> tuple[AddressProblem, ...]:
    problems: list[AddressProblem] = []
    if not _clean(address.address1):
        problems.append("address1")
    if not _clean(address.city):
        problems.append("city")
    if not _clean(address.province) or not address.province_code:
        problems.append("state")
    if _PINCODE_RE.fullmatch(address.zip or "") is None:
        problems.append("pincode")
    phone = normalize_phone(address.phone)
    if phone is None or _INDIAN_MOBILE_RE.fullmatch(phone) is None:
        problems.append("phone")
    return tuple(problems)


def address_line(address: ShippingAddress) -> str:
    parts = [_clean(address.address1), _clean(address.address2)]
    return ", ".join(part for part in parts if part)


def format_address(address: ShippingAddress) -> str:
    """The multi-line read-back shown to the customer (no name: they know who they are)."""
    lines = [address_line(address)]
    lines.append(f"{_clean(address.city)}, {_clean(address.province)} - {_clean(address.zip)}")
    phone = _clean(address.phone)
    if phone:
        lines.append(phone)
    return "\n".join(line for line in lines if line)
