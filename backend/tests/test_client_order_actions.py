"""Shopify client mutations for the admin Order Details actions: Dispatch (fulfillment create +
tracking update), Mark as paid, and the cancellation-reason note write; plus the two new read
fields (note / cancelReason) parsed from the core order query.

All mutations take an ``AuthorizedOrder`` (ADR-004 mutation gate) and send ``notifyCustomer: false``
everywhere (owner decision: Shopify's own customer emails stay OFF). ``userErrors`` surface as a
``ShopifyGraphQLError`` the router can map; a top-level GraphQL/transport error stays typed.
"""

import json

import httpx
import pytest

from app.shopify.errors import ShopifyGraphQLError, ShopifyUserError
from app.shopify.models import AuthorizedOrder
from tests.test_client_graphql import grant_or, make_client, seed
from tests.test_models import make_order

AUTH = AuthorizedOrder(order=make_order(phone="+919999999999"), verified_phone="+919999999999")


# --------------------------------------------------------------------------- read fields


async def test_order_query_parses_note_and_cancel_reason(settings, master_key) -> None:
    def gql(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "data": {
                    "node": {
                        "id": "gid://shopify/Order/1",
                        "name": "tavas3733",
                        "email": None,
                        "phone": "+919999999999",
                        "tags": [],
                        "paymentGatewayNames": [],
                        "displayFinancialStatus": "PENDING",
                        "displayFulfillmentStatus": "UNFULFILLED",
                        "cancelledAt": "2026-12-06T00:00:00Z",
                        "cancelReason": "INVENTORY",
                        "note": "VIP customer\n[bot cancel reason] out of stock, sorry!",
                        "customerLocale": "en",
                        "createdAt": None,
                        "updatedAt": None,
                        "totalPriceSet": None,
                        "shippingAddress": None,
                        "billingAddress": None,
                        "customer": None,
                        "lineItems": {"edges": []},
                    }
                }
            },
        )

    client, config = make_client(settings, master_key, grant_or(gql))
    await seed(config)
    order = await client.get_order("gid://shopify/Order/1")
    assert order is not None
    assert order.cancel_reason == "INVENTORY"
    assert order.note is not None and "out of stock" in order.note


# --------------------------------------------------------------------------- fulfillment orders


async def test_get_fulfillment_orders_returns_fulfillable(settings, master_key) -> None:
    def gql(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "data": {
                    "order": {
                        "fulfillmentOrders": {
                            "nodes": [
                                {"id": "gid://shopify/FulfillmentOrder/11", "status": "OPEN"},
                                {"id": "gid://shopify/FulfillmentOrder/12", "status": "CLOSED"},
                            ]
                        }
                    }
                }
            },
        )

    client, config = make_client(settings, master_key, grant_or(gql))
    await seed(config)
    fos = await client.get_fulfillment_orders("gid://shopify/Order/1")
    assert [f.gid for f in fos] == [
        "gid://shopify/FulfillmentOrder/11",
        "gid://shopify/FulfillmentOrder/12",
    ]
    assert [f.is_fulfillable() for f in fos] == [True, False]


# --------------------------------------------------------------------------- create fulfillment


async def test_create_fulfillment_sends_tracking_and_notify_false(settings, master_key) -> None:
    captured: dict = {}

    def gql(request: httpx.Request) -> httpx.Response:
        captured.update(json.loads(request.content))
        return httpx.Response(
            200,
            json={"data": {"fulfillmentCreate": {"fulfillment": {"id": "f1"}, "userErrors": []}}},
        )

    client, config = make_client(settings, master_key, grant_or(gql))
    await seed(config)
    await client.create_fulfillment(
        AUTH,
        fulfillment_order_ids=["gid://shopify/FulfillmentOrder/11"],
        company="Delhivery",
        number="AWB123",
        url="https://track.example/AWB123",
    )
    f_input = captured["variables"]["fulfillment"]
    assert f_input["notifyCustomer"] is False
    assert f_input["trackingInfo"] == {
        "company": "Delhivery",
        "number": "AWB123",
        "url": "https://track.example/AWB123",
    }
    assert f_input["lineItemsByFulfillmentOrder"] == [
        {"fulfillmentOrderId": "gid://shopify/FulfillmentOrder/11"}
    ]


