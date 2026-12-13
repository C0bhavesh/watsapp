import json

import httpx
import pytest

from app.shopify.errors import ShopifyGraphQLError, SizeEditError
from app.shopify.models import AuthorizedOrder, Money, ProductVariantInfo
from tests.test_client_graphql import grant_or, make_client, seed
from tests.test_models import make_order


def _variant_node(vid: str, size: str, *, price: str = "1099.00", available: bool = True) -> dict:
    # No inventoryQuantity / inventoryItem.tracked: the Thetavas catalog does not track stock in
    # Shopify, so availableForSale is the only availability gate (owner decision 2026-12-12).
    return {
        "id": vid,
        "title": size,
        "price": price,
        "availableForSale": available,
        "selectedOptions": [{"name": "Size", "value": size}],
    }


async def test_get_product_variants_parses_options_price_and_availability(
    settings, master_key
) -> None:
    captured: dict = {}

    def gql(request: httpx.Request) -> httpx.Response:
        captured.update(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "data": {
                    "product": {
                        "id": "gid://shopify/Product/1",
                        "variants": {
                            "pageInfo": {"hasNextPage": False},
                            "nodes": [
                                _variant_node("gid://shopify/ProductVariant/1", "M"),
                                _variant_node(
                                    "gid://shopify/ProductVariant/2", "L", available=False
                                ),
                            ],
                        },
                    }
                }
            },
        )

    client, config = make_client(settings, master_key, grant_or(gql))
    await seed(config)
    variants = await client.get_product_variants("gid://shopify/Product/1")
    assert captured["variables"] == {"id": "gid://shopify/Product/1"}
    assert variants[0] == ProductVariantInfo(
        gid="gid://shopify/ProductVariant/1",
        title="M",
        price="1099.00",
        selected_options=(("Size", "M"),),
        available_for_sale=True,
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
        return httpx.Response(
            200,
            json={
                "data": {
                    "product": {
                        "id": "gid://shopify/Product/1",
                        "variants": {"pageInfo": {"hasNextPage": True}, "nodes": []},
                    }
                }
            },
        )

    client, config = make_client(settings, master_key, grant_or(gql))
    await seed(config)
    with pytest.raises(ShopifyGraphQLError):
        await client.get_product_variants("gid://shopify/Product/1")


AUTH = AuthorizedOrder(order=make_order(phone="+919999999999"), verified_phone="+919999999999")
OLD, NEW = "gid://shopify/ProductVariant/1", "gid://shopify/ProductVariant/2"


class _Edit:
    """Scripted Shopify responding to the four order-edit mutations; records each call."""

    def __init__(
        self,
        *,
        total: str = "1099.00",
        begin_lines: list[dict] | None = None,
        add_errors: list[dict] | None = None,
        commit_errors: list[dict] | None = None,
    ) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.total = total
        self.begin_lines = (
            begin_lines
            if begin_lines is not None
            else [
                {"id": "gid://shopify/CalculatedLineItem/7", "quantity": 1, "variant": {"id": OLD}}
            ]
        )
        self.add_errors = add_errors or []
        self.commit_errors = commit_errors or []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        q = body["query"]
        name = next(
            n
            for n in (
                "orderEditBegin",
                "orderEditAddVariant",
                "orderEditSetQuantity",
                "orderEditCommit",
            )
            if n in q
        )
        self.calls.append((name, body["variables"]))
        if name == "orderEditBegin":
            data = {
                "orderEditBegin": {
                    "calculatedOrder": {
                        "id": "gid://shopify/CalculatedOrder/1",
                        "lineItems": {"nodes": self.begin_lines},
                    },
                    "userErrors": [],
                }
            }
        elif name == "orderEditAddVariant":
            data = {"orderEditAddVariant": {"userErrors": self.add_errors}}
        elif name == "orderEditSetQuantity":
            data = {
                "orderEditSetQuantity": {
                    "calculatedOrder": {
                        "totalPriceSet": {
                            "shopMoney": {"amount": self.total, "currencyCode": "INR"}
                        }
                    },
                    "userErrors": [],
                }
            }
        else:
            data = {
                "orderEditCommit": {
                    "order": {"id": AUTH.order.gid},
                    "userErrors": self.commit_errors,
                }
            }
        return httpx.Response(200, json={"data": data})


async def _client(settings, master_key, edit: _Edit):
    client, config = make_client(settings, master_key, grant_or(edit))
    await seed(config)
    return client


async def test_edit_runs_begin_add_set_zero_restock_commit_in_order(settings, master_key) -> None:
    edit = _Edit()
    client = await _client(settings, master_key, edit)
    await client.edit_order_variant(
        AUTH,
        old_variant_gid=OLD,
        new_variant_gid=NEW,
        quantity=2,
        expected_total=Money("1099.00", "INR"),
    )
    assert [n for n, _ in edit.calls] == [
        "orderEditBegin",
        "orderEditAddVariant",
        "orderEditSetQuantity",
        "orderEditCommit",
    ]
    v = dict(edit.calls)
    assert v["orderEditBegin"] == {"id": AUTH.order.gid}
    assert v["orderEditAddVariant"] == {
        "id": "gid://shopify/CalculatedOrder/1",
        "variantId": NEW,
        "quantity": 2,
    }
    assert v["orderEditSetQuantity"] == {
        "id": "gid://shopify/CalculatedOrder/1",
        "lineItemId": "gid://shopify/CalculatedLineItem/7",
        "quantity": 0,
        "restock": True,
    }
    assert v["orderEditCommit"]["notify"] is False


async def test_total_change_aborts_before_commit(settings, master_key) -> None:
    edit = _Edit(total="1199.00")
    client = await _client(settings, master_key, edit)
    with pytest.raises(SizeEditError) as err:
        await client.edit_order_variant(
            AUTH,
            old_variant_gid=OLD,
            new_variant_gid=NEW,
            quantity=1,
            expected_total=Money("1099.00", "INR"),
        )
    assert err.value.reason == "total_changed"
    assert "orderEditCommit" not in [n for n, _ in edit.calls]


async def test_unknown_old_variant_is_line_not_found_and_nothing_added(
    settings, master_key
) -> None:
    edit = _Edit(
        begin_lines=[
            {
                "id": "gid://shopify/CalculatedLineItem/7",
                "quantity": 1,
                "variant": {"id": "gid://shopify/ProductVariant/99"},
            }
        ]
    )
    client = await _client(settings, master_key, edit)
    with pytest.raises(SizeEditError) as err:
        await client.edit_order_variant(
            AUTH,
            old_variant_gid=OLD,
            new_variant_gid=NEW,
            quantity=1,
            expected_total=Money("1099.00", "INR"),
        )
    assert err.value.reason == "line_not_found"
    assert [n for n, _ in edit.calls] == ["orderEditBegin"]


async def test_two_lines_with_the_same_variant_are_ambiguous(settings, master_key) -> None:
    line = {"id": "gid://shopify/CalculatedLineItem/7", "quantity": 1, "variant": {"id": OLD}}
    edit = _Edit(begin_lines=[line, {**line, "id": "gid://shopify/CalculatedLineItem/8"}])
    client = await _client(settings, master_key, edit)
    with pytest.raises(SizeEditError) as err:
        await client.edit_order_variant(
            AUTH,
            old_variant_gid=OLD,
            new_variant_gid=NEW,
            quantity=1,
            expected_total=Money("1099.00", "INR"),
        )
    assert err.value.reason == "ambiguous_line"


async def test_user_errors_raise_graphql_error_and_stop(settings, master_key) -> None:
    edit = _Edit(add_errors=[{"message": "Variant is out of stock"}])
    client = await _client(settings, master_key, edit)
    with pytest.raises(ShopifyGraphQLError):
        await client.edit_order_variant(
            AUTH,
            old_variant_gid=OLD,
            new_variant_gid=NEW,
            quantity=1,
            expected_total=Money("1099.00", "INR"),
        )
    assert [n for n, _ in edit.calls] == ["orderEditBegin", "orderEditAddVariant"]


async def test_commit_user_errors_raise(settings, master_key) -> None:
    edit = _Edit(commit_errors=[{"message": "Cannot edit a fulfilled order"}])
    client = await _client(settings, master_key, edit)
    with pytest.raises(ShopifyGraphQLError):
        await client.edit_order_variant(
            AUTH,
            old_variant_gid=OLD,
            new_variant_gid=NEW,
            quantity=1,
            expected_total=Money("1099.00", "INR"),
        )
