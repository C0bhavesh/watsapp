"""Shopify client support for the admin "Start return" action (sub-project C): read an order's
return context (existing returns + still-returnable lines) and record a return via ``returnCreate``.

Records the return ONLY -- no refund, no restock, no customer message (owner decision). The schema
names for these (the ``returnInput`` arg, ``ReturnLineItemInput`` keys, ``ReturnReason`` values,
and the returnable-fulfillments read) are UNVERIFIED against the live store (no schema tool); the
arg-drift guard here pins the top-level argument name we send against an allowlist, exactly like
tests/test_client_order_actions.py.
"""

import json
from typing import Any

import httpx
import pytest

from app.shopify import client as client_mod
from app.shopify.errors import ReturnReasonUnavailable, ShopifyGraphQLError, ShopifyUserError
from app.shopify.models import AuthorizedOrder, ReturnLineItemInput
from tests.test_client_graphql import grant_or, make_client, seed
from tests.test_client_order_actions import _field_arg_names
from tests.test_models import make_order

AUTH = AuthorizedOrder(order=make_order(phone="+919999999999"), verified_phone="+919999999999")
FLI_1 = "gid://shopify/FulfillmentLineItem/1"
FLI_2 = "gid://shopify/FulfillmentLineItem/2"

# Verified-live standard ReturnReasonDefinition ids per handle (Admin API 2026-07, 2026-12-23).
_HANDLE_TO_ID = {
    "unknown": "gid://shopify/ReturnReasonDefinition/1",
    "changed-my-mind": "gid://shopify/ReturnReasonDefinition/2",
    "item-not-as-described": "gid://shopify/ReturnReasonDefinition/3",
    "received-the-wrong-item": "gid://shopify/ReturnReasonDefinition/4",
    "other-reason": "gid://shopify/ReturnReasonDefinition/5",
    "damaged-or-defective": "gid://shopify/ReturnReasonDefinition/6",
    "too-small": "gid://shopify/ReturnReasonDefinition/7",
    "too-big": "gid://shopify/ReturnReasonDefinition/8",
    "style": "gid://shopify/ReturnReasonDefinition/9",
    "color": "gid://shopify/ReturnReasonDefinition/10",
}


def _definitions_nodes(
    handles: list[str], *, deleted: tuple[str, ...] = (), omit: tuple[str, ...] = ()
) -> list[dict[str, Any]]:
    """The ``returnReasonDefinitions.nodes`` a fake store returns for the requested handles.

    ``omit`` drops a handle entirely (missing definition); ``deleted`` marks one ``deleted: true``.
    """
    nodes: list[dict[str, Any]] = []
    for h in handles:
        if h in omit:
            continue
        nodes.append({"id": _HANDLE_TO_ID[h], "handle": h, "deleted": h in deleted})
    return nodes


# --------------------------------------------------------------------------- schema-arg drift guard


def test_return_create_only_uses_the_return_input_arg() -> None:
    args = _field_arg_names(client_mod._RETURN_CREATE, "returnCreate")
    assert args == {"returnInput"}, args


def test_reason_handles_cover_every_admin_reason_exactly() -> None:
    """The enum->handle map must cover every admin ``ReturnReason`` and nothing extra, so no admin
    reason can ever reach ``create_return`` without a Shopify handle to resolve."""
    from app.admin.return_start import RETURN_REASONS

    assert set(client_mod.REASON_HANDLES) == set(RETURN_REASONS)
    # Every mapped handle is a known standard definition handle.
    assert set(client_mod.REASON_HANDLES.values()) <= set(_HANDLE_TO_ID)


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


async def test_get_return_context_partial_null_returns_with_access_denied_is_scope_denied(
    settings, master_key
) -> None:
    """A PARTIAL response -- order present but the `returns` connection nulled by a field-level
    ACCESS_DENIED (missing read_returns) -- must NOT be read as an empty "no returns". It raises,
    carrying the ACCESS_DENIED code, so the shared classifier reports the DISTINCT scope_denied
    outcome (which still fails closed), never "clear"."""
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
    assert await classify_open_return(client, "gid://shopify/Order/1") == "scope_denied"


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


