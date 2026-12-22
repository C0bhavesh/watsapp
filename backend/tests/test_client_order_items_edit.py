"""Client-level tests for the atomic admin order-items edit session (new feature).

``ShopifyClient.edit_order_items`` drives the Admin API 2026-07 order-edit chain
(orderEditBegin -> per-op mutations -> orderEditCommit) as ONE atomic session: nothing is
committed unless every pre-commit step succeeds. These tests exercise it against a scripted
MockTransport that dispatches on the mutation name in the request body (the same pattern as
test_client_graphql.py), so the whole begin/apply/commit ordering is verified without a live
store. The two NEW mutations (orderEditAddLineItemDiscount, orderEditAddCustomItem) are
validated here ONLY against this fake -- their field shapes must still be checked against the
live Shopify schema before release.
"""

import json

import httpx
import pytest

from app.shopify.errors import ShopifyUserError, SizeEditError
from app.shopify.models import AuthorizedOrder, LineAdd, LineEdit, Money, Order

from .test_client_graphql import grant_or, make_client, seed

ORDER_GID = "gid://shopify/Order/5001"
CALC_ID = "gid://shopify/CalculatedOrder/1"
OLD_VARIANT = "gid://shopify/ProductVariant/100"
NEW_VARIANT = "gid://shopify/ProductVariant/200"
OTHER_VARIANT = "gid://shopify/ProductVariant/300"
CALC_LINE_A = "gid://shopify/CalculatedLineItem/7"
CALC_LINE_B = "gid://shopify/CalculatedLineItem/8"
ADDED_LINE = "gid://shopify/CalculatedLineItem/99"


def _auth() -> AuthorizedOrder:
    order = Order(
        gid=ORDER_GID,
        name="tavas5001",
        email=None,
        phone="+919876500050",
        shipping_phone=None,
        billing_phone=None,
        financial_status="pending",
        fulfillment_status=None,
        cancelled_at=None,
        tags=(),
        payment_gateway_names=("Cash on Delivery (COD)",),
        total=Money(amount="1000.00", currency="INR"),
        customer_locale="en",
    )
    return AuthorizedOrder(order=order, verified_phone="+919876500050")


class _Session:
    """Scripted order-edit transport. Records each mutation name + variables, returns a
    calculated total that defaults to ``totals`` fed in sequence per mutation (so a test can
    assert the running total). Any step can be forced to fail with a userError or raise."""

    def __init__(
        self,
        *,
        begin_lines: list[dict] | None = None,
        begin_total: str | None = "1000.00",
        fail_on: str | None = None,
        fail_user_errors: list[str] | None = None,
        adjusted_total: str | None = None,
        drop_total_on: str | None = None,
    ) -> None:
        # The total the discount/custom step reports back. Defaulting it to the target (per test)
        # models the realistic case where the adjustment lands the total exactly on the target; a
        # test can override it to simulate tax/shipping pushing the staged total off the target.
        self.adjusted_total = adjusted_total
        # Name of a step whose response OMITS the running total (Shopify returned no totalPriceSet),
        # so the client must treat the latest total as UNKNOWN rather than silently reusing a stale
        # one (item 1). The dropped step's ``calculatedOrder`` has no ``totalPriceSet``.
        self.drop_total_on = drop_total_on
        self.begin_lines = (
            begin_lines
            if begin_lines is not None
            else [
                {
                    "id": CALC_LINE_A,
                    "quantity": 1,
                    "variant": {"id": OLD_VARIANT},
                    "originalUnitPriceSet": {"shopMoney": {"amount": "1000.00"}},
                }
            ]
        )
        self.begin_total = begin_total
        self.fail_on = fail_on
        self.fail_user_errors = fail_user_errors or ["rejected"]
        self.calls: list[tuple[str, dict]] = []
        self.committed = False

    def _total(self, amount: str) -> dict:
        return {"totalPriceSet": {"shopMoney": {"amount": amount, "currencyCode": "INR"}}}

    def _calc(self, name: str, amount: str) -> dict:
        """The ``calculatedOrder`` payload for a step -- its running total, UNLESS this step is the
        one scripted to drop its total, in which case it has no ``totalPriceSet`` (unknown)."""
        return {} if name == self.drop_total_on else self._total(amount)

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        query = body["query"]
        variables = body.get("variables") or {}
        name = next(
            n
            for n in (
                "orderEditBegin",
                "orderEditAddVariant",
                "orderEditSetQuantity",
                "orderEditAddLineItemDiscount",
                "orderEditAddCustomItem",
                "orderEditCommit",
            )
            if n in query
        )
        self.calls.append((name, variables))
        ue: list[dict] = []
        if name == self.fail_on:
            ue = [{"message": m} for m in self.fail_user_errors]
        if name == "orderEditBegin":
            calc_order: dict = {"id": CALC_ID, "lineItems": {"nodes": self.begin_lines}}
            # begin_total None models Shopify returning no running total (so current_total is None).
            if self.begin_total is not None:
                calc_order.update(self._total(self.begin_total))
            node = {"calculatedOrder": calc_order, "userErrors": ue}
            return httpx.Response(200, json={"data": {"orderEditBegin": node}})
        if name == "orderEditAddVariant":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "orderEditAddVariant": {
                            "calculatedLineItem": {"id": ADDED_LINE},
                            "calculatedOrder": self._calc(name, "1200.00"),
                            "userErrors": ue,
                        }
                    }
                },
            )
        if name == "orderEditSetQuantity":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "orderEditSetQuantity": {
                            "calculatedOrder": self._calc(name, "900.00"),
                            "userErrors": ue,
                        }
                    }
                },
            )
        if name == "orderEditAddLineItemDiscount":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "orderEditAddLineItemDiscount": {
                            "calculatedOrder": self._calc(name, self.adjusted_total or "800.00"),
                            "userErrors": ue,
                        }
                    }
                },
            )
        if name == "orderEditAddCustomItem":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "orderEditAddCustomItem": {
                            "calculatedOrder": self._calc(name, self.adjusted_total or "1100.00"),
                            "userErrors": ue,
                        }
                    }
                },
            )
        # commit
        if not ue:
            self.committed = True
        return httpx.Response(
            200,
            json={"data": {"orderEditCommit": {"order": {"id": ORDER_GID}, "userErrors": ue}}},
        )


