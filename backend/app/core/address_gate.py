"""The pincode check at the two address decision points (a chat change and the "Address is
Correct" tap). HARD flags only: a soft flag (city mismatch, unlisted pincode) never blocks the
customer.

Fails OPEN: a store error (for example the migration not applied yet) is logged by exception type
only and treated as no flag; the background sweep flags the order later if it really is wrong."""

import logging
from typing import TYPE_CHECKING

from app.core.address_rules import AddressProblem
from app.core.pincode_check import is_hard
from app.core.pincode_sync import check_address
from app.shopify.models import ShippingAddress

if TYPE_CHECKING:
    from app.store.base import IngestStore

logger = logging.getLogger("app.core.address_gate")


async def pincode_gate(
    ingest: "IngestStore", address: ShippingAddress
) -> tuple[AddressProblem, ...]:
    try:
        result = await check_address(ingest, address)
    except Exception as exc:  # fail open: never block the customer on our own store error
        logger.warning("pincode gate check failed type=%s", type(exc).__name__)
        return ()
    return ("pincode",) if is_hard(result.status) else ()
