"""Admin manual "Start exchange" action (sub-project B).

Admin-only, no LLM, no automatic trigger, and -- for v1 (owner decision) -- NO WhatsApp/customer
message of any kind: the button only creates the ``exchange_requests`` record through the existing
``ExchangeStore.create``, exactly as the customer exchange agent does (``app/agents/exchange.py``).

The HTTP wiring (``GET``/``POST /admin/orders/{order_name}/exchange``) lives in ``admin/router.py``;
this module holds the request model, the pure dialog/validation helpers, and the two orchestration
entry points ``build_exchange_dialog`` (dialog data) and ``start_exchange`` (create).

Design notes:
- Eligibility is the SAME deterministic 48-hour window the customer flow enforces
  (``core/exchange_eligibility.check_exchange_eligibility``). The server re-checks it itself; the
  browser cannot skip it. A CANCELLED order is a HARD block the admin override can never bypass
  (owner decision 2026-12-22): it is refused outright with no override box offered. Any OTHER
  ineligible reason (outside the 48-hour window / not delivered yet) needs an explicit
  ``override=true`` to proceed, and that override is always audit-logged (in ``router.py``).
- A duplicate is looked up by ``order_gid`` (not by phone), so an order already under exchange by a
  DIFFERENT phone is still caught; a lost unique-index race on ``create`` is re-read and reported as
  the same duplicate rather than a store error.
- The chosen size is validated server-side against the LIVE variant list (never the client string)
  and stock is re-checked at click time, reusing the ``core/size_change`` primitives
  (``non_size_options``/``size_of_variant``/``variant_in_stock``/``normalize_size``) rather than
  re-implementing them. Sizes are scoped to the ordered variant's colour (its non-size options), so
  a Black / L line can only swap to another Black size, never a Red one -- mirroring the
  pre-dispatch size-change rule.
- A duplicate is blocked if ANY exchange request already exists for the order, regardless of status.
  This matches the customer flow's own rule AND the DB-level ``ux_exchange_requests_active_order``
  unique index on ``exchange_requests(order_gid)`` -- so the narrower "open statuses only" reading
  would only hit an IntegrityError on a delivered/qc_failed predecessor. The existing request is
  returned so the panel can show it.
- Multi-item orders: the dialog lists every live line and the POST must name one (``item_index``);
  the record stores only order + size, so the item title/variant is surfaced for the audit log only
  -- no schema change.
"""

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Literal

import asyncpg
from pydantic import BaseModel, Field, StringConstraints

from app.core.exchange_eligibility import check_exchange_eligibility
from app.core.exchange_models import ExchangeRequest
from app.core.size_change import (
    live_lines,
    non_size_options,
    normalize_size,
    size_of_variant,
    variant_in_stock,
)
from app.deps import Container
from app.shopify.errors import ShopifyError, ShopifyGraphQLError
from app.shopify.models import AuthorizedOrder, LineItem, Order, ProductVariantInfo
from app.store.base import ExchangeOrderConflict

# conversations.id is a bigserial (bigint) -- bound thread_id to a positive signed-64-bit range so a
# junk/overflowing id is a clean 422 at the edge, never a downstream 500 on the lookup.
_MAX_THREAD_ID = 2**63 - 1

logger = logging.getLogger("app.admin.exchange_start")

# Echoed back verbatim in the audit log and stored only via the server-derived canonical size, but
# the raw client string is bounded here before any processing.
_Size = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=40)]


class ExchangeStartRequest(BaseModel):
    """One admin "Start exchange" submission. ``item_index`` is the 1-based position among the
    order's LIVE line items (``size_change.live_lines``); it may be omitted only for a single-item
    order. ``override`` must be ``True`` to proceed when the order is outside the eligibility
    window."""

    thread_id: int = Field(ge=1, le=_MAX_THREAD_ID)
    item_index: int | None = Field(default=None, ge=1)
    size: _Size
    override: bool = False


