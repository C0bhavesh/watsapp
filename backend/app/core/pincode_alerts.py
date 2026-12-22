"""Owner WhatsApp alerts for flagged orders. Text carries order name, reason and pincode only."""

import re
from typing import Final, Literal

from app.admin.controls import AdminControls
from app.channels.whatsapp_config import WhatsAppConfig
from app.core.conversation import send_owner_text
from app.core.pincode_check import PincodeResult
from app.core.send_policy import send_decision
from app.deps import Container

_REASON: Final = {
    "invalid": "pincode {pincode} is not a valid or known pincode",
    "unlisted": "pincode {pincode} is not in the postal directory",
    "state_mismatch": "pincode {pincode} belongs to {state}, not the state on the order",
    "city_mismatch": (
        "the city on the order is not among the places for pincode {pincode} ({place}, {state})"
    ),
}


_UNSAFE_RE: Final = re.compile(r"[^0-9A-Za-z]")
_MAX_PINCODE_SHOWN: Final = 10


def _safe_pincode(raw: str) -> str:
    """The customer-typed zip reduced to ASCII letters/digits, at most 10: an invalid zip can hold
    anything (a URL, a newline, a phone number) and must not ride into the owner's chat."""
    return _UNSAFE_RE.sub("", raw)[:_MAX_PINCODE_SHOWN]


def pincode_alert_text(order_name: str, result: PincodeResult, pincode: str) -> str:
    reason = _REASON[result.status].format(
        pincode=_safe_pincode(pincode),
        state=result.expected_state or "?",
        place=result.expected_place or "?",
    )
    return (
        f"Thetavas bot: order {order_name} flagged, {reason}. Tag added; please check the address."
    )


def address_failed_alert_text(order_name: str) -> str:
    return (
        f"Thetavas bot: the courier reported an address problem for order {order_name}. "
        "Tag address-failed added; please contact the customer."
    )


async def alert_owner_text(
    c: Container, cfg: WhatsAppConfig, controls: AdminControls, text: str
) -> Literal["sent", "suppressed", "failed"]:
    owner = controls.owner_alert_number
    if (
        not owner
        or send_decision(controls.send_mode, controls.allowlist_phones, owner) == "suppress"
    ):
        return "suppressed"
    return "sent" if await send_owner_text(c, cfg, owner, text) else "failed"
