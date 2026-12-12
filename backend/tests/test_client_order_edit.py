import json

import httpx
import pytest

from app.shopify.errors import ShopifyGraphQLError
from app.shopify.models import ProductVariantInfo
from tests.test_client_graphql import grant_or, make_client, seed


def _variant_node(vid: str, size: str, *, price: str = "1099.00",
                  available: bool = True) -> dict:
    # No inventoryQuantity / inventoryItem.tracked: the Thetavas catalog does not track stock in
    # Shopify, so availableForSale is the only availability gate (owner decision 2026-12-12).
    return {"id": vid, "title": size, "price": price, "availableForSale": available,
            "selectedOptions": [{"name": "Size", "value": size}]}


async def test_get_product_variants_parses_options_price_and_availability(
    settings, master_key
) -> None:
    captured: dict = {}

    def gql(request: httpx.Request) -> httpx.Response:
        captured.update(json.loads(request.content))
        return httpx.Response(200, json={"data": {"product": {
            "id": "gid://shopify/Product/1",
            "variants": {"pageInfo": {"hasNextPage": False}, "nodes": [
                _variant_node("gid://shopify/ProductVariant/1", "M"),
                _variant_node("gid://shopify/ProductVariant/2", "L", available=False),
            ]}}}})

    client, config = make_client(settings, master_key, grant_or(gql))
    await seed(config)
    variants = await client.get_product_variants("gid://shopify/Product/1")
    assert captured["variables"] == {"id": "gid://shopify/Product/1"}
    assert variants[0] == ProductVariantInfo(
        gid="gid://shopify/ProductVariant/1", title="M", price="1099.00",
        selected_options=(("Size", "M"),), available_for_sale=True,
    )
    assert variants[1].available_for_sale is False


async def test_get_product_variants_unknown_product_is_empty(settings, master_key) -> None:
    def gql(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": {"product": None}})

    client, config = make_client(settings, master_key, grant_or(gql))
    await seed(config)
    assert await client.get_product_variants("gid://shopify/Product/9") == []


async def test_get_product_variants_truncated_list_raises(settings, master_key) -> None:
    def gql(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": {"product": {
            "id": "gid://shopify/Product/1",
            "variants": {"pageInfo": {"hasNextPage": True}, "nodes": []}}}})

    client, config = make_client(settings, master_key, grant_or(gql))
    await seed(config)
    with pytest.raises(ShopifyGraphQLError):
        await client.get_product_variants("gid://shopify/Product/1")
