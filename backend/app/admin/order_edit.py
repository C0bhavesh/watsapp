"""Deterministic admin edit of an order's shipping address + free tags (sub-project A).

Admin-only, no LLM, no automatic trigger. The HTTP wiring lives in ``admin/router.py``; this
module holds the request model, the bot-managed ("system") tag set, the pure merge/validation
helpers, and the single orchestration entry point ``apply_order_details``.

Design notes:
- The address write reuses ``core/address_rules`` (merge + ``validate_address`` + the India
  state -> ``provinceCode`` map) and ``ShopifyClient.update_shipping_address`` (``orderUpdate``
  replaces the WHOLE shipping object, so the merge starts from the LIVE address and overlays only
  the edited fields -- untouched fields such as phone/company/country are preserved verbatim).
- An address field is treated as edited ONLY when the submitted value differs from the LIVE one
  (whitespace-normalised). A field posted back unchanged -- e.g. the prefilled Name, or an odd
  legacy State the admin never touched -- is left exactly as Shopify holds it: it is neither
  re-split, re-mapped, nor re-validated, so it can never block or corrupt an unrelated edit.
- Name edits write the shipping address ``firstName``/``lastName``: the value is split on the
  FIRST space (everything before -> first name, everything after -> last name; a single word ->
  first name only, last name cleared). An unchanged Name keeps the live first/last verbatim
  (so a multi-word first name is never re-split into first + last).
- System tags (address-confirmed/updated/failed, the pincode flags, size-changed, cod, and the
  config-driven pending/confirmed/cancelled/cancel_requested tags) drive bot state, so they can
  neither be added nor removed through this surface. They are checked case-insensitively. Free
  tags are de-duplicated (case-insensitively), may not contain a comma (Shopify's tag delimiter),
  and the same tag may not be both added and removed.
- All validation runs BEFORE any Shopify mutation; the local mirror is refreshed from a fresh
  Shopify read only AFTER the write(s) confirm. Pincode-* tags are NOT re-synced here after an
  address write -- the hourly pincode sweep (``jobs/pincode_warnings.py``) re-flags them (owner
  decision 2026-12-22), so this surface never re-runs the pincode check.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from typing import Annotated

from pydantic import BaseModel, Field, StringConstraints

from app.admin.controls import AdminControls
from app.core.address_rules import AddressChanges, merge_address, validate_address
from app.deps import Container
from app.shopify.errors import ShopifyError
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

# conversations.id is a bigserial (bigint); bound thread_id to a positive signed-64-bit range so a
# junk/overflowing id is a clean 422 at the edge, never a downstream 500 on the lookup.
_MAX_THREAD_ID = 2**63 - 1

# A single Shopify mutation, deferred so the orchestrator can run them in order and track which
# ones committed (used to tell a partial write apart from "nothing changed").
_Mutation = Callable[[], Awaitable[None]]


class OrderDetailsRequest(BaseModel):
    """One admin save of the Order Details panel. Any address field left ``None`` is unchanged;
    ``add_tags``/``remove_tags`` default empty. The panel saves Customer Details and Tags as two
    separate requests, but a single request may legitimately carry either or both."""

    thread_id: int = Field(ge=1, le=_MAX_THREAD_ID)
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


class TagEditInvalid(Exception):
    """A tag add/remove request was malformed -- a comma in a tag, or the same tag both added
    and removed (-> 422). Distinct from ``SystemTagForbidden`` (a locked bot tag)."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class OrderEditPartiallyApplied(Exception):
    """At least one mutation succeeded and a LATER one failed, so the edit is half-written to
    Shopify. Raised only after the first success -- a failure on the very first mutation
    propagates as the underlying ``ShopifyError`` (nothing was written). ``applied`` lists the
    mutations that committed; ``failed`` names the one that did not."""

    def __init__(self, applied: list[str], failed: str, cause: ShopifyError) -> None:
        super().__init__("order edit partially applied")
        self.applied = applied
        self.failed = failed
        self.cause = cause


