import json
from dataclasses import replace

import httpx
import pytest

from app.shopify.errors import ShopifyGraphQLError
from app.shopify.models import AuthorizedOrder, ShippingAddress
from tests.test_client_graphql import grant_or, make_client, seed
from tests.test_models import make_order

AUTH = AuthorizedOrder(order=make_order(phone="+919999999999"), verified_phone="+919999999999")
ADDRESS = ShippingAddress(
    first_name="Suman",
    last_name="Shah",
    address1="45 Station Road",
    address2=None,
    city="Surat",
    province="Gujarat",
    province_code="GJ",
    zip="395003",
    country_code="IN",
    phone="+919664290413",
)


async def test_update_shipping_address_sends_the_full_address(settings, master_key) -> None:
    captured: dict = {}

    def gql(request: httpx.Request) -> httpx.Response:
        captured.update(json.loads(request.content))
        return httpx.Response(200, json={"data": {"orderUpdate": {"userErrors": []}}})

    client, config = make_client(settings, master_key, grant_or(gql))
    await seed(config)
    await client.update_shipping_address(AUTH, ADDRESS)
    assert captured["variables"]["input"] == {
        "id": AUTH.order.gid,
        "shippingAddress": {
            "address1": "45 Station Road",
            "address2": None,
            "city": "Surat",
            "provinceCode": "GJ",
            "zip": "395003",
            "countryCode": "IN",
            "firstName": "Suman",
            "lastName": "Shah",
            "phone": "+919664290413",
            "company": None,
        },
    }
    assert "orderUpdate" in captured["query"]


async def test_update_shipping_address_user_errors_raise(settings, master_key) -> None:
    def gql(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"data": {"orderUpdate": {"userErrors": [{"message": "Province is invalid"}]}}},
        )

    client, config = make_client(settings, master_key, grant_or(gql))
    await seed(config)
    with pytest.raises(ShopifyGraphQLError):
        await client.update_shipping_address(AUTH, ADDRESS)


async def test_update_shipping_address_writes_the_company_back(settings, master_key) -> None:
    captured: dict = {}

    def gql(request: httpx.Request) -> httpx.Response:
        captured.update(json.loads(request.content))
        return httpx.Response(200, json={"data": {"orderUpdate": {"userErrors": []}}})

    client, config = make_client(settings, master_key, grant_or(gql))
    await seed(config)
    await client.update_shipping_address(AUTH, replace(ADDRESS, company="Acme Traders"))
    assert captured["variables"]["input"]["shippingAddress"]["company"] == "Acme Traders"
