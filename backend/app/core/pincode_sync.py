"""Check an order address against the directory and keep the Shopify tags and stored status in step.

Shared by the check sweep, the chat address commit and the pincode gate so all three agree.
The tag writes take an AuthorizedOrder (ADR-004): the sweep obtains one through resolve_by_gid.

An empty directory gives status ``unknown`` (no evidence): tags are left exactly as they are and
nothing is recorded, so the order is checked again once the directory is loaded. A well-formed
pincode missing from a loaded directory is checked against the states using its 3-digit prefix
(soft ``unlisted`` when the customer's state is among them, else hard ``invalid``).
"""

from collections.abc import Sequence
from datetime import datetime
from typing import TYPE_CHECKING, Protocol

from app.core.pincode_check import (
    PINCODE_TAGS,
    UNKNOWN,
    PincodeResult,
    check_pincode,
    is_hard,
    is_valid_pincode,
    name_key,
    tags_for,
)
from app.shopify.models import AuthorizedOrder, ShippingAddress

if TYPE_CHECKING:
    from app.store.base import IngestStore


class _TagShopify(Protocol):
    async def add_tags(self, auth: AuthorizedOrder, tags: Sequence[str]) -> None: ...
    async def remove_tags(self, auth: AuthorizedOrder, tags: Sequence[str]) -> None: ...


async def check_address(ingest: "IngestStore", address: ShippingAddress) -> PincodeResult:
    pincode = (address.zip or "").strip()
    rows = await ingest.pincode_rows(pincode) if is_valid_pincode(pincode) else []
    # Probed only when there are no rows, so a known pincode costs no extra query.
    if not rows and not await ingest.pincode_directory_loaded():
        return PincodeResult(UNKNOWN, None, None)
    if not rows:
        prefix_states = (
            await ingest.pincode_prefix_state_codes(pincode[:3])
            if is_valid_pincode(pincode)
            else frozenset()
        )
        return check_pincode(address, rows, [], prefix_states=prefix_states)
    districts = sorted({name_key(r.district) for r in rows})
    aliases = await ingest.pincode_alias_names(pincode, districts)
    return check_pincode(address, rows, aliases)


async def apply_pincode_tags(
    shopify: _TagShopify, auth: AuthorizedOrder, result: PincodeResult
) -> None:
    if result.status == UNKNOWN:
        return  # no evidence either way: never add or remove a pincode tag
    wanted = tags_for(result.status)
    have = {t.strip().lower() for t in auth.order.tags}
    to_add = [t for t in wanted if t not in have]
    # Remove the order's own tag strings: Shopify keeps the stored case and may match exactly.
    to_remove = [
        t
        for t in auth.order.tags
        if t.strip().lower() in PINCODE_TAGS and t.strip().lower() not in wanted
    ]
    if to_add:
        await shopify.add_tags(auth, to_add)
    if to_remove:
        await shopify.remove_tags(auth, to_remove)


async def sync_pincode_state(
    shopify: _TagShopify,
    ingest: "IngestStore",
    auth: AuthorizedOrder,
    address: ShippingAddress,
    now: datetime,
    *,
    warn_due_at: datetime | None = None,
) -> PincodeResult:
    result = await check_address(ingest, address)
    if result.status == UNKNOWN:
        return result  # left unchecked so the sweep re-checks it once the directory is loaded
    await apply_pincode_tags(shopify, auth, result)
    due = warn_due_at if is_hard(result.status) and auth.order.is_cod() else None
    await ingest.record_pincode_check(auth.order.gid, result.status, now, due)
    return result
