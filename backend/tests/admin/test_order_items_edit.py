"""Admin editable Order Items panel (NEW feature): edit products + amount via Shopify order editing.

The endpoint re-fetches the order LIVE, ownership-checks it against the thread's phone, refuses a
cancelled/already-dispatched order, validates every variant id against the order's own product or a
chosen product, validates quantities and the target amount, and applies the WHOLE edit atomically
through ``ShopifyClient.edit_order_items`` (begin -> ops -> commit). The local mirror is refreshed
only after Shopify confirms. No LLM; deterministic admin action; no customer notice.
"""

import asyncio
import logging
from dataclasses import replace

from fastapi.testclient import TestClient

from app.deps import get_container
from app.shopify.errors import (
    ShopifyGraphQLError,
    ShopifyThrottled,
    ShopifyUnavailable,
    ShopifyUserError,
    SizeEditError,
)
from app.shopify.models import (
    LineItem,
    Money,
    Order,
    Product,
    ProductVariantInfo,
)

ADMIN_PW = "test-admin-pass"
THREAD_PHONE = "+919876500050"
ORDER_GID = "gid://shopify/Order/90001"
ORDER_NAME = "tavas9001"

PROD_A = "gid://shopify/Product/1"
VAR_A_S = "gid://shopify/ProductVariant/11"  # on the order
VAR_A_L = "gid://shopify/ProductVariant/12"  # same product, swap target
PROD_B = "gid://shopify/Product/2"
VAR_B = "gid://shopify/ProductVariant/21"  # a different product to add


def login(client: TestClient) -> None:
    r = client.post("/admin/login", json={"password": ADMIN_PW})
    assert r.status_code == 200, r.text


def _line() -> LineItem:
    return LineItem(
        title="Kurti",
        quantity=1,
        variant_title="Black / S",
        price=Money(amount="1000.00", currency="INR"),
        gid="gid://shopify/LineItem/501",
        variant_gid=VAR_A_S,
        product_gid=PROD_A,
        current_quantity=1,
    )


def _order(
    *,
    phone: str = THREAD_PHONE,
    cancelled_at: str | None = None,
    fulfillment_status: str | None = None,
    line_items: tuple[LineItem, ...] | None = None,
    total: Money | None = None,
) -> Order:
    return Order(
        gid=ORDER_GID,
        name=ORDER_NAME,
        email=None,
        phone=phone,
        shipping_phone=None,
        billing_phone=None,
        financial_status="pending",
        fulfillment_status=fulfillment_status,
        cancelled_at=cancelled_at,
        tags=(),
        payment_gateway_names=("Cash on Delivery (COD)",),
        total=Money(amount="1000.00", currency="INR") if total is None else total,
        customer_locale="en",
        line_items=(_line(),) if line_items is None else line_items,
    )


def _variants_a() -> list[ProductVariantInfo]:
    return [
        ProductVariantInfo(
            gid=VAR_A_S,
            title="Black / S",
            price="1000.00",
            selected_options=(("Color", "Black"), ("Size", "S")),
            available_for_sale=True,
        ),
        ProductVariantInfo(
            gid=VAR_A_L,
            title="Black / L",
            price="1000.00",
            selected_options=(("Color", "Black"), ("Size", "L")),
            available_for_sale=False,  # out of stock -> still swappable (no stock check)
        ),
    ]


def _variants_b() -> list[ProductVariantInfo]:
    return [
        ProductVariantInfo(
            gid=VAR_B,
            title="Red / M",
            price="500.00",
            selected_options=(("Color", "Red"), ("Size", "M")),
            available_for_sale=True,
        )
    ]


