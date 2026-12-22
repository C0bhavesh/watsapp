"""Admin manual "Dispatch" / "Update tracking" action on the Order Details panel.

Admin-only, no LLM, no automatic trigger. Creates the Shopify fulfillment (with courier + tracking)
for a not-yet-dispatched order, or updates the existing fulfillment's tracking for one already
dispatched. ``notifyCustomer`` is false on both writes (owner decision: Shopify's own customer
emails stay OFF). The HTTP wiring lives in ``admin/router.py``; this module holds the request model,
the pure refusal check, and the ``apply_dispatch`` orchestration.

Design notes:
- The order is re-fetched LIVE and ownership-checked before this runs (router). We decide
  create-vs-update from the order's LIVE fulfillments (attached during the ownership resolve),
  ignoring CANCELLED fulfillments: exactly one non-cancelled fulfillment -> update its tracking
  (``fulfillmentTrackingInfoUpdate``); none -> create one for every fulfillable fulfillment order
  (``fulfillmentCreate``); more than one non-cancelled fulfillment -> refuse (409) so we never
  silently edit the wrong one. A cancelled order is refused; an order with nothing left to fulfill
  is refused rather than creating an empty fulfillment.
- This writes the SAME Shopify fulfillment a manual dispatch in Shopify admin would, firing the
  same ``fulfillments/create``/``fulfillments/update`` webhooks the mirror already processes -- so
  it does not double-process the hourly tracking sweep, which keys proactive messages off ad2ship
  courier-status progression (``{kind}:{fulfillment_gid}``), not off fulfillment creation.
"""

from dataclasses import dataclass
from typing import Annotated

from pydantic import BaseModel, Field, StringConstraints, model_validator

from app.admin.order_action_mirror import refresh_order_mirror
from app.deps import Container
from app.shopify.models import AuthorizedOrder, Order

# conversations.id is a bigserial (bigint); bound thread_id to a positive signed-64-bit range so a
# junk/overflowing id is a clean 422 at the edge, never a downstream 500 on the lookup.
_MAX_THREAD_ID = 2**63 - 1

_Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]

# reason -> clear 409 message shown in the panel.
REFUSAL_MESSAGES: dict[str, str] = {
    "cancelled": "This order is cancelled; it can no longer be dispatched.",
    "nothing_to_dispatch": "This order has nothing left to dispatch.",
    "multiple_fulfillments": (
        "This order has more than one active fulfillment; update tracking in Shopify instead."
    ),
}


class DispatchRequest(BaseModel):
    """One admin Dispatch / Update-tracking submission. ``courier`` and ``tracking_number`` are
    required; ``tracking_url`` is optional but, if present, must be an http(s) URL."""

    thread_id: int = Field(ge=1, le=_MAX_THREAD_ID)
    courier: _Text
    tracking_number: _Text
    tracking_url: str | None = Field(default=None, max_length=2048)

    @model_validator(mode="after")
    def _validate_url(self) -> "DispatchRequest":
        if self.tracking_url is not None:
            url = self.tracking_url.strip()
            if not url:
                self.tracking_url = None
            elif not (url.startswith("https://") or url.startswith("http://")):
                raise ValueError("tracking_url must start with http:// or https://")
            else:
                self.tracking_url = url
        return self


@dataclass(frozen=True)
class DispatchOutcome:
    """``action`` is "created" (new fulfillment) or "updated" (existing fulfillment's tracking).
    ``confirmed`` is False when the write committed but the mirror read-back failed."""

    order: Order
    action: str
    confirmed: bool


class DispatchRefused(Exception):
    """Dispatch refused on a cancelled order, or one with nothing left to fulfill (-> 409)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def dispatch_refusal(order: Order) -> str | None:
    """The reason a dispatch would be refused, or None if it can proceed."""
    if order.is_cancelled():
        return "cancelled"
    return None


async def apply_dispatch(
    c: Container, auth: AuthorizedOrder, req: DispatchRequest
) -> DispatchOutcome:
    """Create the fulfillment (or update the existing one's tracking), then refresh the mirror.

    Raises ``DispatchRefused`` (cancelled / nothing to dispatch) before any mutation; a Shopify
    ``userErrors`` surfaces as ``ShopifyUserError`` and a top-level/transport error stays typed (the
    router maps them). After the write commits, the order is re-read and the mirror refreshed -- a
    failure THERE degrades to ``confirmed=False`` (the write stands), never an error."""
    order = auth.order
    reason = dispatch_refusal(order)
    if reason is not None:
        raise DispatchRefused(reason)

    # CANCELLED fulfillments are ignored when deciding create-vs-update (fix H): a cancelled
    # fulfillment has no live tracking to update and must not block a fresh create. If MORE THAN ONE
    # non-cancelled fulfillment exists we refuse rather than silently editing the first -- which one
    # the tracking belongs to is ambiguous, so the admin must update it in Shopify.
    existing = [
        f for f in order.fulfillments if f.gid and (f.status or "").upper() != "CANCELLED"
    ]
    if len(existing) > 1:
        raise DispatchRefused("multiple_fulfillments")
    if existing:
        await c.shopify.update_fulfillment_tracking(
            auth,
            fulfillment_id=existing[0].gid,
            company=req.courier,
            number=req.tracking_number,
            url=req.tracking_url,
        )
        action = "updated"
    else:
        fulfillment_orders = await c.shopify.get_fulfillment_orders(order.gid)
        fulfillable = [fo.gid for fo in fulfillment_orders if fo.is_fulfillable()]
        if not fulfillable:
            raise DispatchRefused("nothing_to_dispatch")
        await c.shopify.create_fulfillment(
            auth,
            fulfillment_order_ids=fulfillable,
            company=req.courier,
            number=req.tracking_number,
            url=req.tracking_url,
        )
        action = "created"

    refresh = await refresh_order_mirror(c, order)
    return DispatchOutcome(order=refresh.order, action=action, confirmed=refresh.confirmed)
