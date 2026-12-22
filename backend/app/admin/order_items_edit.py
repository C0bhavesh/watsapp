"""Admin editable Order Items panel (NEW feature): edit the products + amount on an order.

Admin-only, no LLM, no automatic trigger. The HTTP wiring lives in ``admin/router.py``; this module
holds the request models, the pure validation/plan-building helpers, and the two orchestration entry
points ``build_order_items_dialog`` (read-only dialog data) and ``apply_order_items_edit`` (the one
atomic write).

Owner decisions (2026-12-22):
- A line's variant may be swapped to ANY variant of the SAME product (size/colour change) with NO
  stock check -- a merchant-disabled/out-of-stock variant is still swappable (the team handles a
  stock-out afterwards, exactly as the customer size-change flow does). The quantity of a line may
  be changed, and a line may be removed (quantity 0). A DIFFERENT product may be added (the admin
  searches products, then picks a variant); again no stock check.
- The admin may set a target order TOTAL. The server computes the delta against the post-item-edit
  calculated total and applies the right edit: a lower target -> a fixed-amount line-item discount;
  a higher target -> a custom "Price adjustment" line. The dialog pre-fills the field with the live
  total and shows old -> new in the confirm step.
- NO customer message or reminder is involved; ``orderEditCommit`` always runs with
  ``notifyCustomer: false`` (handled in the client).

Safety: the order is re-fetched LIVE and ownership-checked before anything (the browser's view is
never trusted); a cancelled or already-dispatched order is refused; every variant id is validated
against the order's own product (a swap) or the chosen product (an addition) read live from Shopify;
quantities and the amount are bounded. The whole edit is applied atomically by
``ShopifyClient.edit_order_items`` (begin -> ops -> commit): a failure at any step before commit
leaves the order untouched. The local mirror is refreshed only after Shopify confirms.
"""

import asyncio
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from pydantic import BaseModel, Field

from app.admin.order_action_mirror import refresh_order_mirror
from app.core.size_change import live_lines
from app.deps import Container
from app.shopify.errors import SizeEditError
from app.shopify.models import (
    AuthorizedOrder,
    LineAdd,
    LineEdit,
    LineItem,
    Money,
    Order,
    ProductVariantInfo,
)

# conversations.id is a bigserial (bigint); bound thread_id to a positive signed-64-bit range so a
# junk/overflowing id is a clean 422 at the edge, never a downstream 500 on the lookup.
_MAX_THREAD_ID = 2**63 - 1
# A single line's quantity cap -- generous for a boutique order, but far below anything that could
# be used to inflate a response or abuse the edit. Removal is expressed as quantity 0.
_MAX_QTY = 1000
# Upper bound on a target order total (INR). Finite, non-negative and <= this, at most 2 decimals.
_MAX_AMOUNT = Decimal("10000000")


class LineEditRequest(BaseModel):
    """One change to an existing order line. ``line_index`` is 1-based into the order's LIVE lines
    (``core.size_change.live_lines``). ``expected_variant_id`` is the variant the dialog SAW on that
    line when it loaded; the server rejects the edit (409) if the live line no longer holds it (a
    stale/replayed payload after the order changed underneath). ``new_variant_id`` set = swap the
    line to that variant; omitted/None = keep the current variant. ``quantity`` is the desired final
    quantity (0 removes the line); a swap requires quantity >= 1."""

    line_index: int = Field(ge=1)
    # Required WHENEVER this edit actually changes the line (swap or quantity change) -- enforced in
    # ``_build_line_edits`` after no-op edits are dropped, so the staleness guard always has the
    # dialog's variant to check. A no-op edit may omit it. Additions (LineAddRequest) unaffected.
    expected_variant_id: str | None = Field(default=None, max_length=256)
    new_variant_id: str | None = Field(default=None, max_length=256)
    quantity: int = Field(ge=0, le=_MAX_QTY)


class LineAddRequest(BaseModel):
    """A different product to add. ``product_id`` is the product chosen from search; ``variant_id``
    must be one of that product's variants (validated live). ``quantity`` >= 1."""

    product_id: str = Field(max_length=256)
    variant_id: str = Field(max_length=256)
    quantity: int = Field(ge=1, le=_MAX_QTY)