class FakeShopify:
    """Structural stand-in for ShopifyClient covering resolver + items-edit calls."""

    def __init__(self, order: Order | None, *, edit_error: Exception | None = None) -> None:
        self._order = order
        self.edit_error = edit_error
        self.variants = {PROD_A: _variants_a(), PROD_B: _variants_b()}
        self.product_status = {PROD_A: "ACTIVE", PROD_B: "ACTIVE"}
        self.edit_calls: list[dict[str, object]] = []
        self.get_order_calls = 0

    async def get_order(self, gid: str) -> Order | None:
        self.get_order_calls += 1
        return self._order if self._order is not None and self._order.gid == gid else None

    async def find_order_by_name(self, raw_name: str) -> Order | None:
        from app.shopify.models import normalize_order_name

        if self._order is not None and normalize_order_name(raw_name) == self._order.name:
            return self._order
        return None

    async def find_customer_orders_by_phone(self, phone_e164: str) -> list[Order]:
        return []

    async def get_product_variants(self, product_gid: str) -> list[ProductVariantInfo]:
        return self.variants.get(product_gid, [])

    async def get_product_status(self, product_gid: str) -> str | None:
        return self.product_status.get(product_gid)

    async def search_products(self, query: str, limit: int = 5) -> list[Product] | None:
        if not query.strip():
            return None
        return [
            Product(
                gid=PROD_B,
                title="Red Kurti",
                handle="red-kurti",
                price=Money(amount="500.00", currency="INR"),
                available=True,
                product_type="Kurti",
                tags=(),
            )
        ]

    async def edit_order_items(
        self,
        auth: object,
        *,
        line_edits: object,
        additions: object,
        target_total: object,
        note: str = "",
    ) -> Money | None:
        self.edit_calls.append(
            {"line_edits": line_edits, "additions": additions, "target_total": target_total}
        )
        if self.edit_error is not None:
            raise self.edit_error
        assert self._order is not None
        if isinstance(target_total, Money):
            self._order = replace(self._order, total=target_total)
        return self._order.total


def _thread_for(phone: str) -> int:
    return asyncio.run(get_container().conversations.get_or_create(phone))


def _install(order: Order | None, **kwargs: object) -> FakeShopify:
    fake = FakeShopify(order, **kwargs)  # type: ignore[arg-type]
    get_container().shopify = fake  # type: ignore[assignment]
    return fake


def _post(client: TestClient, tid: int, **body: object) -> object:
    return client.post(f"/admin/orders/{ORDER_NAME}/items", json={"thread_id": tid, **body})


# --------------------------------------------------------------------------- auth / lookup


def test_endpoints_require_auth(client: TestClient) -> None:
    assert client.get(f"/admin/orders/{ORDER_NAME}/items?thread_id=1").status_code == 401
    assert (
        client.post(f"/admin/orders/{ORDER_NAME}/items", json={"thread_id": 1}).status_code == 401
    )


def test_unknown_thread_returns_404(client: TestClient) -> None:
    login(client)
    _install(_order())
    r = _post(client, 999999, line_edits=[{"line_index": 1, "quantity": 2}])
    assert r.status_code == 404