@dataclass(frozen=True)
class OrderDetailsOutcome:
    """Result of a fully-applied edit. ``confirmed`` is True when Shopify was successfully
    re-read and the mirror refreshed (``order`` is then Shopify's truth); False when every
    mutation committed but the read-back/mirror refresh failed (``order`` is the pre-write
    snapshot and the panel must reload to confirm the new values)."""

    order: Order
    applied: list[str]
    confirmed: bool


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


def _norm(value: str | None) -> str:
    """Whitespace-collapsed strip, used to decide whether a submitted value differs from the live
    one. Matches ``address_rules._clean`` so "no change" means the same thing on both sides."""
    return " ".join((value or "").split()).strip()


def _live_name(current: ShippingAddress) -> str:
    return _norm(" ".join(p for p in (current.first_name, current.last_name) if p))


def build_merged_address(
    current: ShippingAddress, req: OrderDetailsRequest
) -> tuple[ShippingAddress, set[str]]:
    """Overlay the CHANGED fields on the LIVE address and return it with the set of edited keys.

    A submitted field equal (whitespace-normalised) to the live value is treated as untouched:
    it is not added to ``changes`` (so State is not re-mapped and keeps its live ``provinceCode``)
    and not added to ``edited`` (so it is not re-validated). The panel prefills every field and
    may post them all back, so this is what keeps an address-only edit from re-splitting an
    unchanged multi-word Name or choking on an odd legacy State the admin never touched."""
    edited: set[str] = set()
    changes = AddressChanges()
    if req.address1 is not None and _norm(req.address1) != _norm(current.address1):
        changes = replace(changes, address1=req.address1)
        edited.add("address1")
    if req.address2 is not None and _norm(req.address2) != _norm(current.address2):
        changes = replace(changes, address2=req.address2)
        edited.add("address2")
    if req.city is not None and _norm(req.city) != _norm(current.city):
        changes = replace(changes, city=req.city)
        edited.add("city")
    if req.state is not None and _norm(req.state) != _norm(current.province):
        changes = replace(changes, state=req.state)
        edited.add("state")
    if req.pincode is not None and _norm(req.pincode) != _norm(current.zip):
        changes = replace(changes, pincode=req.pincode)
        edited.add("pincode")
    # merge_address leaves the phone untouched when changes.phone is None and the current phone is
    # non-blank (we never edit the phone here); it maps state -> provinceCode via INDIA_STATE_CODES.
    merged = merge_address(current, changes)
    if req.name is not None and _norm(req.name) != _live_name(current):
        first, last = split_name(req.name)
        merged = replace(merged, first_name=first, last_name=last)
        edited.add("name")
    return merged, edited


def validate_edit(merged: ShippingAddress, edited: set[str]) -> dict[str, str]:
    """Field-level errors for the merged address, limited to the fields the admin ACTUALLY edited.

    ``orderUpdate`` replaces the whole shipping object, so the merged result must be coherent;
    ``validate_address`` also checks the phone, but phone is not editable in this surface, so that
    problem is dropped (a pre-existing bad phone must not block a city/state edit). An unchanged
    field is never reported either -- a legacy order with an odd State or a blank line must stay
    editable in its other fields (finding: unrelated edits must not be blocked by stale data)."""
    problems = validate_address(merged)
    return {p: _FIELD_MESSAGES[p] for p in problems if p in _REPORTABLE and p in edited}


def _dedupe_tags(tags: list[str]) -> list[str]:
    """Strip, drop blanks, and de-duplicate case-insensitively, preserving first-seen order."""
    seen: set[str] = set()
    out: list[str] = []
    for tag in tags:
        cleaned = tag.strip()
        if not cleaned:
            continue
        key = cleaned.casefold()
        if key not in seen:
            seen.add(key)
            out.append(cleaned)
    return out