@dataclass(frozen=True)
class SizeOption:
    """One selectable size for the dialog dropdown. ``available`` is the only stock gate the
    Thetavas catalog exposes (``available_for_sale``); an unavailable size is shown but disabled."""

    size: str
    available: bool


@dataclass(frozen=True)
class ItemOption:
    """One exchangeable line item for the dialog's item picker."""

    index: int
    title: str
    variant_title: str | None
    sizes: tuple[SizeOption, ...]


@dataclass(frozen=True)
class ExchangeStartOutcome:
    """Result of a confirmed create. ``override_used`` is True when the order was ineligible and the
    admin ticked Start-anyway; ``item_title``/``item_variant_title`` are surfaced for the audit log
    only (the record itself stores just order + size). ``return_check_degraded`` is True when the
    open-return reverse-rule check was SKIPPED because the returns read was denied for missing scope
    (the caller emits a separate audit line for it)."""

    exchange: ExchangeRequest
    override_used: bool
    eligibility_reason: str
    item_title: str
    item_variant_title: str | None
    return_check_degraded: bool = False


class ExchangeStartError(Exception):
    """Base for the refusals ``start_exchange`` raises (caught and mapped to HTTP in router)."""


class ExchangeStartDuplicate(ExchangeStartError):
    """An exchange request already exists for this order (-> 409, show the existing one)."""

    def __init__(self, existing: ExchangeRequest) -> None:
        super().__init__("an exchange already exists for this order")
        self.existing = existing


class ExchangeNotEligible(ExchangeStartError):
    """The order is ineligible for an OVERRIDABLE reason (outside the 48-hour window, or not
    delivered yet) and no override was given (-> 409, ``needs_override``)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class ExchangeCancelled(ExchangeStartError):
    """The order is cancelled -- a HARD block that the admin override can NEVER bypass (owner
    decision 2026-12-22): a cancelled order's exchange is refused outright (-> 409, no override)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class ExchangeStartInvalid(ExchangeStartError):
    """The request is malformed for this order -- unknown/missing item, no size option on the
    product, or a size that is not a real variant of the ordered colour (-> 422)."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class ExchangeSizeUnavailable(ExchangeStartError):
    """The chosen size is a real variant but out of stock right now (-> 409)."""

    def __init__(self, size: str) -> None:
        super().__init__("that size is out of stock")
        self.size = size


class ExchangeStoreError(ExchangeStartError):
    """The exchange store could not be read or written (-> clean 502, never a 500)."""


class ExchangeBlockedByOpenReturn(ExchangeStartError):
    """The order already has an OPEN Shopify return (sub-project C reverse rule): a return and an
    exchange are mutually exclusive on an order, so the exchange is refused outright (-> 409)."""


class ExchangeReturnCheckUnavailable(ExchangeStartError):
    """Could not determine whether the order has an open return -- the returns read failed with
    something OTHER than a missing-scope ACCESS_DENIED (throttle, transport, an unreadable order,
    any other error). FAIL CLOSED: refuse rather than risk starting an exchange on an order that may
    have an open return (-> 503, retryable)."""


# --------------------------------------------------------------------------- pure helpers


def _candidate_variants(
    line: LineItem, variants: list[ProductVariantInfo]
) -> list[ProductVariantInfo]:
    """Variants of the line's product that are the SAME as the ordered variant on every non-size
    option (same colour) -- i.e. the sizes the customer could swap this line to. If the ordered
    variant is not in the live list, fall back to every variant that carries a size option."""
    old = next((v for v in variants if v.gid == line.variant_gid), None)
    sized = [v for v in variants if size_of_variant(v) is not None]
    if old is None:
        return sized
    wanted = non_size_options(old)
    return [v for v in sized if non_size_options(v) == wanted]


def size_options(line: LineItem, variants: list[ProductVariantInfo]) -> tuple[SizeOption, ...]:
    """The dropdown's sizes for one line, scoped to the ordered colour, de-duplicated by canonical
    size (first spelling kept), with stock shown. Order follows the live variant list."""
    out: list[SizeOption] = []
    seen: set[str] = set()
    for v in _candidate_variants(line, variants):
        raw = size_of_variant(v)
        if raw is None:
            continue
        key = normalize_size(raw)
        if key in seen:
            continue
        seen.add(key)
        out.append(SizeOption(size=raw, available=variant_in_stock(v)))
    return tuple(out)


def classify_size(
    line: LineItem, variants: list[ProductVariantInfo], requested: str
) -> tuple[Literal["ok", "unavailable", "unknown"], ProductVariantInfo | None]:
    """Resolve a requested size against the live variants of the ordered colour.

    ``ok`` + the target variant when it exists and is in stock; ``unavailable`` when the size is a
    real variant but out of stock; ``unknown`` when no variant of the ordered colour has that size.
    """
    wanted = normalize_size(requested)
    match = next(
        (
            v
            for v in _candidate_variants(line, variants)
            if (raw := size_of_variant(v)) is not None and normalize_size(raw) == wanted
        ),
        None,
    )
    if match is None:
        return ("unknown", None)
    if not variant_in_stock(match):
        return ("unavailable", None)
    return ("ok", match)


def _resolve_line(order: Order, item_index: int | None) -> LineItem:
    """The live line the admin chose. A single-item order may omit the index; a multi-item order
    must name one (``ExchangeStartInvalid`` otherwise, so the dialog asks which)."""
    lines = live_lines(order)
    if not lines:
        raise ExchangeStartInvalid("this order has no items to exchange.")
    if item_index is None:
        if len(lines) != 1:
            raise ExchangeStartInvalid("choose which item to exchange.")
        return lines[0]
    if not 1 <= item_index <= len(lines):
        raise ExchangeStartInvalid("choose which item to exchange.")
    return lines[item_index - 1]


def exchange_dict(exchange: ExchangeRequest) -> dict[str, object]:
    """The panel's shape for an exchange request (matches the thread-detail exchange payload)."""
    return {
        "id": exchange.id,
        "requested_size": exchange.requested_size,
        "status": exchange.status,
        "requested_at": exchange.requested_at,
        "return_tracking_url": exchange.return_tracking_url,
        "replacement_tracking_url": exchange.replacement_tracking_url,
    }