def test_order_not_owned_by_thread_returns_404(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    _install(_order(phone="+918888888888"))
    r = _post(client, tid, line_edits=[{"line_index": 1, "quantity": 2}])
    assert r.status_code == 404


# --------------------------------------------------------------------------- GET dialog


def test_get_dialog_lists_lines_variants_and_total(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    _install(_order())
    r = client.get(f"/admin/orders/{ORDER_NAME}/items?thread_id={tid}")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["editable"] is True
    assert body["total_amount"] == "1000.00"
    assert body["total_currency"] == "INR"
    assert len(body["lines"]) == 1
    line = body["lines"][0]
    assert line["index"] == 1
    assert line["variant_id"] == VAR_A_S
    assert line["quantity"] == 1
    # the product's variants are offered for the swap picker (both, incl. the out-of-stock one)
    swap_ids = {v["variant_id"] for v in line["variants"]}
    assert swap_ids == {VAR_A_S, VAR_A_L}


def test_get_dialog_marks_cancelled_order_not_editable(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    _install(_order(cancelled_at="2026-12-01T00:00:00Z"))
    r = client.get(f"/admin/orders/{ORDER_NAME}/items?thread_id={tid}")
    assert r.status_code == 200, r.text
    assert r.json()["editable"] is False


# --------------------------------------------------------------------------- refusals (409)


def test_cancelled_order_refuses_edit_409(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order(cancelled_at="2026-12-01T00:00:00Z"))
    r = _post(client, tid, line_edits=[{"line_index": 1, "quantity": 2}])
    assert r.status_code == 409, r.text
    assert fake.edit_calls == []


def test_dispatched_order_refuses_edit_409(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order(fulfillment_status="fulfilled"))
    r = _post(client, tid, line_edits=[{"line_index": 1, "quantity": 2}])
    assert r.status_code == 409, r.text
    assert fake.edit_calls == []


# --------------------------------------------------------------------------- success paths


def test_quantity_change_builds_plan_and_refreshes_mirror(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order())
    r = _post(
        client, tid, line_edits=[{"line_index": 1, "expected_variant_id": VAR_A_S, "quantity": 3}]
    )
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is True
    assert len(fake.edit_calls) == 1
    edits = fake.edit_calls[0]["line_edits"]
    assert len(edits) == 1
    assert edits[0].variant_gid == VAR_A_S
    assert edits[0].new_variant_gid is None
    assert edits[0].quantity == 3
    assert fake.get_order_calls >= 1  # mirror refreshed from a fresh read
    mirrored = asyncio.run(get_container().ingest.get_mirrored_order(ORDER_GID))
    assert mirrored is not None


def test_remove_line_builds_zero_quantity_edit(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order())
    r = _post(
        client, tid, line_edits=[{"line_index": 1, "expected_variant_id": VAR_A_S, "quantity": 0}]
    )
    assert r.status_code == 200, r.text
    assert fake.edit_calls[0]["line_edits"][0].quantity == 0


def test_variant_swap_same_product_succeeds(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order())
    r = _post(
        client,
        tid,
        line_edits=[
            {
                "line_index": 1,
                "expected_variant_id": VAR_A_S,
                "new_variant_id": VAR_A_L,
                "quantity": 1,
            }
        ],
    )
    assert r.status_code == 200, r.text
    edit = fake.edit_calls[0]["line_edits"][0]
    assert edit.new_variant_gid == VAR_A_L


def test_add_product_succeeds(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order())
    r = _post(
        client,
        tid,
        additions=[{"product_id": PROD_B, "variant_id": VAR_B, "quantity": 2}],
    )
    assert r.status_code == 200, r.text
    adds = fake.edit_calls[0]["additions"]
    assert len(adds) == 1
    assert adds[0].variant_gid == VAR_B and adds[0].quantity == 2


def test_lower_total_passes_target(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order())
    r = _post(client, tid, target_total="700.00")
    assert r.status_code == 200, r.text
    assert fake.edit_calls[0]["target_total"] == Money(amount="700.00", currency="INR")


def test_raise_total_passes_target(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order())
    r = _post(client, tid, target_total="1250.00")
    assert r.status_code == 200, r.text
    assert fake.edit_calls[0]["target_total"] == Money(amount="1250.00", currency="INR")


def test_noop_edit_makes_no_shopify_call(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order())
    r = _post(client, tid)  # nothing to change
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is True
    assert fake.edit_calls == []  # no session opened
    assert fake.get_order_calls == 0  # no mirror read-back


def test_target_equal_to_current_total_is_noop(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order())
    r = _post(client, tid, target_total="1000.00")  # equals the live total
    assert r.status_code == 200, r.text
    assert fake.edit_calls == []


def test_unchanged_quantity_is_dropped_as_noop(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order())
    r = _post(client, tid, line_edits=[{"line_index": 1, "quantity": 1}])  # already qty 1
    assert r.status_code == 200, r.text
    assert fake.edit_calls == []


# --------------------------------------------------------------------------- validation (422)


def test_swap_to_foreign_variant_is_422(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order())
    r = _post(client, tid, line_edits=[{"line_index": 1, "new_variant_id": VAR_B, "quantity": 1}])
    assert r.status_code == 422, r.text
    assert fake.edit_calls == []


def test_add_variant_not_in_product_is_422(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order())
    r = _post(
        client,
        tid,
        additions=[{"product_id": PROD_B, "variant_id": VAR_A_S, "quantity": 1}],
    )
    assert r.status_code == 422, r.text
    assert fake.edit_calls == []


def test_swap_with_zero_quantity_is_422(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order())
    r = _post(client, tid, line_edits=[{"line_index": 1, "new_variant_id": VAR_A_L, "quantity": 0}])
    assert r.status_code == 422, r.text
    assert fake.edit_calls == []


def test_line_index_out_of_range_is_422(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order())
    r = _post(client, tid, line_edits=[{"line_index": 9, "quantity": 2}])
    assert r.status_code == 422, r.text
    assert fake.edit_calls == []


def test_quantity_over_cap_is_422(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order())
    r = _post(client, tid, line_edits=[{"line_index": 1, "quantity": 100000}])
    assert r.status_code == 422, r.text
    assert fake.edit_calls == []


def test_negative_target_total_is_422(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order())
    r = _post(client, tid, target_total="-5.00")
    assert r.status_code == 422, r.text
    assert fake.edit_calls == []


def test_too_many_decimals_target_total_is_422(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order())
    r = _post(client, tid, target_total="700.123")
    assert r.status_code == 422, r.text
    assert fake.edit_calls == []


def test_non_numeric_target_total_is_422(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order())
    r = _post(client, tid, target_total="NaN")
    assert r.status_code == 422, r.text
    assert fake.edit_calls == []


def test_target_total_out_of_bounds_is_422(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order())
    r = _post(client, tid, target_total="99999999999.00")
    assert r.status_code == 422, r.text
    assert fake.edit_calls == []


# --------------------------------------------------------- staleness / replay / active product


def test_stale_expected_variant_is_409(client: TestClient) -> None:
    # The dialog saw VAR_A_L on line 1, but the live order now holds VAR_A_S -> stale/replayed.
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order())
    r = _post(
        client,
        tid,
        line_edits=[{"line_index": 1, "expected_variant_id": VAR_A_L, "quantity": 3}],
    )
    assert r.status_code == 409, r.text
    assert fake.edit_calls == []


def test_matching_expected_variant_proceeds(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order())
    r = _post(
        client,
        tid,
        line_edits=[{"line_index": 1, "expected_variant_id": VAR_A_S, "quantity": 3}],
    )
    assert r.status_code == 200, r.text
    assert len(fake.edit_calls) == 1


def test_add_draft_product_is_422(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order())
    fake.product_status[PROD_B] = "DRAFT"  # draft -> never addable, even if variant matches
    r = _post(
        client,
        tid,
        additions=[{"product_id": PROD_B, "variant_id": VAR_B, "quantity": 1}],
    )
    assert r.status_code == 422, r.text
    assert fake.edit_calls == []


# ---------------------------------------------------------------- keep-total (hold after a swap)


def test_keep_total_honours_equal_target_with_item_change(client: TestClient) -> None:
    # Swap to a (hypothetically pricier) variant but HOLD the total at the current value: the equal
    # target must be PASSED to the client (not dropped) so a discount holds the total.
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order())
    r = _post(
        client,
        tid,
        line_edits=[
            {
                "line_index": 1,
                "expected_variant_id": VAR_A_S,
                "new_variant_id": VAR_A_L,
                "quantity": 1,
            }
        ],
        target_total="1000.00",  # equals current total
        keep_total=True,
    )
    assert r.status_code == 200, r.text
    assert fake.edit_calls[0]["target_total"] == Money(amount="1000.00", currency="INR")


def test_keep_total_with_no_item_changes_is_noop(client: TestClient) -> None:
    # keep_total=True but nothing else changed and the target equals the current total -> no-op,
    # no Shopify session opened (item 6).
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order())
    r = _post(client, tid, target_total="1000.00", keep_total=True)
    assert r.status_code == 200, r.text
    assert fake.edit_calls == []


