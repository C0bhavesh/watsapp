"""Admin manual "Cancel order" action on the Order Details panel.

Admin-only, no LLM, no automatic trigger. Cancels the order via the existing
``ShopifyClient.cancel_order`` (notifyCustomer pinned false -- owner decision: Shopify's own
customer emails stay OFF), then records a customer-facing cancellation reason so the bot can relay
it when a customer later asks "why was my order cancelled?". The HTTP wiring lives in
``admin/router.py``.

Storage decision (security fix A, justified in docs/memory/error_learnings.md): the AUTHORITATIVE
provenance is an ``order_actions`` row (action ``admin_cancel_reason``, reason in the existing
free-form ``user_errors_json`` payload column -- no schema change). That table is server-write-only,
so a customer can NEVER forge a reason. The bot reads it back by order gid (``core.cancel_source``),
which works regardless of whether the order was served live or from the mirror. A human-readable
COPY is also appended to the Shopify order ``note`` for a human reading the order in Shopify admin,
but the note is NEVER trusted for provenance (it also holds the customer's own checkout note, which
is forgeable). Shopify's own ``cancelReason`` enum captures the CATEGORY natively (fallback only).

Design notes:
- The order is re-fetched LIVE and ownership-checked before this runs (router). An already-cancelled
  order is refused outright (409), and a cancel already in progress (``cancel_requested`` tag on the
  live order) is refused as pending (409, fix F) so a double-click fires no second cancel. The
  customer-facing reason is REQUIRED (the dialog enforces it too) and sanitized/length-capped via
  ``core.cancel_source`` -- it is admin DATA, bounded before it ever reaches storage or the model.
- ``refund`` is honoured only for a paid (prepaid) order; a COD / unpaid order has nothing to
  refund, so the flag is forced false there regardless of what the dialog sent.
- The provenance + note writes run AFTER the cancel commits and are best-effort: a failure leaves
  the order cancelled (Shopify's ``cancelReason`` still records the category); ``reason_stored``
  reflects the authoritative provenance write only, never failing the whole action or re-cancelling.
"""

import logging
from dataclasses import dataclass
from typing import Annotated, Literal

from pydantic import BaseModel, Field, StringConstraints, field_validator

from app.admin.controls import load_controls
from app.admin.order_action_mirror import refresh_order_mirror
from app.core.cancel_source import (
    ADMIN_CANCEL_REASON_ACTION,
    admin_cancel_reason_detail,
    cancel_note_line,
)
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


class CancelAlreadyPending(Exception):
    """A cancel was already requested on this order (the provisional ``cancel_requested`` tag is on
    the live order): a double-click / second tab must not fire a second ``orderCancel`` or append a
    second reason marker (-> 409)."""


def is_refundable(order: Order) -> bool:
    """True only for an order whose payment is captured/authorized (prepaid) -- a COD/pending order
    has nothing to refund."""
    return (order.financial_status or "").upper() in _REFUNDABLE_STATES


def _has_tag(order: Order, wanted: list[str]) -> bool:
    present = {t.strip().lower() for t in order.tags}
    return any(w.strip().lower() in present for w in wanted)


async def _store_customer_reason(c: Container, auth: AuthorizedOrder, reason: str) -> bool:
    """Record the customer-facing reason so the bot can relay it, in TWO places:

    1. Our own ``order_actions`` store (action ``admin_cancel_reason``) -- the AUTHORITATIVE,
       server-write-only provenance the bot reads back (by order gid, regardless of order source).
       A customer can never write this row, so there is nothing to forge. This is what
       ``reason_stored`` reflects.
    2. A human-readable copy appended to the Shopify order note (best-effort; for a human reading
       the order in Shopify admin). The live note is RE-READ immediately before the write because
       ``orderUpdate`` REPLACES the whole note -- using the stale pre-cancel snapshot could drop a
       note added in between. (A small residual race remains: a concurrent note change between this
       re-read and the write could still be lost; acceptable for an admin-only, single-operator
       action -- the authoritative reason lives in ``order_actions``, not the note.)

    Best-effort throughout: the cancel has already committed, so a failure here is logged and
    reported via ``reason_stored``, never raised. True only when the provenance row wrote."""
    stored = True
    try:
        await c.ingest.record_order_action(
            auth.order.gid,
            ADMIN_CANCEL_REASON_ACTION,
            None,
            None,
            "ok",
            admin_cancel_reason_detail(reason),
        )
    except Exception as exc:  # the cancel already committed; provenance write is best-effort
        logger.warning("cancel reason provenance write failed: type=%s", type(exc).__name__)
        stored = False
    # Human-readable copy on the note: re-read the live note first (orderUpdate replaces it).
    try:
        fresh = await c.shopify.get_order(auth.order.gid)
    except ShopifyError:
        fresh = None
    existing = (fresh.note if fresh is not None else auth.order.note) or ""
    line = cancel_note_line(reason)
    combined = f"{existing.rstrip()}\n{line}" if existing.strip() else line
    try:
        await c.shopify.set_order_note(auth, combined)
    except ShopifyError as exc:
        logger.warning("cancel reason note write failed: type=%s", type(exc).__name__)
    return stored


async def apply_cancel(c: Container, auth: AuthorizedOrder, req: CancelRequest) -> CancelOutcome:
    """Cancel the order, record the customer-facing reason (provenance + note), then refresh.

    Raises ``CancelAlreadyCancelled`` or ``CancelAlreadyPending`` before any mutation; a Shopify
    ``userErrors`` surfaces as ``ShopifyUserError`` and a top-level/transport error stays typed
    (router maps them). The provenance write, note write and mirror refresh all run after the cancel
    commits and never fail it.

    Double-click / second-tab guard (fix F): the ``cancel_requested`` tag + mapping status are
    written FIRST, so a racing second request whose live re-fetch already sees the tag refuses with
    ``CancelAlreadyPending`` instead of firing a second ``orderCancel`` or appending a second
    marker."""
    order = auth.order
    if order.is_cancelled():
        raise CancelAlreadyCancelled()

    controls = await load_controls(c.config)
    if _has_tag(order, controls.tags.cancel_requested):
        raise CancelAlreadyPending()
    # Advance state BEFORE the (possibly async) orderCancel, mirroring the customer flow: write the
    # provisional tag + mapping status first so a second request's live re-fetch sees the marker and
    # refuses above. Best-effort -- a tag failure must not block the cancel the admin asked for.
    try:
        await c.shopify.add_tags(auth, controls.tags.cancel_requested)
    except ShopifyError as exc:
        logger.warning("cancel: provisional tag write failed: type=%s", type(exc).__name__)
    try:
        await c.ingest.set_mapping_status(order.gid, "cancel_requested")
    except Exception as exc:
        logger.warning("cancel: mapping-status write failed: type=%s", type(exc).__name__)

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
