"""Shopify client support for the admin "Start return" action (sub-project C): read an order's
return context (existing returns + still-returnable lines) and record a return via ``returnCreate``.

Records the return ONLY -- no refund, no restock, no customer message (owner decision). The schema
names for these (the ``returnInput`` arg, ``ReturnLineItemInput`` keys, ``ReturnReason`` values,
and the returnable-fulfillments read) are UNVERIFIED against the live store (no schema tool); the
arg-drift guard here pins the top-level argument name we send against an allowlist, exactly like
tests/test_client_order_actions.py.
"""

import json

import httpx
import pytest

from app.shopify import client as client_mod
from app.shopify.errors import ShopifyGraphQLError, ShopifyUserError
from app.shopify.models import AuthorizedOrder, ReturnLineItemInput
from tests.test_client_graphql import grant_or, make_client, seed
from tests.test_client_order_actions import _field_arg_names
from tests.test_models import make_order

AUTH = AuthorizedOrder(order=make_order(phone="+919999999999"), verified_phone="+919999999999")
FLI_1 = "gid://shopify/FulfillmentLineItem/1"
FLI_2 = "gid://shopify/FulfillmentLineItem/2"


# --------------------------------------------------------------------------- schema-arg drift guard


def test_return_create_only_uses_the_return_input_arg() -> None:
    args = _field_arg_names(client_mod._RETURN_CREATE, "returnCreate")
    assert args == {"returnInput"}, args


# --------------------------------------------------------------------------- read: return context


async def test_get_return_context_parses_returns_and_returnable_lines(settings, master_key) -> None:
    def gql(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "data": {
                    "order": {
                        "returns": {
                            "nodes": [
                                {"id": "gid://shopify/Return/9", "status": "OPEN"},
                                {"id": "gid://shopify/Return/8", "status": "CLOSED"},
                            ]
                        },
                        "returnableFulfillments": {
                            "nodes": [
                                {
                                    "returnableFulfillmentLineItems": {
                                        "nodes": [
                                            {
                                                "quantity": 2,
                                                "fulfillmentLineItem": {
                                                    "id": FLI_1,
                                                    "lineItem": {
                                                        "title": "Kurta",
                                                        "variant": {"title": "Black / L"},
                                                    },
                                                },
                                            },
                                            {
                                                "quantity": 1,
                                                "fulfillmentLineItem": {
                                                    "id": FLI_2,
                                                    "lineItem": {
                                                        "title": "Dupatta",
                                                        "variant": None,
                                                    },
                                                },
                                            },
                                        ]
                                    }
                                }
                            ]
                        },
                    }
                }
            },
        )

    client, config = make_client(settings, master_key, grant_or(gql))
    await seed(config)
    ctx = await client.get_return_context("gid://shopify/Order/1")
    assert ctx.has_open_return() is True
    assert [(r.gid, r.is_open()) for r in ctx.open_returns] == [
        ("gid://shopify/Return/9", True),
        ("gid://shopify/Return/8", False),
    ]
    lines = {li.fulfillment_line_item_gid: li for li in ctx.returnable_line_items}
    assert lines[FLI_1].quantity == 2
    assert lines[FLI_1].title == "Kurta"
    assert lines[FLI_1].variant_title == "Black / L"
    assert lines[FLI_2].quantity == 1
    assert lines[FLI_2].variant_title is None


async def test_get_return_context_null_order_raises(settings, master_key) -> None:
    """A null ``order`` (unreadable / not visible) is a read FAILURE, never "no returns" -- so a
    gate reading it can't be tricked into treating an unreadable order as having no open return."""

    def gql(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": {"order": None}})

    client, config = make_client(settings, master_key, grant_or(gql))
    await seed(config)
    with pytest.raises(ShopifyGraphQLError):
        await client.get_return_context("gid://shopify/Order/1")


async def test_get_return_context_order_with_no_returns_is_empty(settings, master_key) -> None:
    """A real order node with empty connections is a legitimate "nothing open / nothing returnable"
    -- distinct from a null order (which raises)."""

    def gql(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "data": {
                    "order": {
                        "returns": {"nodes": []},
                        "returnableFulfillments": {"nodes": []},
                    }
                }
            },
        )

    client, config = make_client(settings, master_key, grant_or(gql))
    await seed(config)
    ctx = await client.get_return_context("gid://shopify/Order/1")
    assert ctx.open_returns == ()
    assert ctx.returnable_line_items == ()
    assert ctx.has_open_return() is False


