"""Deterministic pre-dispatch size-change eligibility.

A pure function of (live Order, line, requested size, live variants, prior-edit flag); the LLM only
supplies the requested size and never decides eligibility. No I/O, no framework or store imports --
only ``app.shopify.models`` value types.

The Thetavas catalog does not track stock in Shopify (owner decision 2026-12-12), so the only
availability gate on a target variant is ``available_for_sale``; a target must also match the old
variant on every option except the size option (a Black / L line asked for "M" becomes Black / M,
never Red / M). Customer size words are normalised to the catalog's spelling before comparing.
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Literal

from app.shopify.models import LineItem, Order, ProductVariantInfo

SIZE_CHANGED_TAG = "size-changed"
SIZE_CHANGE_ACTION = "size_change_requested"

# Fulfillment states in which an order's line items are still editable (Shopify only allows editing
# unfulfilled line items). Matches the set the cancel flow treats as "not yet dispatched".
_EDITABLE_FULFILLMENT = frozenset({"", "UNFULFILLED"})

# Option names (already casefolded) that denote the size option: English plus the Hindi/Gujarati
# spellings. A product whose variants carry none of these but have exactly one option treats that
# single option as the size.
SIZE_OPTION_NAMES = frozenset({"size", "sizes", "साइज़", "साइज", "સાઇઝ"})

# Word spellings of sizes, keyed by the casefolded form with spaces and hyphens stripped.
_WORD_ALIASES = {
    "extrasmall": "XS",
    "small": "S",
    "medium": "M",
    "large": "L",
    "extralarge": "XL",
    "doubleextralarge": "2XL",
    "tripleextralarge": "3XL",
}

SizeChangeReason = Literal[
    "ok",
    "cancelled",
    "dispatched",
    "already_changed",
    "line_unknown",
    "no_size_option",
    "same_size",
    "size_unavailable",
    "price_differs",
]
Disposition = Literal["offer", "case", "too_late", "cancelled", "same_size"]

_DISPOSITIONS: dict[SizeChangeReason, Disposition] = {
    "ok": "offer",
    "cancelled": "cancelled",
    "dispatched": "too_late",
    "same_size": "same_size",
}

_PAYLOAD_PREFIX = "order:size:confirm:"
# The Keep button id prefix for a size-change offer (no mutation, just acknowledges). Defined once
# here so the offer builder (size_change_flow) and the tap parser (order_actions) share it.
_KEEP_PREFIX = "order:size:keep:"
# WhatsApp interactive button reply ids are capped at 256 characters.
_MAX_PAYLOAD_LEN = 256


@dataclass(frozen=True)
class SizeChangeFacts:
    """What the exchange agent reports (facts only): which order/line and the requested size."""

    order_gid: str
    line: int | None  # 1-based position among the order's live lines, or None if not stated
    size: str  # requested size, stripped


@dataclass(frozen=True)
class SizeChangeDecision:
    reason: SizeChangeReason
    old_size: str | None = None
    target: ProductVariantInfo | None = None

    @property
    def ok(self) -> bool:
        return self.reason == "ok"


@dataclass(frozen=True)
class SizePayload:
    order_gid: str
    line_gid: str
    old_variant_gid: str
    new_variant_gid: str


def normalize_size(raw: str) -> str:
    """Canonicalise a size so customer spellings match the catalog's (XXL -> 2XL, "extra large"
    -> XL, "small" -> S). Non-sizes ("32", "free size") come back casefolded but otherwise
    unchanged. Applied to BOTH the requested size and every variant size before comparing."""
    stripped = raw.strip()
    key = stripped.casefold().replace(" ", "").replace("-", "")
    aliased = _WORD_ALIASES.get(key)
    if aliased is not None:
        return aliased
    run = re.fullmatch(r"(x{2,})(l|s)", key)
    if run is not None:
        return f"{len(run.group(1))}X{run.group(2).upper()}"
    numeric = re.fullmatch(r"(\d+)(xl|xs)", key)
    if numeric is not None:
        return f"{numeric.group(1)}{numeric.group(2).upper()}"
    if key in {"s", "m", "l", "xl", "xs"}:
        return key.upper()
    return stripped.casefold()


def _clean(value: str) -> str:
    return value.casefold().strip()


def _size_entry(variant: ProductVariantInfo) -> tuple[str, str] | None:
    options = variant.selected_options
    for name, value in options:
        if _clean(name) in SIZE_OPTION_NAMES:
            return (name, value)
    if len(options) == 1:
        return options[0]
    return None


def size_of_variant(variant: ProductVariantInfo) -> str | None:
    entry = _size_entry(variant)
    return entry[1] if entry is not None else None


def other_option_values(variant: ProductVariantInfo) -> tuple[str, ...]:
    """The variant's option values EXCEPT the size option, in original case (e.g. the colour),
    so the offer text can name what stays fixed (a Black / L line becomes "Kurta (Black)")."""
    entry = _size_entry(variant)
    size_name = _clean(entry[0]) if entry is not None else None
    return tuple(value for name, value in variant.selected_options if _clean(name) != size_name)


def variant_in_stock(variant: ProductVariantInfo) -> bool:
    """The only availability gate: the merchant has not disabled this variant."""
    return variant.available_for_sale


def non_size_options(variant: ProductVariantInfo) -> frozenset[tuple[str, str]]:
    """The variant's (option name, value) pairs EXCEPT the size option, all casefolded.

    Two variants with the same return value differ only in size -- i.e. they are the same product
    in the same colour. Public so the admin manual-exchange flow (``app/admin/exchange_start.py``)
    can scope its size dropdown to the ordered variant's colour with the same rule, rather than
    re-deriving which option is the size."""
    entry = _size_entry(variant)
    size_name = _clean(entry[0]) if entry is not None else None
    return frozenset(
        (_clean(name), _clean(value))
        for name, value in variant.selected_options
        if _clean(name) != size_name
    )


def live_lines(order: Order) -> list[LineItem]:
    """The order's line items STILL on the order (live quantity >= 1), original order preserved.

    Gates on ``live_quantity`` (Shopify ``currentQuantity``), not ``quantity``: a line removed by a
    committed size edit keeps its original quantity but drops to currentQuantity 0, and must not be
    offered or numbered again.
    """
    return [line for line in order.line_items if line.live_quantity >= 1]


def decide_size_change(
    order: Order,
    line: LineItem,
    requested_size: str,
    variants: Sequence[ProductVariantInfo],
    prior_edit: bool,
) -> SizeChangeDecision:
    if order.cancelled_at is not None:
        return SizeChangeDecision("cancelled")
    if (order.fulfillment_status or "").upper() not in _EDITABLE_FULFILLMENT:
        return SizeChangeDecision("dispatched")
    if prior_edit or any(_clean(tag) == SIZE_CHANGED_TAG for tag in order.tags):
        return SizeChangeDecision("already_changed")
    if line.live_quantity < 1 or line.variant_gid is None:
        return SizeChangeDecision("line_unknown")

    old = next((v for v in variants if v.gid == line.variant_gid), None)
    if old is None:
        return SizeChangeDecision("no_size_option")
    old_size = size_of_variant(old)
    if old_size is None:
        return SizeChangeDecision("no_size_option")

    wanted = normalize_size(requested_size)
    if wanted == normalize_size(old_size):
        return SizeChangeDecision("same_size", old_size=old_size)

    old_other = non_size_options(old)
    target: ProductVariantInfo | None = None
    for candidate in variants:
        if candidate.gid == old.gid:
            continue
        candidate_size = size_of_variant(candidate)
        if candidate_size is None or normalize_size(candidate_size) != wanted:
            continue
        if non_size_options(candidate) != old_other:
            continue
        if not variant_in_stock(candidate):
            continue
        target = candidate
        break
    if target is None:
        return SizeChangeDecision("size_unavailable", old_size=old_size)

    if line.price is None:
        return SizeChangeDecision("price_differs", old_size=old_size, target=target)
    try:
        same_price = Decimal(line.price.amount) == Decimal(target.price)
    except InvalidOperation:
        return SizeChangeDecision("price_differs", old_size=old_size, target=target)
    if not same_price:
        return SizeChangeDecision("price_differs", old_size=old_size, target=target)

    return SizeChangeDecision("ok", old_size=old_size, target=target)


def disposition_for(reason: SizeChangeReason) -> Disposition:
    return _DISPOSITIONS.get(reason, "case")


def encode_size_payload(
    order_gid: str, line_gid: str, old_variant_gid: str, new_variant_gid: str
) -> str:
    """Pack the four identifying gids into a WhatsApp button id. Raises ``ValueError`` if a gid
    contains the reserved ``|`` separator or the result exceeds the 256-char button-id limit."""
    parts = (order_gid, line_gid, old_variant_gid, new_variant_gid)
    if any("|" in part for part in parts):
        raise ValueError("size payload component contains the reserved '|' separator")
    payload = _PAYLOAD_PREFIX + "|".join(parts)
    if len(payload) > _MAX_PAYLOAD_LEN:
        raise ValueError(f"size payload exceeds {_MAX_PAYLOAD_LEN} chars")
    return payload


def decode_size_payload(payload: str) -> SizePayload | None:
    if not payload.startswith(_PAYLOAD_PREFIX) or len(payload) > _MAX_PAYLOAD_LEN:
        return None
    parts = payload[len(_PAYLOAD_PREFIX) :].split("|")
    if len(parts) != 4 or not all(part.startswith("gid://") for part in parts):
        return None
    return SizePayload(parts[0], parts[1], parts[2], parts[3])


def encode_keep_payload(order_gid: str) -> str:
    """The Keep button id for a size-change offer (no mutation, just acknowledges keeping it)."""
    return f"{_KEEP_PREFIX}{order_gid}"


def decode_keep_payload(payload: str) -> str | None:
    """The order gid from a Keep button id, or None if it is not a well-formed Keep payload."""
    if not payload.startswith(_KEEP_PREFIX):
        return None
    gid = payload[len(_KEEP_PREFIX) :]
    return gid if gid.startswith("gid://") else None
