import re

# E.164 as the admin erasure endpoint accepts it: a leading + then 7-15 ASCII digits. [0-9] (not
# \d) so Unicode digits never pass. Single source of truth shared with admin.ErasureRequest.
_E164_RE = re.compile(r"^\+[0-9]{7,15}$")


def validate_e164(phone: str) -> str:
    """Return ``phone`` unchanged iff it is E.164 (``^\\+[0-9]{7,15}$``); raise ``ValueError``
    otherwise. Defence-in-depth for the DPDP erasure store boundary (``delete_by_phone``): a caller
    that bypasses the router's ErasureRequest regex (a job, a future endpoint) must not be able to
    run a wildcard/empty erasure. The value is PII — the error message never echoes it."""
    if not _E164_RE.match(phone):
        raise ValueError("phone must be E.164 (a leading + then 7-15 digits)")
    return phone


def normalize_phone(raw: str | None) -> str | None:
    """Normalize to E.164. Default country: India (+91) for bare 10-digit numbers."""
    if not isinstance(raw, str):
        return None
    digits = re.sub(r"\D", "", raw)
    if digits.startswith("00"):
        digits = digits[2:]
    if len(digits) == 10:
        return f"+91{digits}"
    if len(digits) == 11 and digits.startswith("0"):
        return f"+91{digits[1:]}"
    if 11 <= len(digits) <= 15:
        return f"+{digits}"
    return None
