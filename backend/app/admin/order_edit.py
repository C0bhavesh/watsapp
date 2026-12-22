"""Deterministic admin edit of an order's shipping address + free tags (sub-project A).

Admin-only, no LLM, no automatic trigger. The HTTP wiring lives in ``admin/router.py``; this
module holds the request model, the bot-managed ("system") tag set, the pure merge/validation
helpers, and the single orchestration entry point ``apply_order_details``.

Design notes:
- The address write reuses ``core/address_rules`` (merge + ``validate_address`` + the India
  state -> ``provinceCode`` map) and ``ShopifyClient.update_shipping_address`` (``orderUpdate``
  replaces the WHOLE shipping object, so the merge starts from the LIVE address and overlays only
  the edited fields -- untouched fields such as phone/company/country are preserved verbatim).
- Name edits write the shipping address ``firstName``/``lastName``: the value is split on the
  FIRST space (everything before -> first name, everything after -> last name; a single word ->
  first name only, last name cleared).
- System tags (address-confirmed/updated/failed, the pincode flags, size-changed, cod, and the
  config-driven pending/confirmed/cancelled/cancel_requested tags) drive bot state, so they can
  neither be added nor removed through this surface. They are checked case-insensitively.
- All validation runs BEFORE any Shopify mutation; the local mirror is refreshed from a fresh
  Shopify read only AFTER the write(s) confirm.
"""

from dataclasses import replace
from typing import Annotated

from pydantic import BaseModel, Field, StringConstraints

from app.admin.controls import AdminControls
from app.core.address_rules import AddressChanges, merge_address, validate_address
from app.deps import Container
from app.shopify.models import AuthorizedOrder, Order, ShippingAddress

# Every bot-managed tag the bot itself reads or writes, besides the config-driven state tags
# (those come from AdminControls.tags and are added in ``system_tags``). All stored casefolded.
STATIC_SYSTEM_TAGS: frozenset[str] = frozenset(
    {
        "address-confirmed",
        "address-updated",
        "address-failed",
        "pincode-invalid",
        "pincode-mismatch",
        "pincode-unlisted",
        "pincode-review",
        "size-changed",
        "cod",
    }
)

# Field -> panel message for a 422. Only the editable address fields appear here; ``phone`` is NOT
# editable in this surface, so a pre-existing bad phone never blocks an address edit.
_FIELD_MESSAGES: dict[str, str] = {
    "address1": "Address line 1 is required.",
    "city": "City is required.",
    "state": "Enter a valid Indian state (could not map it to a state code).",
    "pincode": "Pincode must be a valid 6-digit Indian PIN code.",
}
_REPORTABLE = frozenset(_FIELD_MESSAGES)

# reason -> clear 409 message shown in the panel.
REFUSAL_MESSAGES: dict[str, str] = {
    "cancelled": "This order is cancelled; its address can no longer be changed.",
    "dispatched": "This order is already dispatched; its address can no longer be changed.",
    "no_shipping_address": "This order has no shipping address to edit.",
}

_Tag = Annotated[str, StringConstraints(max_length=64)]


class OrderDetailsRequest(BaseModel):
    """One admin save of the Order Details panel. Any address field left ``None`` is unchanged;
    ``add_tags``/``remove_tags`` default empty. The panel saves Customer Details and Tags as two
    separate requests, but a single request may legitimately carry either or both."""

    thread_id: int
    name: str | None = Field(default=None, max_length=200)
    address1: str | None = Field(default=None, max_length=255)
    address2: str | None = Field(default=None, max_length=255)
    city: str | None = Field(default=None, max_length=120)
    state: str | None = Field(default=None, max_length=120)
    pincode: str | None = Field(default=None, max_length=12)
    add_tags: list[_Tag] = Field(default_factory=list, max_length=20)
    remove_tags: list[_Tag] = Field(default_factory=list, max_length=20)

    def has_address_edit(self) -> bool:
        return any(
            v is not None
            for v in (self.name, self.address1, self.address2, self.city, self.state, self.pincode)
        )


