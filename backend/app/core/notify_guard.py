"""Pure rules for re-sending and gating fulfillment notifications (chat quality, 2026-12-09).

An inline send that times out has an UNKNOWN outcome (Meta may have accepted it). By the owner's
2026-12-09 decision a shipped/delivered notification is requeued ONCE anyway (a rare duplicate is
accepted); an order confirmation never is. Before a resend, and before any proactive message, the
order's current state is checked so a notification the order has moved past is dropped as stale.
"""

from dataclasses import dataclass
from typing import Final

KIND_SHIPPED: Final = "fulfillment_shipped"
KIND_DELIVERED: Final = "fulfillment_delivered"
KIND_OUT_FOR_DELIVERY: Final = "fulfillment_out_for_delivery"
KIND_DELAYED: Final = "fulfillment_delayed_in_transit"
REQUEUE_ON_TIMEOUT_KINDS: Final = frozenset({KIND_SHIPPED, KIND_DELIVERED})
PROACTIVE_KINDS: Final = frozenset({KIND_OUT_FOR_DELIVERY, KIND_DELAYED})
_GUARDED_KINDS: Final = REQUEUE_ON_TIMEOUT_KINDS | PROACTIVE_KINDS

INLINE_TIMEOUT_CODE: Final = "inline_timeout"
STALE_SUPPRESS_CODE: Final = "stale"
RESEND_TIMEOUT_CODE: Final = "resend_timeout"
# last_error_code written when the drain drops a proactive row because the owner switch is off. A
# free-text marker like STALE_SUPPRESS_CODE / RESEND_TIMEOUT_CODE -- it is shown verbatim in the
# admin outbox table's last_error_code column and is not part of any enumerated reasons list.
PROACTIVE_OFF_SUPPRESS_CODE: Final = "proactive_off"

_RETURNED: Final = frozenset({"rto", "failure"})
_FINISHED: Final = frozenset({"delivered", "rto", "failure"})


@dataclass(frozen=True)
class FulfillmentNotifyState:
    """What the mirror knows now about the order behind one fulfillment notification."""

    order_gid: str
    order_cancelled: bool
    # Our normalized shipment_status (ad2ship-derived), None when never checked.
    shipment_status: str | None
    # pending_delivery_confirmations.state; None when no "delivered" webhook was ever seen.
    delivery_confirmation_state: str | None


def kind_of(dedupe_key: str) -> str:
    """The outbound kind is the dedupe_key prefix (shopify_webhook builds both the same way)."""
    return dedupe_key.split(":", 1)[0]


def should_requeue_inline_timeout(kind: str, failure_code: str, retry_count: int) -> bool:
    return (
        kind in REQUEUE_ON_TIMEOUT_KINDS
        and failure_code == INLINE_TIMEOUT_CODE
        and retry_count == 0
    )


def is_resend(kind: str, retry_count: int) -> bool:
    return kind in REQUEUE_ON_TIMEOUT_KINDS and retry_count >= 1


def needs_stale_check(kind: str, retry_count: int) -> bool:
    return kind in PROACTIVE_KINDS or is_resend(kind, retry_count)


def is_stale_notification(kind: str, state: FulfillmentNotifyState | None) -> bool:
    """True when the order has moved past this notification, so it must not be sent.

    A missing state (fulfillment not mirrored) keeps today's behaviour for shipped/delivered
    (send) but drops a proactive message, which is only ever created from mirrored data."""
    if kind not in _GUARDED_KINDS:
        return False
    if state is None:
        return kind in PROACTIVE_KINDS
    if state.order_cancelled:
        return True
    status = state.shipment_status
    confirmation = state.delivery_confirmation_state
    if kind == KIND_DELIVERED:
        return status in _RETURNED or confirmation == "rto"
    if kind == KIND_DELAYED:
        return status in _FINISHED or status == "out_for_delivery" or confirmation is not None
    return status in _FINISHED or confirmation is not None
