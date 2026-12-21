import json

import httpx
import pytest

from app.shopify.errors import ShopifyGraphQLError
from app.shopify.models import AuthorizedOrder
from tests.test_client_graphql import grant_or, make_client, seed
from tests.test_models import make_order

AUTH = AuthorizedOrder(order=make_order(phone="+919999999999"), verified_phone="+919999999999")


async def test_remove_tags_sends_gid_and_tags(settings, master_key) -> None:
    captured: dict = {}

    def gql(request: httpx.Request) -> httpx.Response:
        captured.update(json.loads(request.content))
        return httpx.Response(200, json={"data": {"tagsRemove": {"userErrors": []}}})

    client, config = make_client(settings, master_key, grant_or(gql))
    await seed(config)
    result = await client.remove_tags(AUTH, ["pincode-mismatch"])
    assert result is None
    assert "tagsRemove" in captured["query"]
    assert captured["variables"] == {"id": AUTH.order.gid, "tags": ["pincode-mismatch"]}


async def test_remove_tags_user_errors_raise(settings, master_key) -> None:
    def gql(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"data": {"tagsRemove": {"userErrors": [{"message": "boom"}]}}}
        )

    client, config = make_client(settings, master_key, grant_or(gql))
    await seed(config)
    with pytest.raises(ShopifyGraphQLError):
        await client.remove_tags(AUTH, ["pincode-mismatch"])
