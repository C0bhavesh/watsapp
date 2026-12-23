"""Admin manual "Start return" action (sub-project C).

Admin-only, no LLM, no automatic trigger. A single button on the Order Details panel that, for a
DELIVERED, non-cancelled order, records a Shopify RETURN as an audited override of the store's
no-returns-after-delivery policy. It creates the return ONLY -- no refund, no restock, and NO
customer/WhatsApp message anywhere (owner decision). The HTTP wiring (``GET``/``POST
/admin/orders/{order_name}/return``) lives in ``admin/router.py``; this module holds the request
models, the pure eligibility/validation helpers, and the two orchestration entry points
``build_return_dialog`` (dialog data) and ``start_return`` (create).

Design notes:
- Eligibility is deterministic and re-checked server-side (the browser cannot skip it): the order
  must be genuinely DELIVERED (``core.delivery_outcome.fulfillment_is_genuinely_delivered`` -- the
  same RTO-aware rule the delivery sweep uses) and NOT cancelled. There is NO time window: this is a
  policy override, so every use is audit-logged with ``override=policy``.
- Four hard refusals, none overridable: not delivered, cancelled, an exchange request already
  exists for the order (found by ``order_gid``, any phone -- the exchange is surfaced so the admin
  can see it), or the order already has an OPEN Shopify return. The exchange and return features are
  mutually exclusive on an order (the reverse rule lives in ``exchange_start``).
- A return is recorded against FulfillmentLineItem ids. The returnable lines and each line's
  REMAINING returnable quantity come LIVE from Shopify (``get_return_context`` ->
  ``returnableFulfillments``), never from the client: a requested id must be in that set and the
  quantity must be 1..remaining. Each ticked line carries a REQUIRED ``ReturnReason`` and an
  OPTIONAL note (``returnReasonNote``), and the note is REQUIRED when the reason is OTHER. The note
  is bounded (<=255) and control-char-sanitized before it leaves this module.
- Nothing is created unless Shopify confirms the ``returnCreate``; the mirror is then refreshed
  (``refresh_order_mirror``), degrading to ``confirmed=False`` (saved_unconfirmed) if the read-back
  fails -- the return still stands.

Schema note: the Shopify return field/arg names were VERIFIED live (Admin API 2026-07, 2026-12-23).
``returnCreate(returnInput: ReturnInput!)`` takes ``ReturnLineItemInput`` with a
``returnReasonDefinitionId`` (a live ``ReturnReasonDefinition`` id, NOT a ``returnReason`` enum) and
an optional ``returnReasonNote``; there is NO ``notifyCustomer`` field. The admin ``ReturnReason``
values below are mapped to definition HANDLES and resolved to ids at request time in
``app/shopify/client.py`` (``REASON_HANDLES`` + ``_resolve_reason_definition_ids``); an unresolvable
reason fails closed. See the GO-LIVE checklist for the remaining live-smoke items.
"""

import logging
import re
from dataclasses import dataclass
from typing import Annotated, Literal, get_args

import asyncpg
from pydantic import BaseModel, Field, StringConstraints, model_validator

from app.admin.order_action_mirror import refresh_order_mirror
from app.core.delivery_outcome import fulfillment_is_genuinely_delivered
from app.core.exchange_models import ExchangeRequest
from app.deps import Container
from app.shopify.models import AuthorizedOrder, Order, ReturnInfo, ReturnLineItemInput

logger = logging.getLogger("app.admin.return_start")

# conversations.id is a bigserial (bigint) -- bound thread_id to a positive signed-64-bit range so a
# junk/overflowing id is a clean 422 at the edge, never a downstream 500 on the lookup.
_MAX_THREAD_ID = 2**63 - 1

