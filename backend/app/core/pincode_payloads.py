"""Button-id encoding for the pincode review tap (template 9's quick reply and the tap prompt)."""

from typing import Final

_REVIEW_PREFIX: Final = "order:pincode:review:"
_MAX_PAYLOAD_LEN: Final = 256


def encode_review_payload(order_gid: str) -> str:
    payload = f"{_REVIEW_PREFIX}{order_gid}"
    if len(payload) > _MAX_PAYLOAD_LEN:
        raise ValueError("pincode review payload too long")
    return payload


def decode_review_payload(payload: str) -> str | None:
    if not payload.startswith(_REVIEW_PREFIX):
        return None
    gid = payload[len(_REVIEW_PREFIX) :]
    return gid if gid.startswith("gid://") else None