async def test_get_return_context_partial_null_returns_with_access_denied_is_degraded(
    settings, master_key
) -> None:
    """A PARTIAL response -- order present but the `returns` connection nulled by a field-level
    ACCESS_DENIED (missing read_returns) -- must NOT be read as an empty "no returns". It raises,
    carrying the ACCESS_DENIED code, so the shared classifier treats it as degraded (missing scope)
    rather than failing closed."""
    from app.core.return_guard import classify_open_return, is_scope_denied

    def gql(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "data": {"order": {"returns": None, "returnableFulfillments": {"nodes": []}}},
                "errors": [
                    {
                        "message": "access denied",
                        "path": ["order", "returns"],
                        "extensions": {"code": "ACCESS_DENIED"},
                    }
                ],
            },
        )

    client, config = make_client(settings, master_key, grant_or(gql))
    await seed(config)
    with pytest.raises(ShopifyGraphQLError) as ei:
        await client.get_return_context("gid://shopify/Order/1")
    assert is_scope_denied(ei.value) is True
    assert await classify_open_return(client, "gid://shopify/Order/1") == "degraded"


async def test_get_return_context_partial_null_returns_without_codes_is_unavailable(
    settings, master_key
) -> None:
    """A partial response that nulls `returns` WITHOUT an ACCESS_DENIED code is a genuine unknown:
    it raises with no scope code, so the classifier treats it as unavailable (fail closed), never
    clear."""
    from app.core.return_guard import classify_open_return, is_scope_denied

    def gql(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "data": {"order": {"returns": None}},
                "errors": [{"message": "something odd"}],
            },
        )

    client, config = make_client(settings, master_key, grant_or(gql))
    await seed(config)
    with pytest.raises(ShopifyGraphQLError) as ei:
        await client.get_return_context("gid://shopify/Order/1")
    assert is_scope_denied(ei.value) is False
    assert await classify_open_return(client, "gid://shopify/Order/1") == "unavailable"


async def test_get_return_context_propagates_shopify_error(settings, master_key) -> None:
    """Authoritative read: a top-level error (e.g. ACCESS_DENIED from a missing read_returns scope)
    must propagate so the gate refuses -- it is NEVER swallowed into "no returns"."""

    def gql(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "errors": [{"message": "x", "extensions": {"code": "ACCESS_DENIED"}}],
                "data": None,
            },
        )

    client, config = make_client(settings, master_key, grant_or(gql))
    await seed(config)
    with pytest.raises(ShopifyGraphQLError):
        await client.get_return_context("gid://shopify/Order/1")


# --------------------------------------------------------------------------- mutation: create


async def test_create_return_sends_line_items_and_returns_info(settings, master_key) -> None:
    captured: dict = {}

    def gql(request: httpx.Request) -> httpx.Response:
        captured.update(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "data": {
                    "returnCreate": {
                        "return": {"id": "gid://shopify/Return/100", "status": "OPEN"},
                        "userErrors": [],
                    }
                }
            },
        )

    client, config = make_client(settings, master_key, grant_or(gql))
    await seed(config)
    result = await client.create_return(
        AUTH,
        [
            ReturnLineItemInput(FLI_1, 2, "DEFECTIVE", None),
            ReturnLineItemInput(FLI_2, 1, "OTHER", "zipper broke"),
        ],
    )
    assert result.gid == "gid://shopify/Return/100"
    assert result.status == "OPEN"
    ri = captured["variables"]["returnInput"]
    assert ri["orderId"] == AUTH.order.gid
    assert ri["returnLineItems"] == [
        {"fulfillmentLineItemId": FLI_1, "quantity": 2, "returnReason": "DEFECTIVE"},
        {
            "fulfillmentLineItemId": FLI_2,
            "quantity": 1,
            "returnReason": "OTHER",
            "returnReasonNote": "zipper broke",
        },
    ]
    # No refund / restock / notify fields anywhere -- record-only.
    assert "notifyCustomer" not in ri
    assert "refund" not in json.dumps(ri).lower()


async def test_create_return_user_errors_raise(settings, master_key) -> None:
    def gql(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "data": {
                    "returnCreate": {
                        "return": None,
                        "userErrors": [{"field": ["returnLineItems"], "message": "not returnable"}],
                    }
                }
            },
        )

    client, config = make_client(settings, master_key, grant_or(gql))
    await seed(config)
    with pytest.raises(ShopifyUserError):
        await client.create_return(AUTH, [ReturnLineItemInput(FLI_1, 1, "UNWANTED", None)])


async def test_create_return_empty_result_raises_not_silent_success(settings, master_key) -> None:
    """No userErrors AND no return id: Shopify neither rejected nor created the return. We must NOT
    report success with an empty id -- a top-level error is raised (generic 502 upstream)."""

    def gql(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"data": {"returnCreate": {"return": None, "userErrors": []}}}
        )

    client, config = make_client(settings, master_key, grant_or(gql))
    await seed(config)
    with pytest.raises(ShopifyGraphQLError):
        await client.create_return(AUTH, [ReturnLineItemInput(FLI_1, 1, "UNWANTED", None)])


async def test_create_return_top_level_error_raises(settings, master_key) -> None:
    def gql(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "errors": [{"message": "boom", "extensions": {"code": "INTERNAL"}}],
                "data": None,
            },
        )

    client, config = make_client(settings, master_key, grant_or(gql))
    await seed(config)
    with pytest.raises(ShopifyGraphQLError):
        await client.create_return(AUTH, [ReturnLineItemInput(FLI_1, 1, "UNWANTED", None)])