def clean_tag_edits(
    add_tags: list[str], remove_tags: list[str]
) -> tuple[list[str], list[str]]:
    """De-duplicate and validate the free-tag add/remove lists (shape only; the bot-managed lock
    is checked separately). Raises ``TagEditInvalid`` on a comma (Shopify's tag delimiter, which
    would silently split one tag into several) or when a tag is both added and removed."""
    adds = _dedupe_tags(add_tags)
    removes = _dedupe_tags(remove_tags)
    if any("," in tag for tag in (*adds, *removes)):
        raise TagEditInvalid("A tag cannot contain a comma.")
    overlap = {t.casefold() for t in adds} & {t.casefold() for t in removes}
    if overlap:
        raise TagEditInvalid("A tag cannot be both added and removed in the same save.")
    return adds, removes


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
) -> OrderDetailsOutcome:
    """Validate everything, then mutate Shopify, then refresh the mirror from Shopify's truth.

    Raises (before any mutation) ``OrderEditRefused``/``OrderEditInvalid``/``SystemTagForbidden``/
    ``TagEditInvalid``. During the writes: a failure on the FIRST mutation propagates as the
    underlying ``ShopifyError`` (nothing committed); a failure on a LATER one raises
    ``OrderEditPartiallyApplied`` (some writes committed, caller must surface the partial state).
    After every mutation commits, the order is re-read and the mirror refreshed -- if THAT read or
    the mirror write fails, the writes still stand, so the outcome is ``confirmed=False`` (not an
    error) and the caller tells the admin to reload. A no-op (no field actually changed, no tags)
    is a confirmed success on the live order."""
    order = auth.order

    # ---- validate (no mutation yet) ----
    merged: ShippingAddress | None = None
    if req.has_address_edit():
        reason = address_refusal(order)
        if reason is not None:
            raise OrderEditRefused(reason)
        if order.shipping_address is None:  # guaranteed by address_refusal; explicit for safety
            raise OrderEditRefused("no_shipping_address")
        candidate, edited = build_merged_address(order.shipping_address, req)
        if edited:
            errors = validate_edit(candidate, edited)
            if errors:
                raise OrderEditInvalid(errors)
            merged = candidate  # only write when a field actually changed

    adds, removes = clean_tag_edits(req.add_tags, req.remove_tags)
    locked = system_tags(controls)
    forbidden = sorted({t for t in (*adds, *removes) if is_system_tag(t, locked)})
    if forbidden:
        raise SystemTagForbidden(forbidden)

    # ---- mutate Shopify, tracking what committed so a partial failure is never mis-reported as
    #      "nothing changed" (the first failure, with nothing yet committed, still propagates). ----
    applied: list[str] = []
    operations: list[tuple[str, _Mutation]] = []
    if merged is not None:
        address = merged
        operations.append(("address", lambda: c.shopify.update_shipping_address(auth, address)))
    if adds:
        add_label = f"added tags ({', '.join(adds)})"
        operations.append((add_label, lambda: c.shopify.add_tags(auth, adds)))
    if removes:
        label = f"removed tags ({', '.join(removes)})"
        operations.append((label, lambda: c.shopify.remove_tags(auth, removes)))

    # A true no-op (no address field actually changed, no tag add/remove): there is nothing to
    # write, so skip the Shopify read-back + mirror upsert entirely and confirm on the live order
    # the panel already holds. The response shape is identical to a confirmed write.
    if not operations:
        return OrderDetailsOutcome(order=order, applied=[], confirmed=True)

    for op_label, run in operations:
        try:
            await run()
        except ShopifyError as exc:
            if applied:
                raise OrderEditPartiallyApplied(applied, op_label, exc) from exc
            raise
        applied.append(op_label)

    # ---- refresh the local mirror so the panel re-renders Shopify's truth. A failure HERE means
    #      the writes already stand, so we degrade to confirmed=False, not an error. ----
    try:
        fresh = await c.shopify.get_order(order.gid)
    except ShopifyError:
        return OrderDetailsOutcome(order=order, applied=applied, confirmed=False)
    if fresh is None:
        return OrderDetailsOutcome(order=order, applied=applied, confirmed=False)
    try:
        await c.ingest.upsert_order_mirror(fresh)
    except ShopifyError:
        return OrderDetailsOutcome(order=fresh, applied=applied, confirmed=False)
    return OrderDetailsOutcome(order=fresh, applied=applied, confirmed=True)