def _names(session: _Session) -> list[str]:
    return [n for n, _ in session.calls]


async def test_quantity_change_commits_set_quantity(settings, master_key) -> None:
    session = _Session()
    client, config = make_client(settings, master_key, grant_or(session.handler))
    await seed(config)
    await client.edit_order_items(
        _auth(),
        line_edits=[LineEdit(variant_gid=OLD_VARIANT, new_variant_gid=None, quantity=3)],
        additions=[],
        target_total=None,
    )
    assert _names(session) == ["orderEditBegin", "orderEditSetQuantity", "orderEditCommit"]
    assert session.committed is True
    _, setq = session.calls[1]
    assert setq["lineItemId"] == CALC_LINE_A
    assert setq["quantity"] == 3


async def test_remove_line_sets_quantity_zero(settings, master_key) -> None:
    session = _Session()
    client, config = make_client(settings, master_key, grant_or(session.handler))
    await seed(config)
    await client.edit_order_items(
        _auth(),
        line_edits=[LineEdit(variant_gid=OLD_VARIANT, new_variant_gid=None, quantity=0)],
        additions=[],
        target_total=None,
    )
    _, setq = session.calls[1]
    assert setq["quantity"] == 0
    assert session.committed is True


async def test_removal_without_target_adds_no_adjustment(settings, master_key) -> None:
    # Owner option 2: with NO target sent, a cheaper edit (a line removed) must NOT hold the old
    # total -- the server adds no discount / custom "Price adjustment" line; the total just follows
    # the items. Server stays authoritative: no target in -> no adjustment out.
    session = _Session()
    client, config = make_client(settings, master_key, grant_or(session.handler))
    await seed(config)
    await client.edit_order_items(
        _auth(),
        line_edits=[LineEdit(variant_gid=OLD_VARIANT, new_variant_gid=None, quantity=0)],
        additions=[],
        target_total=None,
    )
    names = _names(session)
    assert "orderEditAddLineItemDiscount" not in names
    assert "orderEditAddCustomItem" not in names
    assert session.committed is True


async def test_variant_swap_adds_new_then_zeroes_old(settings, master_key) -> None:
    session = _Session()
    client, config = make_client(settings, master_key, grant_or(session.handler))
    await seed(config)
    await client.edit_order_items(
        _auth(),
        line_edits=[LineEdit(variant_gid=OLD_VARIANT, new_variant_gid=NEW_VARIANT, quantity=1)],
        additions=[],
        target_total=None,
    )
    assert _names(session) == [
        "orderEditBegin",
        "orderEditAddVariant",
        "orderEditSetQuantity",
        "orderEditCommit",
    ]
    _, add = session.calls[1]
    assert add["variantId"] == NEW_VARIANT and add["quantity"] == 1
    _, setq = session.calls[2]
    assert setq["lineItemId"] == CALC_LINE_A and setq["quantity"] == 0
    assert session.committed is True


