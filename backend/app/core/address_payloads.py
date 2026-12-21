"""Button-id encoding for the address flow (shared by the offer step and the tap parser)."""

from typing import Final

_OK_PREFIX: Final = "order:address:ok:"
_UPDATE_PREFIX: Final = "order:addr:update:"
_MAX_PAYLOAD_LEN: Final = 256  # WhatsApp interactive button reply ids are capped at 256 characters


def _checked(payload: str) -> str:
    if len(payload) > _MAX_PAYLOAD_LEN:
        raise ValueError("address button payload too long")
    return payload


def encode_correct_payload(order_gid: str) -> str:
    return _checked(f"{_OK_PREFIX}{order_gid}")


def decode_correct_payload(payload: str) -> str | None:
    if not payload.startswith(_OK_PREFIX):
        return None
    gid = payload[len(_OK_PREFIX) :]
    return gid if gid.startswith("gid://") else None


def encode_update_payload(pending_id: int, order_gid: str) -> str:
    return _checked(f"{_UPDATE_PREFIX}{pending_id}|{order_gid}")


def decode_update_payload(payload: str) -> tuple[int, str] | None:
    if not payload.startswith(_UPDATE_PREFIX):
        return None
    pending_text, sep, gid = payload[len(_UPDATE_PREFIX) :].partition("|")
    # isascii guards str.isdigit() accepting e.g. superscripts, which int() then rejects.
    if not sep or not (pending_text.isascii() and pending_text.isdigit()):
        return None
    if not gid.startswith("gid://"):
        return None
    return int(pending_text), gid