# --------------------------------------------------------------------------- orchestration


def _is_scope_denied(exc: ShopifyError) -> bool:
    """True only for a missing-scope ACCESS_DENIED top-level GraphQL error (not a throttle/transport
    error -- ``ShopifyThrottled``/``ShopifyUnavailable`` are separate subclasses, not
    ``ShopifyGraphQLError``). This is the ONLY failure the reverse rule may degrade (allow) on."""
    return isinstance(exc, ShopifyGraphQLError) and "ACCESS_DENIED" in exc.codes


async def _classify_open_return(
    c: Container, order_gid: str
) -> Literal["open", "clear", "degraded"]:
    """Decide the sub-project C reverse rule for an order: ``open`` (has an OPEN Shopify return,
    must refuse), ``clear`` (no open return, proceed), or ``degraded`` (the returns read was denied
    for MISSING SCOPE only -- allow, so the existing exchange flow is not broken before
    ``read_returns`` is granted; a degraded allow is audited by the caller).

    FAIL CLOSED on everything else: a throttle / transport error / unreadable order / any non-scope
    ``ShopifyError`` raises ``ExchangeReturnCheckUnavailable`` so the exchange is refused (503)
    rather than risk starting it on an order that may have an open return. (Once ``read_returns`` is
    granted the scope-degrade path should also become fail-closed -- see the GO-LIVE note.)"""
    try:
        ctx = await c.shopify.get_return_context(order_gid)
    except ShopifyError as exc:
        if _is_scope_denied(exc):
            logger.warning(
                "exchange: open-return check degraded (missing scope) type=%s", type(exc).__name__
            )
            return "degraded"
        logger.warning("exchange: open-return check failed type=%s", type(exc).__name__)
        raise ExchangeReturnCheckUnavailable("could not check for an open return") from exc
    return "open" if ctx.has_open_return() else "clear"