class OrderItemsEditRequest(BaseModel):
    """One admin save of the Order Items panel. Any of the three sections may be present; an empty
    request (nothing changed) is a no-op success with no Shopify call. ``target_total`` is a plain
    decimal string (e.g. ``"899.00"``); omitted/None leaves the amount to the item edits."""

    thread_id: int = Field(ge=1, le=_MAX_THREAD_ID)
    line_edits: list[LineEditRequest] = Field(default_factory=list, max_length=50)
    additions: list[LineAddRequest] = Field(default_factory=list, max_length=50)
    target_total: str | None = Field(default=None, max_length=32)
    # Advisory flag from the UI meaning "hold the total at target even though it equals the current
    # total". The server holds an equal target WHENEVER there are item changes (so a pricier
    # swap/add is absorbed by a discount) regardless of this flag; with NO item changes an equal
    # target is always a no-op (nothing to hold), so keep_total alone never opens a Shopify session.
    keep_total: bool = False


class OrderItemsEditRefused(Exception):
    """The edit is refused on a cancelled / already-dispatched order (-> 409)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class OrderItemsEditInvalid(Exception):
    """The request is malformed for this order -- unknown line, foreign/unknown variant, a swap to
    quantity 0, a duplicate target, a draft/archived product addition, or a bad/unachievable target
    amount (-> 422)."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class OrderItemsEditStale(Exception):
    """A line edit references a variant the live order no longer holds at that index -- the dialog's
    view is stale (the order changed underneath) or the payload was replayed (-> 409). The admin
    must reload the dialog and re-apply against the current order."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


# A client-side ``SizeEditError`` reason that is actually a user-correctable condition (not an
# internal fault) -> a clear 422 message. Anything not here stays a generic 502 in the router.
_INVALID_EDIT_MESSAGES: dict[str, str] = {
    "discount_exceeds_line": (
        "The new total is too low to set with a single-line discount. Reduce a line's quantity or "
        "remove an item first. Nothing was changed."
    ),
    "total_mismatch": (
        "That exact total could not be set -- tax or shipping shifts it. Nothing was changed."
    ),
    "total_unknown": (
        "Shopify did not return a running total, so the new total could not be set or verified. "
        "Nothing was changed."
    ),
    "currency_mismatch": (
        "The target total's currency does not match the order. Nothing was changed."
    ),
    "no_discount_target": (
        "There is no remaining item to discount, so the total cannot be lowered this way. "
        "Nothing was changed."
    ),
    "ambiguous_line": (
        "Two lines on this order use the same product variant, so this edit is ambiguous. "
        "Edit the items in Shopify instead. Nothing was changed."
    ),
}


@dataclass(frozen=True)
class OrderItemsEditOutcome:
    """Result of an applied (or no-op) edit. ``changed`` is False for a true no-op (no Shopify
    call). ``confirmed`` is True when Shopify was re-read and the mirror refreshed (``order`` is
    then Shopify's truth); False when the commit succeeded but the read-back failed (the edit
    stands; the panel must reload). ``old_total`` drives the before summary; ``new_total`` is the
    confirmed post-edit total, or ``None`` when the read-back failed (unknown -- never a guess)."""

    order: Order
    changed: bool
    confirmed: bool
    old_total: Money | None
    new_total: Money | None


REFUSAL_MESSAGES: dict[str, str] = {
    "cancelled": "This order is cancelled; its items can no longer be edited.",
    "dispatched": "This order is already dispatched; its items can no longer be edited.",
}


def items_refusal(order: Order) -> str | None:
    """The reason an items edit would be refused, or ``None`` if it is currently editable."""
    if order.is_cancelled():
        return "cancelled"
    if order.is_dispatched():
        return "dispatched"
    return None


def parse_target_total(raw: str | None, currency: str) -> Money | None:
    """Parse the admin's target-total string into a ``Money``, or ``None`` when not supplied.

    Rejects (``OrderItemsEditInvalid``) anything that is not a finite, non-negative decimal with at
    most two fractional digits and within ``_MAX_AMOUNT`` -- so NaN/Infinity, a negative, an
    over-precise or oversized amount, or junk never reaches a Shopify money field."""
    if raw is None:
        return None
    text = raw.strip()
    if not text:
        return None
    try:
        value = Decimal(text)
    except (InvalidOperation, ValueError) as exc:
        raise OrderItemsEditInvalid("Enter a valid amount.") from exc
    if not value.is_finite():
        raise OrderItemsEditInvalid("Enter a valid amount.")
    if value < 0:
        raise OrderItemsEditInvalid("The amount cannot be negative.")
    if value > _MAX_AMOUNT:
        raise OrderItemsEditInvalid("That amount is too large.")
    # value is finite (checked above), so its exponent is an int; narrow for mypy before negating.
    exponent = value.as_tuple().exponent
    if isinstance(exponent, int) and -exponent > 2:
        raise OrderItemsEditInvalid("The amount can have at most two decimal places.")
    return Money(amount=str(value.quantize(Decimal("0.01"))), currency=currency)


def variant_label(variant: ProductVariantInfo) -> str:
    """A human label for the swap picker: the variant title, or its option values joined."""
    if variant.title:
        return variant.title
    return " / ".join(value for _, value in variant.selected_options) or variant.gid


def _variant_in(variants: list[ProductVariantInfo], gid: str) -> bool:
    return any(v.gid == gid for v in variants)


async def _variants_by_product(
    c: Container, product_gids: list[str]
) -> dict[str, list[ProductVariantInfo]]:
    """Live variants for each DISTINCT product gid, fetched concurrently. A ``ShopifyError`` on any
    fetch propagates (clean 5xx upstream) -- a half-read catalog must never validate an edit."""
    distinct = list(dict.fromkeys(product_gids))
    results = await asyncio.gather(*(c.shopify.get_product_variants(gid) for gid in distinct))
    return dict(zip(distinct, results, strict=True))


def line_dict(index: int, line: LineItem, variants: list[ProductVariantInfo]) -> dict[str, object]:
    """The dialog shape for one editable line: current variant + quantity + the swap options."""
    return {
        "index": index,
        "title": line.title,
        "variant_title": line.variant_title,
        "variant_id": line.variant_gid,
        "quantity": line.live_quantity,
        "price_amount": line.price.amount if line.price else None,
        "price_currency": line.price.currency if line.price else None,
        "product_id": line.product_gid,
        "variants": [
            {
                "variant_id": v.gid,
                "label": variant_label(v),
                "price": v.price,
                "available": v.available_for_sale,
            }
            for v in variants
        ],
    }


async def build_product_search(
    c: Container, query: str, limit: int = 8
) -> dict[str, object]:
    """Catalog search for the "Add product" picker: each matching active product with its sellable
    variants inline (so the admin can pick a variant in one step). Reuses
    ``ShopifyClient.search_products`` (query always AND-ed with ``status:active``, input sanitised
    there) then one ``get_product_variants`` per hit, concurrently. ``None`` from search_products
    (no searchable term) or an empty catalog match both yield an empty ``products`` list. A
    ``ShopifyError`` propagates (clean 5xx upstream)."""
    products = await c.shopify.search_products(query, limit)
    if not products:
        return {"products": []}
    variants = await asyncio.gather(
        *(c.shopify.get_product_variants(p.gid) for p in products)
    )
    return {
        "products": [
            {
                "product_id": p.gid,
                "title": p.title,
                "variants": [
                    {
                        "variant_id": v.gid,
                        "label": variant_label(v),
                        "price": v.price,
                        "available": v.available_for_sale,
                    }
                    for v in product_variants
                ],
            }
            for p, product_variants in zip(products, variants, strict=True)
        ]
    }


async def build_order_items_dialog(c: Container, auth: AuthorizedOrder) -> dict[str, object]:
    """Read-only dialog data: each live line with its product's variants (for the swap picker), the
    live total (pre-fill for "New total"), and whether the order is editable. One live order read
    already happened (ownership check); this makes one ``get_product_variants`` per distinct product
    on the order, concurrently. A ``ShopifyError`` on a variants read propagates (clean 5xx)."""
    order = auth.order
    lines = live_lines(order)
    product_gids = [line.product_gid for line in lines if line.product_gid is not None]
    variants_by_product = await _variants_by_product(c, product_gids)
    return {
        "order_name": order.name,
        "editable": items_refusal(order) is None,
        "total_amount": order.total.amount if order.total else None,
        "total_currency": order.total.currency if order.total else None,
        "lines": [
            line_dict(
                i,
                line,
                variants_by_product.get(line.product_gid, []) if line.product_gid else [],
            )
            for i, line in enumerate(lines, 1)
        ],
    }


def _build_line_edits(
    lines: list[LineItem],
    requests: list[LineEditRequest],
    variants_by_product: dict[str, list[ProductVariantInfo]],
) -> list[LineEdit]:
    """Validate and build the existing-line edits, dropping ones that change nothing.

    Raises ``OrderItemsEditInvalid`` on an unknown line, a line with no variant, a swap to a variant
    that is not on the line's product, a swap-and-remove (quantity 0), a duplicate target line, or
    two edits that would resolve to the same variant (the atomic session could not tell them
    apart)."""
    seen_indexes: set[int] = set()
    edits: list[LineEdit] = []
    seen_variants: set[str] = set()
    for req in requests:
        if not 1 <= req.line_index <= len(lines):
            raise OrderItemsEditInvalid("Choose a valid line to edit.")
        if req.line_index in seen_indexes:
            raise OrderItemsEditInvalid("The same line was edited twice.")
        seen_indexes.add(req.line_index)
        line = lines[req.line_index - 1]
        if line.variant_gid is None:
            raise OrderItemsEditInvalid("This line has no variant and cannot be edited.")
        # Staleness / replay guard (fix C): the dialog echoes back the variant it SAW on this line.
        # If the live order no longer holds that variant at this index, the dialog's view is stale
        # (or the payload was replayed after the order changed) -- refuse rather than silently edit
        # whatever line now sits at that index.
        if req.expected_variant_id is not None and req.expected_variant_id != line.variant_gid:
            raise OrderItemsEditStale(
                "This order changed since the dialog was opened. Reload and try again."
            )
        swap = req.new_variant_id is not None and req.new_variant_id != line.variant_gid
        if swap:
            if req.quantity == 0:
                raise OrderItemsEditInvalid("Remove the line instead of swapping it to nothing.")
            product_variants = variants_by_product.get(line.product_gid or "", [])
            if req.new_variant_id is None or not _variant_in(
                product_variants, req.new_variant_id
            ):
                raise OrderItemsEditInvalid("That variant is not available for this product.")
        changed = swap or req.quantity != line.live_quantity
        if not changed:
            continue
        # A line edit that actually CHANGES a line MUST carry the variant the dialog showed, so the
        # staleness guard above has something to check (item 4). A no-op edit is already dropped.
        if req.expected_variant_id is None:
            raise OrderItemsEditInvalid(
                "A line change must include the variant it was shown with. "
                "Reload the dialog and try again."
            )
        if line.variant_gid in seen_variants:
            raise OrderItemsEditInvalid(
                "Two lines share the same variant and cannot both be edited here."
            )
        seen_variants.add(line.variant_gid)
        edits.append(
            LineEdit(
                variant_gid=line.variant_gid,
                new_variant_gid=req.new_variant_id if swap else None,
                quantity=req.quantity,
            )
        )
    return edits


def _build_additions(
    requests: list[LineAddRequest],
    variants_by_product: dict[str, list[ProductVariantInfo]],
    active_products: set[str],
) -> list[LineAdd]:
    """Validate and build the product additions. Raises ``OrderItemsEditInvalid`` when a variant is
    not one of its stated product's live variants, or when the product is not ACTIVE (a
    draft/archived product must never be added, even via a stale/forged payload -- fix C)."""
    additions: list[LineAdd] = []
    for req in requests:
        if req.product_id not in active_products:
            raise OrderItemsEditInvalid(
                "That product cannot be added (it is a draft or archived product)."
            )
        product_variants = variants_by_product.get(req.product_id, [])
        if not _variant_in(product_variants, req.variant_id):
            raise OrderItemsEditInvalid("That variant is not available for the chosen product.")
        additions.append(LineAdd(variant_gid=req.variant_id, quantity=req.quantity))
    return additions


async def apply_order_items_edit(
    c: Container, auth: AuthorizedOrder, req: OrderItemsEditRequest
) -> OrderItemsEditOutcome:
    """Validate everything, apply the whole edit atomically, then refresh the mirror.

    Raises (before any mutation) ``OrderItemsEditRefused`` (409) / ``OrderItemsEditInvalid`` (422).
    A true no-op (no changing line edit, no addition, no effective total change) returns a confirmed
    outcome on the live order with ``changed=False`` and no Shopify call. Otherwise the edit is
    applied by ``ShopifyClient.edit_order_items`` as one atomic begin->commit; any failure there
    propagates (a ``ShopifyError``/``SizeEditError`` with nothing committed). After a successful
    commit the order is re-read and the mirror refreshed -- if THAT read/mirror write fails the edit
    still stands, so the outcome is ``confirmed=False`` (not an error)."""
    order = auth.order
    reason = items_refusal(order)
    if reason is not None:
        raise OrderItemsEditRefused(reason)

    currency = order.total.currency if order.total else "INR"
    target = parse_target_total(req.target_total, currency)

    lines = live_lines(order)
    # Collect the products we must read live to validate swaps + additions (not the whole order).
    product_gids: list[str] = []
    for edit_req in req.line_edits:
        if 1 <= edit_req.line_index <= len(lines):
            line = lines[edit_req.line_index - 1]
            if (
                edit_req.new_variant_id is not None
                and edit_req.new_variant_id != line.variant_gid
                and line.product_gid is not None
            ):
                product_gids.append(line.product_gid)
    product_gids.extend(add_req.product_id for add_req in req.additions)
    variants_by_product = await _variants_by_product(c, product_gids) if product_gids else {}
    # Only ADD requests must reference an ACTIVE product; fetch each addition product's status live.
    active_products = await _active_addition_products(c, req.additions)

    line_edits = _build_line_edits(lines, req.line_edits, variants_by_product)
    additions = _build_additions(req.additions, variants_by_product, active_products)

    # Decide whether to keep an equal target. With NO item changes, a target equal to the current
    # live total is a no-op (the pre-fill posted back unchanged) EVEN WITH keep_total -- there is
    # nothing to hold, so keep_total alone never opens a Shopify session (item 6). An equal target
    # WITH item changes is always honoured so the total is HELD after a pricier swap/add (fix E);
    # a DIFFERENT target with no item changes is still a real total change and is kept.
    if (
        target is not None
        and order.total is not None
        and not line_edits
        and not additions
    ):
        try:
            if Decimal(target.amount) == Decimal(order.total.amount):
                target = None
        except InvalidOperation:  # order.total.amount is Shopify-sourced; never trust it blindly
            pass

    if not line_edits and not additions and target is None:
        return OrderItemsEditOutcome(
            order=order,
            changed=False,
            confirmed=True,
            old_total=order.total,
            new_total=order.total,
        )

    try:
        await c.shopify.edit_order_items(
            auth, line_edits=line_edits, additions=additions, target_total=target
        )
    except SizeEditError as exc:
        # A user-correctable self-check inside the atomic session (nothing committed): surface it as
        # a clear 422. An internal/unknown reason re-raises and the router maps it to a generic 502.
        message = _INVALID_EDIT_MESSAGES.get(exc.reason)
        if message is not None:
            # Append the error's detail (e.g. the staged vs target amounts for total_mismatch).
            if exc.detail:
                message = f"{message} {exc.detail}"
            raise OrderItemsEditInvalid(message) from exc
        raise

    # Post-commit: reuse the shared mirror refresh (like Dispatch / Cancel / Mark-as-paid). The edit
    # is already committed atomically, so a read-back/mirror failure degrades to confirmed=False --
    # the new total is then UNKNOWN (None), never a misleading guess (fix D).
    old_total = order.total
    refresh = await refresh_order_mirror(c, order)
    if refresh.confirmed:
        return OrderItemsEditOutcome(refresh.order, True, True, old_total, refresh.order.total)
    return OrderItemsEditOutcome(refresh.order, True, False, old_total, None)


async def _active_addition_products(c: Container, additions: list[LineAddRequest]) -> set[str]:
    """The set of DISTINCT addition product gids whose live Shopify status is ACTIVE. A
    draft/archived (or missing) product is absent, so ``_build_additions`` refuses it. A
    ``ShopifyError`` on any status read propagates (clean 5xx) -- a half-read status must never let
    a draft product slip through."""
    distinct = list(dict.fromkeys(a.product_id for a in additions))
    if not distinct:
        return set()
    statuses = await asyncio.gather(*(c.shopify.get_product_status(gid) for gid in distinct))
    return {gid for gid, status in zip(distinct, statuses, strict=True) if status == "ACTIVE"}