# Admin return-reason vocabulary. Each value maps to a Shopify ``ReturnReasonDefinition`` handle
# (``app.shopify.client.REASON_HANDLES``), resolved to a live id at request time -- the input is a
# definition id, not a ``returnReason`` enum. An invalid reason is a clean 422 at the edge because
# the request model types ``reason`` as this Literal; ``RETURN_REASONS`` (the dialog's option list)
# is derived from it so the two never drift.
ReturnReason = Literal[
    "COLOR",
    "DEFECTIVE",
    "NOT_AS_DESCRIBED",
    "OTHER",
    "SIZE_TOO_LARGE",
    "SIZE_TOO_SMALL",
    "STYLE",
    "UNKNOWN",
    "UNWANTED",
    "WRONG_ITEM",
]
RETURN_REASONS: tuple[str, ...] = get_args(ReturnReason)

# A bounded list of ticked lines; a single line's quantity is bounded here too (the real cap is the
# line's REMAINING returnable quantity, enforced in start_return against the live Shopify read).
_MAX_ITEMS = 50
_MAX_QTY = 1000
_NOTE_MAX = 255
# ASCII C0/DEL control chars PLUS the Unicode separators and bidi controls that a plain
# "[\x00-\x1f\x7f]" misses: U+2028 line sep, U+2029 paragraph sep, U+202A-202E bidi embeddings/
# overrides, U+2066-2069 bidi isolates -- all can forge a line break or spoof display direction in
# a note shown to a human or sent to Shopify.
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f\u2028\u2029\u202a-\u202e\u2066-\u2069]")

# A fulfillment-line-item gid as the panel echoes it back. Bounded for sanity; a value that is not
# actually a returnable line of THIS order is rejected server-side (ReturnStartInvalid).
_Gid = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
_RawNote = Annotated[str, StringConstraints(max_length=2000)]


def sanitize_note(raw: str | None) -> str:
    """Control-char-free, whitespace-trimmed, length-capped return-reason note (admin DATA).

    Collapses every control character (newlines/tabs/CR included) to a space so a Shopify-bound note
    can never carry a forged line, then trims and caps at 255. Returns "" for None/blank."""
    if raw is None:
        return ""
    return _CONTROL_CHARS_RE.sub(" ", raw).strip()[:_NOTE_MAX]


def reason_label(reason: str) -> str:
    """Human label for a ReturnReason enum value (e.g. SIZE_TOO_LARGE -> 'Size too large')."""
    return reason.replace("_", " ").capitalize()


class ReturnLineInput(BaseModel):
    """One ticked line in a return submission: a returnable fulfillment-line-item, how many units to
    return, a required reason, and an optional note (required when the reason is OTHER)."""

    fulfillment_line_item_id: _Gid
    quantity: int = Field(ge=1, le=_MAX_QTY)
    reason: ReturnReason
    note: _RawNote | None = None

    @model_validator(mode="after")
    def _note_required_for_other(self) -> "ReturnLineInput":
        # Validate on the SANITIZED note so a note that is only whitespace/control chars is treated
        # as missing for an OTHER reason (a clean 422), matching how it is stored.
        if self.reason == "OTHER" and not sanitize_note(self.note):
            raise ValueError("a note is required when the reason is Other")
        return self


class ReturnStartRequest(BaseModel):
    """One admin "Start return" submission: the thread (for the ownership check) and the ticked
    lines. The list is bounded and must not name the same line twice."""

    thread_id: int = Field(ge=1, le=_MAX_THREAD_ID)
    items: list[ReturnLineInput] = Field(min_length=1, max_length=_MAX_ITEMS)

    @model_validator(mode="after")
    def _no_duplicate_lines(self) -> "ReturnStartRequest":
        gids = [it.fulfillment_line_item_id for it in self.items]
        if len(set(gids)) != len(gids):
            raise ValueError("each item may be listed only once")
        return self


@dataclass(frozen=True)
class ReturnEligibility:
    eligible: bool
    reason: str
    code: Literal["delivered", "cancelled", "not_delivered"]


