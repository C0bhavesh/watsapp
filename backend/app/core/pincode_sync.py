"""Check an order address against the directory and keep the Shopify tags and stored status in step.

Shared by the check sweep, the chat address commit and the pincode gate so all three agree.
The tag writes take an AuthorizedOrder (ADR-004): the sweep obtains one through resolve_by_gid.
"""

from collections.abc import Sequence
from datetime import datetime
from typing import TYPE_CHECKING, Protocol

from app.core.pincode_check import (
    PINCODE_TAGS,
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
    districts = sorted({name_key(r.district) for r in rows})
    aliases = await ingest.pincode_alias_names(pincode, districts) if rows else []
    return check_pincode(address, rows, aliases)


async def apply_pincode_tags(
    shopify: _TagShopify, auth: AuthorizedOrder, result: PincodeResult
) -> None:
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
    await apply_pincode_tags(shopify, auth, result)
    due = warn_due_at if is_hard(result.status) and auth.order.is_cod() else None
    await ingest.record_pincode_check(auth.order.gid, result.status, now, due)
    return result