async def _existing_for_order(c: Container, order_gid: str) -> ExchangeRequest | None:
    """The exchange request already on this order (any phone, any status), or None. A genuine store
    failure becomes a clean ``ExchangeStoreError`` (5xx upstream) -- but the typed
    ``ExchangeOrderConflict`` is NOT a store failure, so it is left to propagate to the caller."""
    try:
        return await c.exchanges.get_by_order_gid(order_gid)
    except (asyncpg.PostgresError, OSError) as exc:
        logger.warning("exchange get_by_order_gid failed type=%s", type(exc).__name__)
        raise ExchangeStoreError("exchange store unavailable") from exc


async def build_exchange_dialog(
    c: Container, auth: AuthorizedOrder, now: datetime
) -> dict[str, object]:
    """Read-only dialog data: eligibility (plain words + machine code), any existing request, and --
    per live line -- the swap sizes with stock. One live order read already happened (ownership
    check); this makes one ``get_product_variants`` call per distinct product on the order, run
    concurrently.

    Raises ``ExchangeStoreError`` if the exchange store cannot be read, ``ShopifyError`` if a
    variants read fails, and ``ExchangeReturnCheckUnavailable`` if the open-return check could not
    be performed for a non-scope reason (all surfaced as a clean 5xx by the caller)."""
    order = auth.order
    eligibility = check_exchange_eligibility(order, now)
    existing = await _existing_for_order(c, order.gid)
    base: dict[str, object] = {
        "order_name": order.name,
        "eligible": eligibility.eligible,
        "eligibility_reason": eligibility.reason,
        # The dialog uses this to decide whether an override box may be shown at all: a cancelled
        # order is never overridable, so the box is hidden and the create is not offered.
        "eligibility_code": eligibility.code,
        "already_exchanged": exchange_dict(existing) if existing is not None else None,
        # Sub-project C reverse rule: an order with an OPEN return cannot also be exchanged.
        "blocked_by_return": False,
    }
    if existing is not None:
        # An existing exchange already blocks a new one; skip the Shopify returns read entirely.
        base["items"] = []
        return base

    blocked_by_return = await _classify_open_return(c, order.gid) == "open"
    base["blocked_by_return"] = blocked_by_return
    if blocked_by_return:
        base["items"] = []
        return base

    lines = live_lines(order)
    variants_by_line = await _variants_for_lines(c, lines)
    items = [
        ItemOption(
            index=i,
            title=line.title,
            variant_title=line.variant_title,
            sizes=size_options(line, variants_by_line[i - 1]),
        )
        for i, line in enumerate(lines, 1)
    ]
    base["items"] = [
        {
            "index": it.index,
            "title": it.title,
            "variant_title": it.variant_title,
            "sizes": [{"size": s.size, "available": s.available} for s in it.sizes],
        }
        for it in items
    ]
    return base


async def _variants_for_lines(
    c: Container, lines: list[LineItem]
) -> list[list[ProductVariantInfo]]:
    """Live variants for each line's product (``[]`` for a line with no product gid), fetched
    concurrently. A ``ShopifyError`` on any fetch propagates (clean 5xx upstream)."""

    async def one(line: LineItem) -> list[ProductVariantInfo]:
        if line.product_gid is None:
            return []
        return await c.shopify.get_product_variants(line.product_gid)

    # No return_exceptions: a failed variants read (ShopifyError, or any other) must abort the
    # whole dialog, which is exactly gather's default "raise the first exception" -- a half-built
    # dialog is never returned. The list order matches ``lines`` (gather preserves input order).
    return list(await asyncio.gather(*(one(line) for line in lines)))


