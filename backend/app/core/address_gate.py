"""Plan 4 attachment point for the pincode check.

Plan 3 ships this as a no-op so the address flow already calls it at both decision points (a
chat address change and the "Address is Correct" tap). Plan 4 replaces the body with the pincode
directory check; no caller changes.
"""

from app.core.address_rules import AddressProblem
from app.shopify.models import Order, ShippingAddress


async def pincode_gate(order: Order, address: ShippingAddress) -> tuple[AddressProblem, ...]:
    return ()