def _create_handler(
    captured: dict,
    *,
    create_response: dict | None = None,
    deleted: tuple[str, ...] = (),
    omit: tuple[str, ...] = (),
):
    """A fake transport that serves BOTH GraphQL calls create_return makes: first the
    ``returnReasonDefinitions`` handle->id lookup, then ``returnCreate``. ``deleted``/``omit`` let a
    test simulate a definition that is deleted or missing for a requested handle."""
    default_create = {
        "data": {
            "returnCreate": {
                "return": {"id": "gid://shopify/Return/100", "status": "OPEN"},
                "userErrors": [],
            }
        }
    }

    def gql(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        query = body["query"]
        if "returnReasonDefinitions" in query:
            captured["definitions_vars"] = body["variables"]
            handles = body["variables"]["handles"]
            return httpx.Response(
                200,
                json={
                    "data": {
                        "returnReasonDefinitions": {
                            "nodes": _definitions_nodes(handles, deleted=deleted, omit=omit)
                        }
                    }
                },
            )
        captured["create_body"] = body
        return httpx.Response(200, json=create_response or default_create)

    return gql


async def test_create_return_resolves_definition_ids_and_sends_them(settings, master_key) -> None:
    captured: dict = {}
    client, config = make_client(settings, master_key, grant_or(_create_handler(captured)))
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

    # The lookup asked only for the DISTINCT handles the reasons map to (cost-minimal).
    assert sorted(captured["definitions_vars"]["handles"]) == [
        "damaged-or-defective",
        "other-reason",
    ]

    ri = captured["create_body"]["variables"]["returnInput"]
    assert ri["orderId"] == AUTH.order.gid
    assert ri["returnLineItems"] == [
        {
            "fulfillmentLineItemId": FLI_1,
            "quantity": 2,
            "returnReasonDefinitionId": _HANDLE_TO_ID["damaged-or-defective"],
        },
        {
            "fulfillmentLineItemId": FLI_2,
            "quantity": 1,
            "returnReasonDefinitionId": _HANDLE_TO_ID["other-reason"],
            "returnReasonNote": "zipper broke",
        },
    ]
    # Verified-live schema: each line carries the returnReasonDefinitionId KEY, NOT the old
    # returnReason enum key, and there is NO notifyCustomer / refund field anywhere (record-only;
    # no customer email). ("returnReason" as a KEY is absent even though returnReasonDefinitionId
    # shares the prefix, so assert on the keys, not a substring of the JSON text.)
    for li in ri["returnLineItems"]:
        assert "returnReason" not in li
        assert "returnReasonDefinitionId" in li
    body_text = json.dumps(ri)
    assert "notifyCustomer" not in body_text
    assert "refund" not in body_text.lower()


async def test_create_return_fails_closed_on_missing_definition(settings, master_key) -> None:
    """A handle with no ReturnReasonDefinition node (deleted/absent in the store) must fail closed
    with a typed error and NEVER send returnCreate."""
    captured: dict = {}
    client, config = make_client(
        settings, master_key, grant_or(_create_handler(captured, omit=("damaged-or-defective",)))
    )
    await seed(config)
    with pytest.raises(ReturnReasonUnavailable):
        await client.create_return(AUTH, [ReturnLineItemInput(FLI_1, 1, "DEFECTIVE", None)])
    assert "create_body" not in captured  # returnCreate was NEVER called


async def test_create_return_fails_closed_on_deleted_definition(settings, master_key) -> None:
    """A definition marked ``deleted: true`` is treated as unavailable -- fail closed, no create."""
    captured: dict = {}
    client, config = make_client(
        settings,
        master_key,
        grant_or(_create_handler(captured, deleted=("changed-my-mind",))),
    )
    await seed(config)
    with pytest.raises(ReturnReasonUnavailable):
        await client.create_return(AUTH, [ReturnLineItemInput(FLI_1, 1, "UNWANTED", None)])
    assert "create_body" not in captured


async def test_create_return_definition_lookup_failure_propagates_and_sends_no_create(
    settings, master_key
) -> None:
    """If the definitions lookup itself fails (top-level GraphQL error), it propagates and
    returnCreate is never sent -- nothing is created."""
    captured: dict = {}

    def gql(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if "returnReasonDefinitions" in body["query"]:
            return httpx.Response(
                200,
                json={
                    "errors": [{"message": "x", "extensions": {"code": "INTERNAL"}}],
                    "data": None,
                },
            )
        captured["create_body"] = body  # pragma: no cover - must not happen
        return httpx.Response(200, json={"data": {}})

    client, config = make_client(settings, master_key, grant_or(gql))
    await seed(config)
    with pytest.raises(ShopifyGraphQLError):
        await client.create_return(AUTH, [ReturnLineItemInput(FLI_1, 1, "UNWANTED", None)])
    assert "create_body" not in captured


async def test_create_return_user_errors_raise(settings, master_key) -> None:
    captured: dict = {}
    create_response = {
        "data": {
            "returnCreate": {
                "return": None,
                "userErrors": [{"field": ["returnLineItems"], "message": "not returnable"}],
            }
        }
    }
    client, config = make_client(
        settings, master_key, grant_or(_create_handler(captured, create_response=create_response))
    )
    await seed(config)
    with pytest.raises(ShopifyUserError):
        await client.create_return(AUTH, [ReturnLineItemInput(FLI_1, 1, "UNWANTED", None)])


async def test_create_return_empty_result_raises_not_silent_success(settings, master_key) -> None:
    """No userErrors AND no return id: Shopify neither rejected nor created the return. We must NOT
    report success with an empty id -- a top-level error is raised (generic 502 upstream)."""
    captured: dict = {}
    create_response = {"data": {"returnCreate": {"return": None, "userErrors": []}}}
    client, config = make_client(
        settings, master_key, grant_or(_create_handler(captured, create_response=create_response))
    )
    await seed(config)
    with pytest.raises(ShopifyGraphQLError):
        await client.create_return(AUTH, [ReturnLineItemInput(FLI_1, 1, "UNWANTED", None)])


async def test_create_return_top_level_error_raises(settings, master_key) -> None:
    """A top-level error on the returnCreate step (after a successful definitions lookup)."""

    def gql(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if "returnReasonDefinitions" in body["query"]:
            handles = body["variables"]["handles"]
            return httpx.Response(
                200,
                json={"data": {"returnReasonDefinitions": {"nodes": _definitions_nodes(handles)}}},
            )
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
