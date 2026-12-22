"""Admin manual "Cancel order" action on the Order Details panel.

Admin-only, no LLM, no automatic trigger. Cancels the order via the existing
``ShopifyClient.cancel_order`` (notifyCustomer pinned false -- owner decision: Shopify's own
customer emails stay OFF), then stores a customer-facing cancellation reason Shopify-natively on the
order NOTE (no schema change) so the bot can relay it when a customer later asks "why was my order
cancelled?". The HTTP wiring lives in ``admin/router.py``.

Storage decision (justified in docs/memory/error_learnings.md): the customer-facing reason is
appended to the Shopify order ``note`` behind ``core.cancel_source.CANCEL_NOTE_MARKER`` -- NOT an
order metafield. A metafield was the task's stated preference, but an app-owned order metafield's
read-back depends on namespace/reserved-prefix rules this project cannot verify against the live
store, and a reason the bot CANNOT reliably read back defeats the whole feature. The ``note`` field
is a standard ``read_orders`` scalar, so it is guaranteed readable on every existing order read
(it is already selected by ``ORDER_FIELDS``). Shopify's own ``cancelReason`` enum captures the
CATEGORY natively (no extra storage); ``core/cancel_source`` relays both.

Design notes:
- The order is re-fetched LIVE and ownership-checked before this runs (router). An already-cancelled
  order is refused outright. The customer-facing reason is REQUIRED (the dialog enforces it too) and
  sanitized/length-capped via ``cancel_note_line`` -- it is admin DATA, bounded before it ever
  reaches Shopify or the model.
- ``refund`` is honoured only for a paid (prepaid) order; a COD / unpaid order has nothing to
  refund, so the flag is forced false there regardless of what the dialog sent.
- The note write runs AFTER the cancel commits and is best-effort: a failure there leaves the order
  cancelled (Shopify's ``cancelReason`` still records the category) and is reported via
  ``reason_stored=False`` -- it never fails the whole action or re-cancels.
"""

import logging
from dataclasses import dataclass
from typing import Annotated, Literal

from pydantic import BaseModel, Field, StringConstraints, field_validator

from app.admin.order_action_mirror import refresh_order_mirror
from app.core.cancel_source import cancel_note_line
from app.deps import Container
from app.shopify.errors import ShopifyError
from app.shopify.models import AuthorizedOrder, Order

logger = logging.getLogger("app.admin.order_cancel")

# conversations.id is a bigserial (bigint); bound thread_id to a positive signed-64-bit range.
_MAX_THREAD_ID = 2**63 - 1

# The Shopify OrderCancelReason enum values the dialog maps its category dropdown to.
CancelReasonCategory = Literal["CUSTOMER", "DECLINED", "FRAUD", "INVENTORY", "STAFF", "OTHER"]

# Financial states where captured payment exists to refund (prepaid). A COD/pending order is not
# here, so refund is forced false for it.
_REFUNDABLE_STATES = frozenset({"PAID", "PARTIALLY_PAID", "AUTHORIZED"})

_Reason = Annotated[str, StringConstraints(max_length=1000)]


class CancelRequest(BaseModel):
    """One admin Cancel-order submission. ``customer_reason`` is the REQUIRED short free-text line
    the bot may relay to the customer; ``restock`` defaults on; ``refund`` is honoured only for a
    paid order."""

    thread_id: int = Field(ge=1, le=_MAX_THREAD_ID)
    reason_category: CancelReasonCategory
    customer_reason: _Reason
    restock: bool = True
    refund: bool = False

    @field_validator("customer_reason")
    @classmethod
    def _non_empty(cls, value: str) -> str:
        # Collapse whitespace so a blank / whitespace-only reason is rejected (the dialog requires
        # it); the full sanitize + cap happens in cancel_note_line before it is stored.
        if not " ".join(value.split()).strip():
            raise ValueError("customer_reason must not be blank")
        return value


@dataclass(frozen=True)
class CancelOutcome:
    """Result of a committed cancel. ``reason_stored`` is False when the cancel succeeded but the
    customer-facing-reason note write failed (the order is still cancelled); ``confirmed`` is False
    when the post-write mirror read-back failed."""

    order: Order
    confirmed: bool
    reason_stored: bool
    refund_applied: bool
    job_id: str | None


class CancelAlreadyCancelled(Exception):
    """The order is already cancelled (-> 409)."""


def is_refundable(order: Order) -> bool:
    """True only for an order whose payment is captured/authorized (prepaid) -- a COD/pending order
    has nothing to refund."""
    return (order.financial_status or "").upper() in _REFUNDABLE_STATES


async def _store_customer_reason(c: Container, auth: AuthorizedOrder, reason: str) -> bool:
    """Append the customer-facing reason line to the order note (preserving any existing note).

    Best-effort: the cancel has already committed, so a failure here is logged and reported, never
    raised. Returns True only when the note write confirmed."""
    existing = auth.order.note or ""
    line = cancel_note_line(reason)
    combined = f"{existing.rstrip()}\n{line}" if existing.strip() else line
    try:
        await c.shopify.set_order_note(auth, combined)
    except ShopifyError as exc:
        logger.warning("cancel reason note write failed: type=%s", type(exc).__name__)
        return False
    return True


async def apply_cancel(c: Container, auth: AuthorizedOrder, req: CancelRequest) -> CancelOutcome:
    """Cancel the order, store the customer-facing reason on the note, then refresh the mirror.

    Raises ``CancelAlreadyCancelled`` before any mutation; a Shopify ``userErrors`` surfaces as
    ``ShopifyUserError`` and a top-level/transport error stays typed (router maps them). The reason
    note write and the mirror refresh both run after the cancel commits and never fail it."""
    order = auth.order
    if order.is_cancelled():
        raise CancelAlreadyCancelled()

    refund = req.refund and is_refundable(order)
    result = await c.shopify.cancel_order(
        auth, reason=req.reason_category, restock=req.restock, refund=refund
    )
    reason_stored = await _store_customer_reason(c, auth, req.customer_reason)
    refresh = await refresh_order_mirror(c, order)
    return CancelOutcome(
        order=refresh.order,
        confirmed=refresh.confirmed,
        reason_stored=reason_stored,
        refund_applied=refund,
        job_id=result.job_id,
    )
