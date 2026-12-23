"""The shared open-return reverse-rule classifier (app/core/return_guard.py), used by BOTH the
admin "Start exchange" action and the customer WhatsApp exchange path so the rule lives in one
place."""

import pytest

from app.core.return_guard import classify_open_return, is_scope_denied
from app.shopify.errors import (
    ShopifyError,
    ShopifyGraphQLError,
    ShopifyThrottled,
    ShopifyUnavailable,
)
from app.shopify.models import ReturnContext, ReturnInfo

ORDER_GID = "gid://shopify/Order/1"


class _FakeReturns:
    """Structural stand-in for ShopifyClient.get_return_context."""

    def __init__(
        self, ctx: ReturnContext | None = None, error: Exception | None = None
    ) -> None:
        self._ctx = ctx or ReturnContext(open_returns=(), returnable_line_items=())
        self._error = error
        self.calls = 0

    async def get_return_context(self, gid: str) -> ReturnContext:
        self.calls += 1
        if self._error is not None:
            raise self._error
        return self._ctx


def _open(status: str = "OPEN") -> ReturnContext:
    return ReturnContext(
        open_returns=(ReturnInfo(gid="gid://shopify/Return/9", status=status),),
        returnable_line_items=(),
    )


async def test_clear_when_no_open_return() -> None:
    reader = _FakeReturns()
    assert await classify_open_return(reader, ORDER_GID) == "clear"
    assert reader.calls == 1


@pytest.mark.parametrize("status", ["OPEN", "REQUESTED"])
async def test_open_for_a_live_return(status: str) -> None:
    assert await classify_open_return(_FakeReturns(_open(status)), ORDER_GID) == "open"


async def test_closed_return_is_clear() -> None:
    assert await classify_open_return(_FakeReturns(_open("CLOSED")), ORDER_GID) == "clear"


async def test_missing_scope_access_denied_is_scope_denied() -> None:
    # A missing read_returns scope is a DISTINCT outcome (so callers can emit the scope-loss
    # signal) but still fails closed -- it is never treated as "clear".
    denied = ShopifyGraphQLError(["access denied"], ("ACCESS_DENIED",))
    assert await classify_open_return(_FakeReturns(error=denied), ORDER_GID) == "scope_denied"


async def test_throttle_is_unavailable_not_scope_denied() -> None:
    assert (
        await classify_open_return(_FakeReturns(error=ShopifyThrottled("busy")), ORDER_GID)
        == "unavailable"
    )


async def test_transport_error_is_unavailable() -> None:
    assert (
        await classify_open_return(_FakeReturns(error=ShopifyUnavailable("net")), ORDER_GID)
        == "unavailable"
    )


async def test_null_order_graphql_error_without_scope_code_is_unavailable() -> None:
    # get_return_context raises a plain ShopifyGraphQLError (no ACCESS_DENIED) when `order` is null:
    # an unreadable order must be treated as unknown -> unavailable, never silently "clear".
    null = ShopifyGraphQLError(["return context: order not found"])
    assert await classify_open_return(_FakeReturns(error=null), ORDER_GID) == "unavailable"


def test_is_scope_denied_only_for_access_denied_graphql() -> None:
    assert is_scope_denied(ShopifyGraphQLError(["x"], ("ACCESS_DENIED",))) is True
    assert is_scope_denied(ShopifyGraphQLError(["x"], ("THROTTLED",))) is False
    assert is_scope_denied(ShopifyGraphQLError(["x"])) is False
    assert is_scope_denied(ShopifyThrottled("busy")) is False
    assert is_scope_denied(ShopifyError("generic")) is False