async def test_create_fulfillment_user_errors_raise(settings, master_key) -> None:
    def gql(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "data": {
                    "fulfillmentCreate": {
                        "fulfillment": None,
                        "userErrors": [{"message": "already fulfilled"}],
                    }
                }
            },
        )

    client, config = make_client(settings, master_key, grant_or(gql))
    await seed(config)
    with pytest.raises(ShopifyUserError):
        await client.create_fulfillment(
            AUTH, fulfillment_order_ids=["x"], company="C", number="N", url=None
        )


# --------------------------------------------------------------------------- update tracking


async def test_update_fulfillment_tracking_sends_notify_false(settings, master_key) -> None:
    captured: dict = {}

    def gql(request: httpx.Request) -> httpx.Response:
        captured.update(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "data": {
                    "fulfillmentTrackingInfoUpdate": {
                        "fulfillment": {"id": "f1"},
                        "userErrors": [],
                    }
                }
            },
        )

    client, config = make_client(settings, master_key, grant_or(gql))
    await seed(config)
    await client.update_fulfillment_tracking(
        AUTH,
        fulfillment_id="gid://shopify/Fulfillment/5",
        company="BlueDart",
        number="BD99",
        url=None,
    )
    v = captured["variables"]
    assert v["fulfillmentId"] == "gid://shopify/Fulfillment/5"
    assert v["notifyCustomer"] is False
    assert v["trackingInfoInput"]["company"] == "BlueDart"
    assert v["trackingInfoInput"]["number"] == "BD99"


async def test_update_fulfillment_tracking_user_errors_raise(settings, master_key) -> None:
    def gql(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "data": {
                    "fulfillmentTrackingInfoUpdate": {
                        "fulfillment": None,
                        "userErrors": [{"message": "no such fulfillment"}],
                    }
                }
            },
        )

    client, config = make_client(settings, master_key, grant_or(gql))
    await seed(config)
    with pytest.raises(ShopifyUserError):
        await client.update_fulfillment_tracking(
            AUTH, fulfillment_id="x", company="C", number="N", url=None
        )


# --------------------------------------------------------------------------- mark as paid


async def test_mark_order_paid_sends_order_id(settings, master_key) -> None:
    captured: dict = {}

    def gql(request: httpx.Request) -> httpx.Response:
        captured.update(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "data": {
                    "orderMarkAsPaid": {
                        "order": {"id": AUTH.order.gid, "displayFinancialStatus": "PAID"},
                        "userErrors": [],
                    }
                }
            },
        )

    client, config = make_client(settings, master_key, grant_or(gql))
    await seed(config)
    await client.mark_order_paid(AUTH)
    assert captured["variables"]["input"] == {"id": AUTH.order.gid}


async def test_mark_order_paid_user_errors_raise(settings, master_key) -> None:
    def gql(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "data": {
                    "orderMarkAsPaid": {
                        "order": None,
                        "userErrors": [{"message": "cannot mark as paid"}],
                    }
                }
            },
        )

    client, config = make_client(settings, master_key, grant_or(gql))
    await seed(config)
    with pytest.raises(ShopifyUserError):
        await client.mark_order_paid(AUTH)


# --------------------------------------------------------------------------- cancel note write


async def test_set_order_note_writes_full_note(settings, master_key) -> None:
    captured: dict = {}

    def gql(request: httpx.Request) -> httpx.Response:
        captured.update(json.loads(request.content))
        return httpx.Response(200, json={"data": {"orderUpdate": {"userErrors": []}}})

    client, config = make_client(settings, master_key, grant_or(gql))
    await seed(config)
    await client.set_order_note(AUTH, "VIP\n[bot cancel reason] out of stock")
    assert captured["variables"]["input"] == {
        "id": AUTH.order.gid,
        "note": "VIP\n[bot cancel reason] out of stock",
    }


async def test_set_order_note_top_level_error_raises(settings, master_key) -> None:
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
        await client.set_order_note(AUTH, "x")