def test_item_removal_without_target_does_not_hold_old_total(client: TestClient) -> None:
    # Owner option 2 / server-authoritative: a cheaper edit (line removed) sent with NO target must
    # reach Shopify with target_total=None, so the server adds no discount/custom line and the total
    # just follows the items. The server must never inject a hold of the old total.
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order())
    r = _post(
        client,
        tid,
        line_edits=[{"line_index": 1, "expected_variant_id": VAR_A_S, "quantity": 0}],
    )
    assert r.status_code == 200, r.text
    assert fake.edit_calls[0]["target_total"] is None


def test_equal_target_with_item_change_is_held_without_flag(client: TestClient) -> None:
    # Even without keep_total, an equal target alongside an item change is honoured (held), not
    # dropped -- otherwise a pricier swap would silently raise the total.
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order())
    r = _post(
        client,
        tid,
        line_edits=[
            {
                "line_index": 1,
                "expected_variant_id": VAR_A_S,
                "new_variant_id": VAR_A_L,
                "quantity": 1,
            }
        ],
        target_total="1000.00",
    )
    assert r.status_code == 200, r.text
    assert fake.edit_calls[0]["target_total"] == Money(amount="1000.00", currency="INR")


# --------------------------------------------------------------- Shopify error handling


def test_mid_session_user_error_commits_nothing_502(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    _install(_order(), edit_error=ShopifyUserError(["Line item quantity invalid"]))
    r = _post(
        client, tid, line_edits=[{"line_index": 1, "expected_variant_id": VAR_A_S, "quantity": 3}]
    )
    assert r.status_code == 502, r.text
    body = r.json()
    assert body["ok"] is False
    assert "Line item quantity invalid" in body["error"]  # userErrors are safe to show
    # nothing committed -> mirror never refreshed
    assert asyncio.run(get_container().ingest.get_mirrored_order(ORDER_GID)) is None


def test_top_level_graphql_error_not_leaked_502(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    _install(
        _order(),
        edit_error=ShopifyGraphQLError(["internal detail leak"], ("ACCESS_DENIED",)),
    )
    r = _post(
        client, tid, line_edits=[{"line_index": 1, "expected_variant_id": VAR_A_S, "quantity": 3}]
    )
    assert r.status_code == 502, r.text
    body = r.json()
    assert body["ok"] is False
    assert "internal" not in body["error"]


def test_self_check_size_edit_error_is_502_generic(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    _install(_order(), edit_error=SizeEditError("line_not_found"))
    r = _post(
        client, tid, line_edits=[{"line_index": 1, "expected_variant_id": VAR_A_S, "quantity": 3}]
    )
    assert r.status_code == 502, r.text
    assert r.json()["ok"] is False


def test_ambiguous_line_is_clear_422(client: TestClient) -> None:
    # Two order lines share a variant; editing one hits the client's ambiguous_line self-check.
    # That is a user-correctable condition, so it must surface as a clear 422, not a generic 502
    # (fix I).
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order(), edit_error=SizeEditError("ambiguous_line"))
    r = _post(
        client, tid, line_edits=[{"line_index": 1, "expected_variant_id": VAR_A_S, "quantity": 3}]
    )
    assert r.status_code == 422, r.text
    body = r.json()
    msg = body.get("detail", {}).get("error") if isinstance(body.get("detail"), dict) else body
    assert "ambiguous" in str(msg).lower()
    assert fake.edit_calls  # the session was attempted (the ambiguity is found inside it)


def test_discount_exceeds_line_is_clear_422(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    _install(_order(), edit_error=SizeEditError("discount_exceeds_line"))
    r = _post(client, tid, target_total="1.00")
    assert r.status_code == 422, r.text


def test_total_mismatch_422_shows_staged_vs_target_amounts(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    _install(
        _order(),
        edit_error=SizeEditError(
            "total_mismatch", "(the order would total 1300.00 INR, not 1250.00 INR)"
        ),
    )
    r = _post(client, tid, target_total="1250.00")
    assert r.status_code == 422, r.text
    body = r.json()
    msg = body["detail"]["error"] if isinstance(body.get("detail"), dict) else str(body)
    assert "1300.00" in msg and "1250.00" in msg


def test_total_unknown_is_clear_422(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    _install(_order(), edit_error=SizeEditError("total_unknown"))
    r = _post(client, tid, target_total="1250.00")
    assert r.status_code == 422, r.text


def test_throttle_reports_busy_503(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    _install(_order(), edit_error=ShopifyThrottled("cost throttle"))
    r = _post(
        client, tid, line_edits=[{"line_index": 1, "expected_variant_id": VAR_A_S, "quantity": 3}]
    )
    assert r.status_code == 503, r.text
    assert "busy" in r.json()["error"].lower()


def test_readback_failure_reports_saved_unconfirmed(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order())

    async def _boom(gid: str) -> Order | None:
        raise ShopifyUnavailable("read timeout")

    fake.get_order = _boom  # type: ignore[assignment]
    r = _post(
        client, tid, line_edits=[{"line_index": 1, "expected_variant_id": VAR_A_S, "quantity": 3}]
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["saved_unconfirmed"] is True
    # read-back failed -> the new total is UNKNOWN, reported as null, never a guess (fix D)
    assert body["new_total"] is None


# --------------------------------------------------------------------------- audit


def test_success_is_audited_without_pii(client: TestClient, caplog: object) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    _install(_order())
    with caplog.at_level(logging.INFO):  # type: ignore[attr-defined]
        r = _post(
            client,
            tid,
            line_edits=[{"line_index": 1, "expected_variant_id": VAR_A_S, "quantity": 3}],
        )
    assert r.status_code == 200, r.text
    lines = [rec.getMessage() for rec in caplog.records]  # type: ignore[attr-defined]
    audit = [m for m in lines if "order_items_update" in m and "success" in m]
    assert audit, lines
    # the audit line must not carry the customer's phone
    assert THREAD_PHONE not in " ".join(lines)


# --------------------------------------------------------------------------- product search


def test_product_search_returns_products_with_variants(client: TestClient) -> None:
    login(client)
    _install(_order())
    r = client.get("/admin/products/search?q=kurti")
    assert r.status_code == 200, r.text
    products = r.json()["products"]
    assert len(products) == 1
    assert products[0]["product_id"] == PROD_B
    assert {v["variant_id"] for v in products[0]["variants"]} == {VAR_B}


def test_product_search_blank_query_returns_empty(client: TestClient) -> None:
    login(client)
    _install(_order())
    r = client.get("/admin/products/search?q=%20")
    assert r.status_code == 200, r.text
    assert r.json()["products"] == []


def test_product_search_requires_auth(client: TestClient) -> None:
    assert client.get("/admin/products/search?q=kurti").status_code == 401


# --------------------------------------------------------------------------- pure units


def test_parse_target_total_valid_and_invalid() -> None:
    from app.admin.order_items_edit import OrderItemsEditInvalid, parse_target_total

    assert parse_target_total("700.00", "INR") == Money(amount="700.00", currency="INR")
    assert parse_target_total(None, "INR") is None
    for bad in ("-1.00", "NaN", "Infinity", "700.123", "abc", "99999999999.00"):
        try:
            parse_target_total(bad, "INR")
        except OrderItemsEditInvalid:
            continue
        raise AssertionError(f"expected invalid for {bad!r}")