async def start_exchange(
    c: Container, auth: AuthorizedOrder, req: ExchangeStartRequest, now: datetime
) -> ExchangeStartOutcome:
    """Create the exchange request after re-validating everything server-side.

    Order of checks: block a duplicate (show the existing one, found by order_gid so an order
    already under exchange by ANOTHER phone is caught too) -> resolve the chosen live line ->
    validate the size against the live variants and re-check stock (always, even with override) ->
    enforce eligibility -> create. Eligibility has two shapes: a CANCELLED order is a hard block the
    override can never bypass (``ExchangeCancelled``); any other ineligible reason (outside the
    window / not delivered yet) is bypassable only with an explicit ``override``
    (``ExchangeNotEligible`` otherwise). The record stores only order + size; the item title/variant
    ride back on the outcome for the audit log.

    The sub-project C reverse rule runs right after the duplicate check: an OPEN Shopify return on
    the order raises ``ExchangeBlockedByOpenReturn`` (409); a returns read that fails for a
    non-scope reason raises ``ExchangeReturnCheckUnavailable`` (fail closed, 503); a missing-scope
    denial is allowed through and flagged on the outcome (``return_check_degraded``) for the caller.

    Raises ``ExchangeStartDuplicate`` / ``ExchangeCancelled`` / ``ExchangeNotEligible`` /
    ``ExchangeStartInvalid`` / ``ExchangeSizeUnavailable`` / ``ExchangeStoreError`` /
    ``ExchangeBlockedByOpenReturn`` / ``ExchangeReturnCheckUnavailable``; a ``ShopifyError`` from
    the variants read propagates unchanged (clean 5xx upstream). Nothing is created unless the final
    store write returns."""
    order = auth.order
    phone = auth.verified_phone

    existing = await _existing_for_order(c, order.gid)
    if existing is not None:
        raise ExchangeStartDuplicate(existing)

    # Reverse rule (sub-project C): a return and an exchange are mutually exclusive on an order.
    # ``open`` -> refuse; ``degraded`` -> missing-scope allow (audited by the caller); a non-scope
    # failure raised ``ExchangeReturnCheckUnavailable`` already (fail closed).
    return_check = await _classify_open_return(c, order.gid)
    if return_check == "open":
        raise ExchangeBlockedByOpenReturn()

    line = _resolve_line(order, req.item_index)
    if line.product_gid is None:
        raise ExchangeStartInvalid("this item cannot be exchanged (no product information).")

    variants = await c.shopify.get_product_variants(line.product_gid)
    kind, target = classify_size(line, variants, req.size)
    if kind == "unknown":
        raise ExchangeStartInvalid("that size is not available for this item.")
    if kind == "unavailable" or target is None:
        raise ExchangeSizeUnavailable(req.size)

    eligibility = check_exchange_eligibility(order, now)
    if eligibility.code == "cancelled":
        # A cancelled order is NEVER exchangeable -- the override does not apply (owner decision).
        raise ExchangeCancelled(eligibility.reason)
    if not eligibility.eligible and not req.override:
        raise ExchangeNotEligible(eligibility.reason)

    stored_size = size_of_variant(target) or req.size
    try:
        created = await c.exchanges.create(order.gid, order.name, phone, stored_size)
    except ExchangeOrderConflict as exc:
        # Lost the unique-index race (another create landed between our pre-check and now): re-read
        # the winner and report it as the duplicate, rather than a store error.
        winner = await _existing_for_order(c, order.gid)
        if winner is not None:
            raise ExchangeStartDuplicate(winner) from exc
        raise ExchangeStoreError("exchange store conflict") from exc
    except (asyncpg.PostgresError, OSError) as exc:
        logger.warning("exchange create failed type=%s", type(exc).__name__)
        raise ExchangeStoreError("exchange store unavailable") from exc

    return ExchangeStartOutcome(
        exchange=created,
        override_used=not eligibility.eligible,
        eligibility_reason=eligibility.reason,
        item_title=line.title,
        item_variant_title=line.variant_title,
        return_check_degraded=return_check == "degraded",
    )