class OrderEditRefused(Exception):
    """Address change refused on a cancelled/dispatched/address-less order (-> 409)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class OrderEditInvalid(Exception):
    """One or more edited address fields failed validation (-> 422 field_errors)."""

    def __init__(self, field_errors: dict[str, str]) -> None:
        super().__init__("invalid order details")
        self.field_errors = field_errors


class SystemTagForbidden(Exception):
    """An add/remove touched a locked bot-managed tag (-> 422)."""

    def __init__(self, tags: list[str]) -> None:
        super().__init__("system tags are locked")
        self.tags = tags


def system_tags(controls: AdminControls) -> frozenset[str]:
    """All locked tags, casefolded: the static bot tags plus the config-driven state tags."""
    dynamic: set[str] = set()
    tags = controls.tags
    for group in (tags.pending, tags.confirmed, tags.cancelled, tags.cancel_requested):
        for tag in group:
            cleaned = tag.strip().casefold()
            if cleaned:
                dynamic.add(cleaned)
    return STATIC_SYSTEM_TAGS | dynamic


def is_system_tag(tag: str, locked: frozenset[str]) -> bool:
    return tag.strip().casefold() in locked


def split_name(name: str) -> tuple[str | None, str | None]:
    """Split a full name on the FIRST space: ``(first, rest)``. A single word -> ``(word, None)``;
    blank -> ``(None, None)``."""
    cleaned = " ".join(name.split()).strip()
    if not cleaned:
        return None, None
    first, _, rest = cleaned.partition(" ")
    return first, (rest or None)


def build_merged_address(
    current: ShippingAddress, req: OrderDetailsRequest
) -> tuple[ShippingAddress, set[str]]:
    """Overlay the edited fields on the LIVE address and return it with the set of edited keys."""
    edited: set[str] = set()
    changes = AddressChanges()
    if req.address1 is not None:
        changes = replace(changes, address1=req.address1)
        edited.add("address1")
    if req.address2 is not None:
        changes = replace(changes, address2=req.address2)
        edited.add("address2")
    if req.city is not None:
        changes = replace(changes, city=req.city)
        edited.add("city")
    if req.state is not None:
        changes = replace(changes, state=req.state)
        edited.add("state")
    if req.pincode is not None:
        changes = replace(changes, pincode=req.pincode)
        edited.add("pincode")
    # merge_address leaves the phone untouched when changes.phone is None and the current phone is
    # non-blank (we never edit the phone here); it maps state -> provinceCode via INDIA_STATE_CODES.
    merged = merge_address(current, changes)
    if req.name is not None:
        first, last = split_name(req.name)
        merged = replace(merged, first_name=first, last_name=last)
        edited.add("name")
    return merged, edited


def validate_edit(merged: ShippingAddress) -> dict[str, str]:
    """Field-level errors for the merged address, limited to the editable address fields.

    ``orderUpdate`` replaces the whole shipping object, so the merged result must be coherent;
    ``validate_address`` also checks the phone, but phone is not editable in this surface, so that
    problem is dropped (a pre-existing bad phone must not block a city/state edit)."""
    problems = validate_address(merged)
    return {p: _FIELD_MESSAGES[p] for p in problems if p in _REPORTABLE}


def shipping_address_dict(order: Order) -> dict[str, object] | None:
    """The panel's prefill/echo shape for the order's shipping address (``None`` if absent)."""
    addr = order.shipping_address
    if addr is None:
        return None
    name = " ".join(p for p in (addr.first_name, addr.last_name) if p).strip()
    return {
        "name": name or None,
        "first_name": addr.first_name,
        "last_name": addr.last_name,
        "address1": addr.address1,
        "address2": addr.address2,
        "city": addr.city,
        "state": addr.province,
        "province_code": addr.province_code,
        "pincode": addr.zip,
        "phone": addr.phone,
    }


def address_refusal(order: Order) -> str | None:
    """The reason an address edit would be refused, or ``None`` if it is currently editable."""
    if order.is_cancelled():
        return "cancelled"
    if order.is_dispatched():
        return "dispatched"
    if order.shipping_address is None:
        return "no_shipping_address"
    return None


async def apply_order_details(
    c: Container, auth: AuthorizedOrder, controls: AdminControls, req: OrderDetailsRequest
) -> Order:
    """Validate everything, then mutate Shopify, then refresh the mirror from Shopify's truth.

    Raises ``OrderEditRefused``/``OrderEditInvalid``/``SystemTagForbidden`` (before any mutation)
    or propagates a ``ShopifyError`` (the write itself failed). Returns the fresh order read back
    after the write(s) confirmed (falls back to the pre-write order if the read-back is empty)."""
    order = auth.order

    # ---- validate (no mutation yet) ----
    merged: ShippingAddress | None = None
    if req.has_address_edit():
        reason = address_refusal(order)
        if reason is not None:
            raise OrderEditRefused(reason)
        assert order.shipping_address is not None  # guaranteed by address_refusal
        merged, _ = build_merged_address(order.shipping_address, req)
        errors = validate_edit(merged)
        if errors:
            raise OrderEditInvalid(errors)

    adds = [t.strip() for t in req.add_tags if t.strip()]
    removes = [t.strip() for t in req.remove_tags if t.strip()]
    locked = system_tags(controls)
    forbidden = sorted({t for t in (*adds, *removes) if is_system_tag(t, locked)})
    if forbidden:
        raise SystemTagForbidden(forbidden)

    # ---- mutate Shopify (errors propagate; nothing refreshed on failure) ----
    if merged is not None:
        await c.shopify.update_shipping_address(auth, merged)
    if adds:
        await c.shopify.add_tags(auth, adds)
    if removes:
        await c.shopify.remove_tags(auth, removes)

    # ---- refresh the local mirror so the panel re-renders Shopify's truth ----
    fresh = await c.shopify.get_order(order.gid)
    if fresh is not None:
        await c.ingest.upsert_order_mirror(fresh)
        return fresh
    return order