async def test_add_product_adds_variant(settings, master_key) -> None:
    session = _Session()
    client, config = make_client(settings, master_key, grant_or(session.handler))
    await seed(config)
    await client.edit_order_items(
        _auth(),
        line_edits=[],
        additions=[LineAdd(variant_gid=OTHER_VARIANT, quantity=2)],
        target_total=None,
    )
    assert _names(session) == ["orderEditBegin", "orderEditAddVariant", "orderEditCommit"]
    _, add = session.calls[1]
    assert add["variantId"] == OTHER_VARIANT and add["quantity"] == 2
    assert session.committed is True


async def test_lower_total_applies_line_item_discount(settings, master_key) -> None:
    # begin total 1000; target 700 -> discount 300 on the (only, active) line, landing total on 700.
    session = _Session(adjusted_total="700.00")
    client, config = make_client(settings, master_key, grant_or(session.handler))
    await seed(config)
    await client.edit_order_items(
        _auth(),
        line_edits=[],
        additions=[],
        target_total=Money(amount="700.00", currency="INR"),
    )
    assert "orderEditAddLineItemDiscount" in _names(session)
    _, disc = next(c for c in session.calls if c[0] == "orderEditAddLineItemDiscount")
    assert disc["lineItemId"] == CALC_LINE_A
    assert disc["discount"]["fixedValue"]["amount"] == "300.00"
    assert disc["discount"]["fixedValue"]["currencyCode"] == "INR"
    assert session.committed is True


async def test_raise_total_adds_custom_item(settings, master_key) -> None:
    # begin total 1000; target 1250 -> custom "Price adjustment" line of 250, landing total on 1250.
    session = _Session(adjusted_total="1250.00")
    client, config = make_client(settings, master_key, grant_or(session.handler))
    await seed(config)
    await client.edit_order_items(
        _auth(),
        line_edits=[],
        additions=[],
        target_total=Money(amount="1250.00", currency="INR"),
    )
    assert "orderEditAddCustomItem" in _names(session)
    _, item = next(c for c in session.calls if c[0] == "orderEditAddCustomItem")
    assert item["price"]["amount"] == "250.00"
    assert item["quantity"] == 1
    # a pure total-delta line carries no tax and no shipping (fix B)
    assert item["taxable"] is False
    assert item["requiresShipping"] is False
    assert session.committed is True


async def test_staged_total_off_target_aborts_before_commit(settings, master_key) -> None:
    """Tax/shipping pushes the staged total off the target after the custom line -> abort, nothing
    committed (fix B). target 1250 but the session reports 1300 after the adjustment."""
    session = _Session(adjusted_total="1300.00")
    client, config = make_client(settings, master_key, grant_or(session.handler))
    await seed(config)
    with pytest.raises(SizeEditError) as e:
        await client.edit_order_items(
            _auth(),
            line_edits=[],
            additions=[],
            target_total=Money(amount="1250.00", currency="INR"),
        )
    assert e.value.reason == "total_mismatch"
    assert session.committed is False
    assert "orderEditCommit" not in _names(session)


async def test_discount_exceeding_host_line_aborts_before_commit(settings, master_key) -> None:
    """A lowering target below what a single line can discount is refused before any mutation: the
    only line's subtotal is 1000, so a target of 50 would need a 950 discount on it -- allowed; but
    with the line removed there is no host. Here the host subtotal (1000) < needed 1500 discount
    for target -500 is impossible anyway; model it as target 1000-(-> delta needs > subtotal)."""
    # begin total 1000 on a single line with unit price 1000 qty 1 -> host subtotal 1000.
    # target 1 -> discount 999 <= 1000, allowed. target below 0 is rejected upstream, so model the
    # exceed case with a cheaper host: unit price 100, qty 1 -> subtotal 100; target 1 -> 999 > 100.
    session = _Session(
        begin_lines=[
            {
                "id": CALC_LINE_A,
                "quantity": 1,
                "variant": {"id": OLD_VARIANT},
                "originalUnitPriceSet": {"shopMoney": {"amount": "100.00"}},
            }
        ],
        begin_total="1000.00",
    )
    client, config = make_client(settings, master_key, grant_or(session.handler))
    await seed(config)
    with pytest.raises(SizeEditError) as e:
        await client.edit_order_items(
            _auth(),
            line_edits=[],
            additions=[],
            target_total=Money(amount="1.00", currency="INR"),
        )
    assert e.value.reason == "discount_exceeds_line"
    assert session.committed is False
    assert "orderEditAddLineItemDiscount" not in _names(session)