@dataclass(frozen=True)
class ReturnStartOutcome:
    """Result of a committed return. ``confirmed`` is False when the return was created but the
    post-write mirror read-back failed (the return still stands). ``items`` rides back for the audit
    log (the exact lines/reasons recorded)."""

    return_info: ReturnInfo
    confirmed: bool
    items: tuple[ReturnLineItemInput, ...]


class ReturnStartError(Exception):
    """Base for the refusals ``start_return`` raises (caught and mapped to HTTP in router)."""


class ReturnNotDelivered(ReturnStartError):
    """The order is not (genuinely) delivered yet (-> 409). Not overridable."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class ReturnCancelled(ReturnStartError):
    """The order is cancelled (-> 409). Not overridable."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class ReturnExchangeExists(ReturnStartError):
    """An exchange request already exists for this order (-> 409, show it). Not overridable."""

    def __init__(self, existing: ExchangeRequest) -> None:
        super().__init__("an exchange request already exists for this order")
        self.existing = existing


class ReturnAlreadyOpen(ReturnStartError):
    """The order already has an OPEN Shopify return (-> 409, show it). Not overridable."""

    def __init__(self, existing: ReturnInfo) -> None:
        super().__init__("this order already has an open return")
        self.existing = existing


class ReturnStartInvalid(ReturnStartError):
    """The request is malformed for this order -- a line that is not returnable, or a quantity above
    the line's remaining returnable amount (-> 422)."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class ReturnStoreError(ReturnStartError):
    """The exchange store (the duplicate-exchange lookup) could not be read (-> clean 502)."""


# --------------------------------------------------------------------------- pure helpers


def return_eligibility(order: Order) -> ReturnEligibility:
    """Eligible only for a non-cancelled, genuinely DELIVERED order (no time window).

    A cancelled order is refused before the delivery check. "Delivered" uses the same RTO-aware
    rule as the delivery sweep (``fulfillment_is_genuinely_delivered``): a marked-delivered-then-
    returned shipment does not count. ``reason`` is plain words for the dialog."""
    if order.is_cancelled():
        return ReturnEligibility(
            eligible=False, reason="this order is cancelled.", code="cancelled"
        )
    if not any(fulfillment_is_genuinely_delivered(f) for f in order.fulfillments):
        return ReturnEligibility(
            eligible=False, reason="this order has not been delivered yet.", code="not_delivered"
        )
    return ReturnEligibility(
        eligible=True,
        reason="this order is delivered; a return is recorded as a policy override.",
        code="delivered",
    )


def return_dict(ri: ReturnInfo) -> dict[str, object]:
    """The panel's shape for an existing Shopify return."""
    return {"id": ri.gid, "status": ri.status}


def exchange_summary(exchange: ExchangeRequest) -> dict[str, object]:
    """The panel's shape for an existing exchange request (so the dialog can show it)."""
    return {
        "id": exchange.id,
        "requested_size": exchange.requested_size,
        "status": exchange.status,
        "requested_at": exchange.requested_at,
    }


def reason_options() -> list[dict[str, str]]:
    """The reason dropdown's options (value + human label)."""
    return [{"value": r, "label": reason_label(r)} for r in RETURN_REASONS]


# --------------------------------------------------------------------------- orchestration


async def _existing_exchange(c: Container, order_gid: str) -> ExchangeRequest | None:
    """The exchange request already on this order (any phone, any status), or None. A genuine store
    failure becomes a clean ``ReturnStoreError`` (502 upstream)."""
    try:
        return await c.exchanges.get_by_order_gid(order_gid)
    except (asyncpg.PostgresError, OSError) as exc:
        logger.warning("return: exchange get_by_order_gid failed type=%s", type(exc).__name__)
        raise ReturnStoreError("exchange store unavailable") from exc


