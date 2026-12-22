"""Admin manual "Mark as paid" action on the Order Details panel.

Admin-only, no LLM, no automatic trigger. Marks a COD / payment-pending order as paid via Shopify
``orderMarkAsPaid``. IRREVERSIBLE -- the panel confirms before calling and shows success only after
Shopify confirms. The HTTP wiring lives in ``admin/router.py``.

Design notes:
- The order is re-fetched LIVE and ownership-checked before this runs (router). It is refused for a
  cancelled order and for one that is not in an unpaid-and-markable state (already paid / refunded /
  voided) -- so a double mark-as-paid or a mark on a settled order is impossible.
"""

from dataclasses import dataclass

from pydantic import BaseModel, Field

from app.admin.order_action_mirror import refresh_order_mirror
from app.deps import Container
from app.shopify.models import AuthorizedOrder, Order

# conversations.id is a bigserial (bigint); bound thread_id to a positive signed-64-bit range.
_MAX_THREAD_ID = 2**63 - 1

# displayFinancialStatus values where marking as paid is valid (an unpaid order with a balance).
# AUTHORIZED is intentionally EXCLUDED (security review fix G): an authorized order holds a card
# authorization that must be CAPTURED, not "marked as paid" -- marking it paid records money that
# was never captured and leaves the hold to expire. PAID / PARTIALLY_REFUNDED / REFUNDED / VOIDED /
# EXPIRED are already settled -> refused.
_MARKABLE_STATES = frozenset({"PENDING", "PARTIALLY_PAID"})

REFUSAL_MESSAGES: dict[str, str] = {
    "cancelled": "This order is cancelled; it cannot be marked as paid.",
    "not_payable": "This order is not awaiting payment, so it cannot be marked as paid.",
}


class MarkPaidRequest(BaseModel):
    thread_id: int = Field(ge=1, le=_MAX_THREAD_ID)


@dataclass(frozen=True)
class MarkPaidOutcome:
    """``confirmed`` is False when the mark-as-paid committed but the mirror read-back failed."""

    order: Order
    confirmed: bool


class MarkPaidRefused(Exception):
    """Mark-as-paid refused on a cancelled or already-settled order (-> 409)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def mark_paid_refusal(order: Order) -> str | None:
    """The reason marking-as-paid would be refused, or None if it can proceed."""
    if order.is_cancelled():
        return "cancelled"
    if (order.financial_status or "").upper() not in _MARKABLE_STATES:
        return "not_payable"
    return None


async def apply_mark_paid(c: Container, auth: AuthorizedOrder) -> MarkPaidOutcome:
    """Mark the order as paid, then refresh the mirror.

    Raises ``MarkPaidRefused`` before any mutation; a Shopify ``userErrors`` surfaces as
    ``ShopifyUserError`` and a top-level/transport error stays typed (router maps them). After the
    write commits, the mirror refresh failure degrades to ``confirmed=False``, never an error."""
    order = auth.order
    reason = mark_paid_refusal(order)
    if reason is not None:
        raise MarkPaidRefused(reason)
    await c.shopify.mark_order_paid(auth)
    refresh = await refresh_order_mirror(c, order)
    return MarkPaidOutcome(order=refresh.order, confirmed=refresh.confirmed)