async def test_target_with_no_running_total_aborts_total_unknown(settings, master_key) -> None:
    # begin returns no running total -> a target cannot be applied OR verified -> abort, nothing
    # committed (item 3). Would otherwise commit the item ops without the target.
    session = _Session(begin_total=None)
    client, config = make_client(settings, master_key, grant_or(session.handler))
    await seed(config)
    with pytest.raises(SizeEditError) as e:
        await client.edit_order_items(
            _auth(),
            line_edits=[],
            additions=[],
            target_total=Money(amount="700.00", currency="INR"),
        )
    assert e.value.reason == "total_unknown"
    assert session.committed is False
    assert "orderEditCommit" not in _names(session)


async def test_adjustment_step_without_running_total_aborts_total_unknown(
    settings, master_key
) -> None:
    # The discount step reports back NO running total -> the latest total is UNKNOWN, so the
    # pre-commit target check cannot be trusted. Must abort total_unknown, nothing committed (item
    # 1) -- never silently reuse the stale pre-adjustment total and commit.
    session = _Session(drop_total_on="orderEditAddLineItemDiscount")
    client, config = make_client(settings, master_key, grant_or(session.handler))
    await seed(config)
    with pytest.raises(SizeEditError) as e:
        await client.edit_order_items(
            _auth(),
            line_edits=[],
            additions=[],
            target_total=Money(amount="700.00", currency="INR"),
        )
    assert e.value.reason == "total_unknown"
    assert session.committed is False
    assert "orderEditCommit" not in _names(session)


async def test_custom_item_step_without_running_total_aborts_total_unknown(
    settings, master_key
) -> None:
    # Same for the raising path: the custom-item step drops its total -> total_unknown, no commit.
    session = _Session(drop_total_on="orderEditAddCustomItem")
    client, config = make_client(settings, master_key, grant_or(session.handler))
    await seed(config)
    with pytest.raises(SizeEditError) as e:
        await client.edit_order_items(
            _auth(),
            line_edits=[],
            additions=[],
            target_total=Money(amount="1250.00", currency="INR"),
        )
    assert e.value.reason == "total_unknown"
    assert session.committed is False
    assert "orderEditCommit" not in _names(session)


async def test_intermediate_step_without_running_total_aborts_total_unknown(
    settings, master_key
) -> None:
    # An ADDITION step drops its total, with a target set -> after the item ops the latest total
    # is unknown, so the target can't be applied or verified -> total_unknown, nothing committed.
    session = _Session(drop_total_on="orderEditAddVariant")
    client, config = make_client(settings, master_key, grant_or(session.handler))
    await seed(config)
    with pytest.raises(SizeEditError) as e:
        await client.edit_order_items(
            _auth(),
            line_edits=[],
            additions=[LineAdd(variant_gid=OTHER_VARIANT, quantity=1)],
            target_total=Money(amount="700.00", currency="INR"),
        )
    assert e.value.reason == "total_unknown"
    assert session.committed is False
    assert "orderEditCommit" not in _names(session)


async def test_non_numeric_staged_total_maps_to_total_unknown(settings, master_key) -> None:
    # A malformed amount from Shopify (not a decimal) must become SizeEditError("total_unknown")
    # (-> 422), never an uncaught InvalidOperation 500 (item 2).
    session = _Session(begin_total="not-a-number")
    client, config = make_client(settings, master_key, grant_or(session.handler))
    await seed(config)
    with pytest.raises(SizeEditError) as e:
        await client.edit_order_items(
            _auth(),
            line_edits=[],
            additions=[],
            target_total=Money(amount="700.00", currency="INR"),
        )
    assert e.value.reason == "total_unknown"
    assert session.committed is False


async def test_non_numeric_target_total_maps_to_total_unknown(settings, master_key) -> None:
    # A malformed TARGET amount is likewise a clean total_unknown (-> 422), not a 500 (item 2).
    session = _Session()
    client, config = make_client(settings, master_key, grant_or(session.handler))
    await seed(config)
    with pytest.raises(SizeEditError) as e:
        await client.edit_order_items(
            _auth(),
            line_edits=[],
            additions=[],
            target_total=Money(amount="not-a-number", currency="INR"),
        )
    assert e.value.reason == "total_unknown"
    assert session.committed is False


async def test_sub_paisa_total_drift_is_tolerated_and_commits(settings, master_key) -> None:
    # A <= 0.01 rounding drift between staged and target is tolerated (item 3): target 700.00, the
    # adjustment lands on 700.01 -> still commits.
    session = _Session(adjusted_total="700.01")
    client, config = make_client(settings, master_key, grant_or(session.handler))
    await seed(config)
    await client.edit_order_items(
        _auth(),
        line_edits=[],
        additions=[],
        target_total=Money(amount="700.00", currency="INR"),
    )
    assert session.committed is True