async def build_return_dialog(c: Container, auth: AuthorizedOrder) -> dict[str, object]:
    """Read-only dialog data: eligibility in plain words, any existing exchange or open return (so
    the panel can refuse instead of offering a new return), the still-returnable lines with their
    remaining returnable quantity, and the reason list.

    One live Shopify order read already happened (ownership check). The returnable/returns read is
    made only for a delivered order (nothing is returnable otherwise). Raises ``ReturnStoreError``
    if the exchange store cannot be read and ``ShopifyError`` if the returns read fails (both a
    clean 5xx upstream)."""
    order = auth.order
    eligibility = return_eligibility(order)
    existing_exchange = await _existing_exchange(c, order.gid)
    base: dict[str, object] = {
        "order_name": order.name,
        "eligible": eligibility.eligible,
        "eligibility_reason": eligibility.reason,
        "eligibility_code": eligibility.code,
        "already_exchanged": (
            exchange_summary(existing_exchange) if existing_exchange is not None else None
        ),
        "open_return": None,
        "reasons": reason_options(),
        "items": [],
    }
    if existing_exchange is not None or eligibility.code != "delivered":
        # An exchange exists, or the order is not delivered/cancelled: no return form is offered, so
        # skip the Shopify returns read entirely.
        return base

    ctx = await c.shopify.get_return_context(order.gid)
    open_return = next((r for r in ctx.open_returns if r.is_open()), None)
    if open_return is not None:
        base["open_return"] = return_dict(open_return)
        return base
    base["items"] = [
        {
            "fulfillment_line_item_id": li.fulfillment_line_item_gid,
            "title": li.title,
            "variant_title": li.variant_title,
            "returnable_quantity": li.quantity,
        }
        for li in ctx.returnable_line_items
        if li.quantity > 0
    ]
    return base


async def start_return(
    c: Container, auth: AuthorizedOrder, req: ReturnStartRequest
) -> ReturnStartOutcome:
    """Record the Shopify return after re-validating everything server-side.

    Order of checks (all hard, none overridable): cancelled -> not delivered -> an exchange exists
    for the order -> an OPEN Shopify return exists -> each requested line is a live returnable line
    of THIS order with quantity 1..remaining. Only then is ``returnCreate`` sent (records the return
    only -- no refund/restock/message); the mirror is refreshed afterwards.

    Raises ``ReturnCancelled`` / ``ReturnNotDelivered`` / ``ReturnExchangeExists`` /
    ``ReturnAlreadyOpen`` / ``ReturnStartInvalid`` / ``ReturnStoreError``; a ``ShopifyError`` from
    the returns read or the create propagates unchanged (clean 5xx upstream). Nothing is created
    unless ``create_return`` returns."""
    order = auth.order

    eligibility = return_eligibility(order)
    if eligibility.code == "cancelled":
        raise ReturnCancelled(eligibility.reason)
    if eligibility.code == "not_delivered":
        raise ReturnNotDelivered(eligibility.reason)

    existing_exchange = await _existing_exchange(c, order.gid)
    if existing_exchange is not None:
        raise ReturnExchangeExists(existing_exchange)

    ctx = await c.shopify.get_return_context(order.gid)
    open_return = next((r for r in ctx.open_returns if r.is_open()), None)
    if open_return is not None:
        raise ReturnAlreadyOpen(open_return)

    returnable = {li.fulfillment_line_item_gid: li for li in ctx.returnable_line_items}
    validated: list[ReturnLineItemInput] = []
    for it in req.items:
        line = returnable.get(it.fulfillment_line_item_id)
        if line is None or line.quantity <= 0:
            raise ReturnStartInvalid("one of the selected items is not returnable for this order.")
        if not 1 <= it.quantity <= line.quantity:
            raise ReturnStartInvalid(
                f"quantity for '{line.title}' must be between 1 and {line.quantity}."
            )
        validated.append(
            ReturnLineItemInput(
                fulfillment_line_item_gid=it.fulfillment_line_item_id,
                quantity=it.quantity,
                reason=it.reason,
                note=sanitize_note(it.note) or None,
            )
        )

    created = await c.shopify.create_return(auth, validated)
    refresh = await refresh_order_mirror(c, order)
    return ReturnStartOutcome(
        return_info=created, confirmed=refresh.confirmed, items=tuple(validated)
    )
