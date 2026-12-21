"""The pincode check at the two address decision points (a chat change and the "Address is
Correct" tap). HARD flags only: a soft city mismatch never blocks the customer."""

from typing import TYPE_CHECKING

from app.core.address_rules import AddressProblem
from app.core.pincode_check import is_hard
from app.core.pincode_sync import check_address
from app.shopify.models import ShippingAddress

if TYPE_CHECKING:
    from app.store.base import IngestStore


async def pincode_gate(
    ingest: "IngestStore", address: ShippingAddress
) -> tuple[AddressProblem, ...]:
    result = await check_address(ingest, address)
    return ("pincode",) if is_hard(result.status) else ()