async def test_total_mismatch_message_names_staged_and_target(settings, master_key) -> None:
    session = _Session(adjusted_total="1300.00")
    client, config = make_client(settings, master_key, grant_or(session.handler))
    await seed(config)
    with pytest.raises(SizeEditError) as e:
        await client.edit_order_items(
            _auth(),
            line_edits=[],
            additions=[],
            target_total=Money(amount="1250.00", currency="INR"),
        )
    assert e.value.reason == "total_mismatch"
    # the detail names the staged vs target amounts so the admin sees why
    assert "1300.00" in (e.value.detail or "")
    assert "1250.00" in (e.value.detail or "")


async def test_currency_mismatch_aborts_before_commit(settings, master_key) -> None:
    session = _Session()
    client, config = make_client(settings, master_key, grant_or(session.handler))
    await seed(config)
    with pytest.raises(SizeEditError) as e:
        await client.edit_order_items(
            _auth(),
            line_edits=[],
            additions=[],
            target_total=Money(amount="700.00", currency="USD"),
        )
    assert e.value.reason == "currency_mismatch"
    assert session.committed is False


async def test_target_equal_to_total_applies_no_adjustment(settings, master_key) -> None:
    session = _Session()
    client, config = make_client(settings, master_key, grant_or(session.handler))
    await seed(config)
    await client.edit_order_items(
        _auth(),
        line_edits=[],
        additions=[],
        target_total=Money(amount="1000.00", currency="INR"),
    )
    assert _names(session) == ["orderEditBegin", "orderEditCommit"]
    assert session.committed is True


async def test_missing_old_line_aborts_before_commit(settings, master_key) -> None:
    session = _Session()
    client, config = make_client(settings, master_key, grant_or(session.handler))
    await seed(config)
    with pytest.raises(SizeEditError) as e:
        await client.edit_order_items(
            _auth(),
            line_edits=[
                LineEdit(variant_gid=OTHER_VARIANT, new_variant_gid=None, quantity=2)
            ],  # not on the order
            additions=[],
            target_total=None,
        )
    assert e.value.reason == "line_not_found"
    assert session.committed is False
    assert "orderEditCommit" not in _names(session)


async def test_ambiguous_old_line_aborts_before_commit(settings, master_key) -> None:
    session = _Session(
        begin_lines=[
            {
                "id": CALC_LINE_A,
                "quantity": 1,
                "variant": {"id": OLD_VARIANT},
                "originalUnitPriceSet": {"shopMoney": {"amount": "1000.00"}},
            },
            {
                "id": CALC_LINE_B,
                "quantity": 1,
                "variant": {"id": OLD_VARIANT},
                "originalUnitPriceSet": {"shopMoney": {"amount": "1000.00"}},
            },
        ]
    )
    client, config = make_client(settings, master_key, grant_or(session.handler))
    await seed(config)
    with pytest.raises(SizeEditError) as e:
        await client.edit_order_items(
            _auth(),
            line_edits=[LineEdit(variant_gid=OLD_VARIANT, new_variant_gid=None, quantity=2)],
            additions=[],
            target_total=None,
        )
    assert e.value.reason == "ambiguous_line"
    assert session.committed is False


async def test_mid_session_user_error_commits_nothing(settings, master_key) -> None:
    """A userError on a mid-session mutation aborts the whole edit -- commit never runs."""
    session = _Session(fail_on="orderEditSetQuantity", fail_user_errors=["qty rejected"])
    client, config = make_client(settings, master_key, grant_or(session.handler))
    await seed(config)
    with pytest.raises(ShopifyUserError):
        await client.edit_order_items(
            _auth(),
            line_edits=[LineEdit(variant_gid=OLD_VARIANT, new_variant_gid=None, quantity=3)],
            additions=[],
            target_total=None,
        )
    assert session.committed is False
    assert "orderEditCommit" not in _names(session)


async def test_commit_notify_customer_is_false(settings, master_key) -> None:
    session = _Session()
    client, config = make_client(settings, master_key, grant_or(session.handler))
    await seed(config)
    await client.edit_order_items(
        _auth(),
        line_edits=[LineEdit(variant_gid=OLD_VARIANT, new_variant_gid=None, quantity=2)],
        additions=[],
        target_total=None,
    )
    _, commit = next(c for c in session.calls if c[0] == "orderEditCommit")
    assert commit["notify"] is False
