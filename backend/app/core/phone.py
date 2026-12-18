import re

# E.164 as the admin erasure endpoint accepts it: a leading + then 7-15 ASCII digits. [0-9] (not
# \d) so Unicode digits never pass. This is the single source of truth: admin.ErasureRequest's
# pydantic Field imports E164_FIELD_PATTERN, and validate_e164 compiles it here. The anchors keep
# the pydantic Field's behaviour byte-identical to before; validate_e164 additionally uses
# fullmatch so a trailing newline (which a bare `$` would admit) is rejected.
E164_FIELD_PATTERN = r"^\+[0-9]{7,15}$"
_E164_RE = re.compile(E164_FIELD_PATTERN)


def validate_e164(phone: str) -> str:
    """Return ``phone`` unchanged iff it is E.164 (``^\\+[0-9]{7,15}$``); raise ``ValueError``
    otherwise. Defence-in-depth for the DPDP erasure store boundary (``delete_by_phone`` and the
    sub-stores): a caller that bypasses the router's ErasureRequest regex (a job, a future
    endpoint) must not be able to run a wildcard/empty erasure. ``fullmatch`` (not ``match``) so a
    string like ``"+919111111111\\n"`` is rejected — a bare ``$`` matches before a trailing newline.
    The value is PII — the error message never echoes it."""
    if _E164_RE.fullmatch(phone) is None:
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
