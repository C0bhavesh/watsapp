"""Shared open-return reverse-rule classifier (sub-project C).

A return and an exchange are mutually exclusive on an order: both the admin "Start exchange"
action (``app/admin/exchange_start.py``) and the customer WhatsApp exchange path
(``app/core/conversation.py``) must refuse to start an exchange on an order that already has an
OPEN Shopify return. The one-order classification -- and the single failure the rule may DEGRADE
(allow) on, a missing-scope ``ACCESS_DENIED`` -- live here so neither surface duplicates the logic.

``core`` depends only on the ``ReturnContextReader`` Protocol, never a concrete Shopify client
(``fastapi-layering.md``); ``ShopifyClient.get_return_context`` satisfies it.
"""

import logging
from typing import Literal, Protocol

from app.shopify.errors import ShopifyError, ShopifyGraphQLError
from app.shopify.models import ReturnContext

logger = logging.getLogger("app.core.return_guard")

# ``open``   -> the order has a live (OPEN/REQUESTED) return: refuse the exchange.
# ``clear``  -> no open return: proceed.
# ``degraded`` -> the returns read was denied for MISSING SCOPE only: callers MAY allow (so the
#                shipped flow keeps working before ``read_returns`` is granted).
# ``unavailable`` -> any OTHER read failure (throttle / transport / unreadable-null order): callers
#                fail closed / hand off -- never silently treat an unknown as "clear".
OpenReturnCheck = Literal["open", "clear", "degraded", "unavailable"]


class ReturnContextReader(Protocol):
    """The single Shopify read the reverse rule needs (``ShopifyClient`` implements it)."""

    async def get_return_context(self, gid: str) -> ReturnContext: ...


def is_scope_denied(exc: ShopifyError) -> bool:
    """True ONLY for a missing-scope ``ACCESS_DENIED`` top-level GraphQL error -- the one failure
    the reverse rule may degrade (allow) on.

    A throttle / transport error is a different ``ShopifyError`` subclass (not
    ``ShopifyGraphQLError``), and an unreadable/null order raises a ``ShopifyGraphQLError`` with no
    ``ACCESS_DENIED`` code -- neither is a scope denial, so both fail closed.
    """
    return isinstance(exc, ShopifyGraphQLError) and "ACCESS_DENIED" in exc.codes


async def classify_open_return(
    reader: ReturnContextReader, order_gid: str, *, log: bool = True
) -> OpenReturnCheck:
    """Classify one order's open-return state for the reverse rule. Never raises -- a read failure
    is folded into ``degraded`` (scope-denied only) or ``unavailable`` (everything else) so each
    caller can apply its own fail-open / fail-closed policy.

    ``log`` may be set False by a caller that checks SEVERAL orders in one turn and emits a single
    de-duplicated warning (plus a durable event) itself -- the customer exchange path does this so
    a multi-order turn does not warn once per order. The admin single-order callers keep the
    default per-call warning."""
    try:
        ctx = await reader.get_return_context(order_gid)
    except ShopifyError as exc:
        if is_scope_denied(exc):
            if log:
                logger.warning(
                    "open-return check degraded (missing scope) type=%s", type(exc).__name__
                )
            return "degraded"
        if log:
            logger.warning("open-return check unavailable type=%s", type(exc).__name__)
        return "unavailable"
    return "open" if ctx.has_open_return() else "clear"
