"""Admin manual "Start exchange" action (sub-project B): create an exchange request from the
order panel.

Deterministic admin action -- no LLM, no customer/WhatsApp message (owner decision 2 for v1).
The endpoints re-fetch the order LIVE, ownership-check it against the thread's phone, enforce the
48-hour exchange eligibility window server-side (an explicit ``override`` is required to proceed
when ineligible), validate the chosen size against the LIVE variant list (never trusting the
client string) and re-check stock at click time, block a duplicate open exchange, and create the
record only after the store write confirms.
"""

import asyncio
from datetime import UTC, datetime, timedelta

import asyncpg
from fastapi.testclient import TestClient

from app.core.exchange_models import ExchangeRequest
from app.deps import get_container
from app.shopify.errors import ShopifyGraphQLError, ShopifyThrottled, ShopifyUnavailable
from app.shopify.models import (
    Fulfillment,
    LineItem,
    Money,
    Order,
    ProductVariantInfo,
    ReturnContext,
    ReturnInfo,
)
from app.store.base import ExchangeOrderConflict

ADMIN_PW = "test-admin-pass"
THREAD_PHONE = "+919876500050"
ORDER_GID = "gid://shopify/Order/90001"
ORDER_NAME = "tavas9001"
PRODUCT_GID = "gid://shopify/Product/100"
VARIANT_L = "gid://shopify/ProductVariant/10"
VARIANT_M = "gid://shopify/ProductVariant/11"
VARIANT_S = "gid://shopify/ProductVariant/12"
VARIANT_RED_M = "gid://shopify/ProductVariant/13"

# A second product on the same order, for the multi-item tests.
PRODUCT2_GID = "gid://shopify/Product/200"
VARIANT2_M = "gid://shopify/ProductVariant/20"


def login(client: TestClient) -> None:
    r = client.post("/admin/login", json={"password": ADMIN_PW})
    assert r.status_code == 200, r.text


def _variant(gid: str, color: str, size: str, *, available: bool = True) -> ProductVariantInfo:
    return ProductVariantInfo(
        gid=gid,
        title=f"{color} / {size}",
        price="999.00",
        selected_options=(("Color", color), ("Size", size)),
        available_for_sale=available,
    )


# The ordered product's live variants: Black in L (ordered) / M / S(out of stock), plus a Red M
# that must never be offered as a swap for a Black line.
PRODUCT_VARIANTS = [
    _variant(VARIANT_L, "Black", "L"),
    _variant(VARIANT_M, "Black", "M"),
    _variant(VARIANT_S, "Black", "S", available=False),
    _variant(VARIANT_RED_M, "Red", "M"),
]
PRODUCT2_VARIANTS = [_variant(VARIANT2_M, "Blue", "M")]


def _line(
    *,
    gid: str = "gid://shopify/LineItem/1",
    title: str = "Kurta",
    variant_title: str = "Black / L",
    variant_gid: str = VARIANT_L,
    product_gid: str = PRODUCT_GID,
) -> LineItem:
    return LineItem(
        title=title,
        quantity=1,
        variant_title=variant_title,
        price=Money(amount="999.00", currency="INR"),
        gid=gid,
        variant_gid=variant_gid,
        product_gid=product_gid,
        current_quantity=1,
    )


def _order(
    *,
    phone: str = THREAD_PHONE,
    delivered_hours_ago: float | None = 1.0,
    cancelled_at: str | None = None,
    line_items: tuple[LineItem, ...] | None = None,
) -> Order:
    fulfillments: tuple[Fulfillment, ...] = ()
    if delivered_hours_ago is not None:
        delivered_at = (datetime.now(UTC) - timedelta(hours=delivered_hours_ago)).isoformat()
        fulfillments = (
            Fulfillment(
                gid="gid://shopify/Fulfillment/1",
                status="success",
                tracking_company=None,
                tracking_number=None,
                tracking_url=None,
                delivered_at=delivered_at,
            ),
        )
    return Order(
        gid=ORDER_GID,
        name=ORDER_NAME,
        email=None,
        phone=phone,
        shipping_phone=None,
        billing_phone=None,
        financial_status="paid",
        fulfillment_status="fulfilled" if delivered_hours_ago is not None else None,
        cancelled_at=cancelled_at,
        tags=("vip",),
        payment_gateway_names=("Cash on Delivery (COD)",),
        total=Money(amount="999.00", currency="INR"),
        customer_locale="en",
        line_items=line_items if line_items is not None else (_line(),),
        fulfillments=fulfillments,
    )


class FakeShopify:
    """Structural stand-in for ShopifyClient: order read + product variants."""

    def __init__(
        self,
        order: Order | None,
        *,
        variants: dict[str, list[ProductVariantInfo]] | None = None,
        variants_error: Exception | None = None,
        return_context: ReturnContext | None = None,
        return_context_error: Exception | None = None,
    ) -> None:
        self._order = order
        self._variants = variants or {
            PRODUCT_GID: PRODUCT_VARIANTS,
            PRODUCT2_GID: PRODUCT2_VARIANTS,
        }
        self.variants_error = variants_error
        self._return_context = return_context or ReturnContext(
            open_returns=(), returnable_line_items=()
        )
        self.return_context_error = return_context_error
        self.return_context_calls = 0
        self.variant_calls: list[str] = []

    async def get_return_context(self, gid: str) -> ReturnContext:
        self.return_context_calls += 1
        if self.return_context_error is not None:
            raise self.return_context_error
        return self._return_context

    async def get_order(self, gid: str) -> Order | None:
        return self._order if self._order is not None and self._order.gid == gid else None

    async def find_order_by_name(self, raw_name: str) -> Order | None:
        from app.shopify.models import normalize_order_name

        if self._order is not None and normalize_order_name(raw_name) == self._order.name:
            return self._order
        return None

    async def find_customer_orders_by_phone(self, phone_e164: str) -> list[Order]:
        return []

    async def get_product_variants(self, product_gid: str) -> list[ProductVariantInfo]:
        self.variant_calls.append(product_gid)
        if self.variants_error is not None:
            raise self.variants_error
        return list(self._variants.get(product_gid, []))


def _thread_for(phone: str) -> int:
    return asyncio.run(get_container().conversations.get_or_create(phone))


def _install(order: Order | None, **kwargs: object) -> FakeShopify:
    fake = FakeShopify(order, **kwargs)  # type: ignore[arg-type]
    get_container().shopify = fake  # type: ignore[assignment]
    return fake


def _exchanges() -> object:
    return get_container().exchanges


def _list_for_order() -> list[object]:
    rows = asyncio.run(get_container().exchanges.list_for_phone(THREAD_PHONE))
    return [r for r in rows if r.order_gid == ORDER_GID]


DIALOG = f"/admin/orders/{ORDER_NAME}/exchange"


# --------------------------------------------------------------------------- auth / lookup


def test_endpoints_require_auth(client: TestClient) -> None:
    assert client.get(f"{DIALOG}?thread_id=1").status_code == 401
    assert client.post(DIALOG, json={"thread_id": 1, "size": "M"}).status_code == 401


def test_unknown_thread_returns_404(client: TestClient) -> None:
    login(client)
    _install(_order())
    r = client.post(DIALOG, json={"thread_id": 999999, "item_index": 1, "size": "M"})
    assert r.status_code == 404


def test_foreign_order_returns_404_get_and_post(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    _install(_order(phone="+918888888888"))  # belongs to another number
    assert client.get(f"{DIALOG}?thread_id={tid}").status_code == 404
    r = client.post(DIALOG, json={"thread_id": tid, "item_index": 1, "size": "M"})
    assert r.status_code == 404
    assert _list_for_order() == []


# --------------------------------------------------------------------------- GET dialog data


def test_get_returns_eligibility_items_and_stock(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    _install(_order())
    r = client.get(f"{DIALOG}?thread_id={tid}")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["eligible"] is True
    assert "48-hour" in body["eligibility_reason"]
    assert body["already_exchanged"] is None
    assert len(body["items"]) == 1
    sizes = {s["size"]: s["available"] for s in body["items"][0]["sizes"]}
    # Only the ordered colour (Black) -- the Red M variant is never offered.
    assert sizes == {"L": True, "M": True, "S": False}


def test_get_ineligible_still_lists_items(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    _install(_order(delivered_hours_ago=72.0))  # outside the 48h window
    r = client.get(f"{DIALOG}?thread_id={tid}")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["eligible"] is False
    assert "outside" in body["eligibility_reason"]
    assert len(body["items"]) == 1


def test_get_shows_existing_exchange_when_one_exists(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    _install(_order())
    asyncio.run(_exchanges().create(ORDER_GID, ORDER_NAME, THREAD_PHONE, "M"))
    r = client.get(f"{DIALOG}?thread_id={tid}")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["already_exchanged"] is not None
    assert body["already_exchanged"]["requested_size"] == "M"


# --------------------------------------------------------------------------- POST create


def test_eligible_happy_path_creates_request(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    _install(_order())
    r = client.post(DIALOG, json={"thread_id": tid, "item_index": 1, "size": "M"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["override_used"] is False
    assert body["exchange"]["requested_size"] == "M"
    rows = _list_for_order()
    assert len(rows) == 1
    assert rows[0].requested_size == "M"  # canonical catalog size, server-derived


def test_ineligible_refused_without_override(client: TestClient) -> None:
    """The server enforces the window itself -- even a client that hid the override box (sends no
    override) cannot create an exchange on an ineligible order."""
    login(client)
    tid = _thread_for(THREAD_PHONE)
    _install(_order(delivered_hours_ago=72.0))
    r = client.post(DIALOG, json={"thread_id": tid, "item_index": 1, "size": "M"})
    assert r.status_code == 409, r.text
    assert r.json()["ok"] is False
    assert r.json().get("needs_override") is True
    assert _list_for_order() == []


def test_ineligible_allowed_with_override_is_audited(client: TestClient, caplog) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    _install(_order(delivered_hours_ago=72.0))
    with caplog.at_level("INFO", logger="app.admin"):
        r = client.post(
            DIALOG, json={"thread_id": tid, "item_index": 1, "size": "M", "override": True}
        )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["override_used"] is True
    assert len(_list_for_order()) == 1
    # The override must leave an audit trail with an override marker + the item identity.
    audit = [rec.getMessage() for rec in caplog.records if "exchange_start" in rec.getMessage()]
    assert any("override=true" in m for m in audit), audit
    assert any("Kurta" in m for m in audit), audit


def test_out_of_stock_size_refused_even_with_override(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    _install(_order())
    r = client.post(DIALOG, json={"thread_id": tid, "item_index": 1, "size": "S", "override": True})
    assert r.status_code == 409, r.text
    assert r.json()["ok"] is False
    assert _list_for_order() == []


def test_invalid_size_refused(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    _install(_order())
    r = client.post(DIALOG, json={"thread_id": tid, "item_index": 1, "size": "XXXL-nope"})
    assert r.status_code == 422, r.text
    assert "error" in r.json()["detail"]
    assert _list_for_order() == []


def test_red_m_not_a_valid_swap_for_a_black_line(client: TestClient) -> None:
    """Size validation is scoped to the ordered variant's colour -- 'M' resolves to Black/M, and a
    size that only exists in another colour is rejected."""
    login(client)
    tid = _thread_for(THREAD_PHONE)
    # A product whose only M is Red: a Black line asking for M must be refused (unknown size).
    only_red_m = {
        PRODUCT_GID: [_variant(VARIANT_L, "Black", "L"), _variant(VARIANT_RED_M, "Red", "M")]
    }
    _install(_order(), variants=only_red_m)
    r = client.post(DIALOG, json={"thread_id": tid, "item_index": 1, "size": "M"})
    assert r.status_code == 422, r.text
    assert _list_for_order() == []


def test_duplicate_open_exchange_blocked(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    _install(_order())
    asyncio.run(_exchanges().create(ORDER_GID, ORDER_NAME, THREAD_PHONE, "M"))
    r = client.post(DIALOG, json={"thread_id": tid, "item_index": 1, "size": "L"})
    assert r.status_code == 409, r.text
    body = r.json()
    assert body["ok"] is False
    assert body["already_exchanged"]["requested_size"] == "M"
    assert len(_list_for_order()) == 1  # no second row created


def test_duplicate_under_another_phone_is_found_by_order_gid(client: TestClient) -> None:
    """The duplicate guard looks up by order_gid, not by the thread's phone -- so an order already
    under exchange by a DIFFERENT number is still blocked (the unique index is on order_gid)."""
    login(client)
    tid = _thread_for(THREAD_PHONE)
    _install(_order())
    # An exchange on THIS order, recorded under a different phone.
    asyncio.run(_exchanges().create(ORDER_GID, ORDER_NAME, "+918888888888", "M"))
    r = client.post(DIALOG, json={"thread_id": tid, "item_index": 1, "size": "L"})
    assert r.status_code == 409, r.text
    body = r.json()
    assert body["ok"] is False
    assert body["already_exchanged"]["requested_size"] == "M"


def test_create_race_lost_returns_409_with_the_winner(client: TestClient) -> None:
    """A unique-index race: the pre-check sees no existing row, create loses the race and raises the
    typed conflict, and the handler re-reads + returns the winning request as a 409 duplicate."""
    login(client)
    tid = _thread_for(THREAD_PHONE)
    _install(_order())
    winner = ExchangeRequest(
        id=77,
        order_gid=ORDER_GID,
        order_name=ORDER_NAME,
        phone_e164=THREAD_PHONE,
        requested_size="M",
        status="requested",
        requested_at="2026-12-22T00:00:00+00:00",
        return_tracking_url=None,
        replacement_tracking_url=None,
        updated_at="2026-12-22T00:00:00+00:00",
    )

    class RaceStore:
        def __init__(self) -> None:
            self._calls = 0

        async def get_by_order_gid(self, order_gid: str) -> ExchangeRequest | None:
            self._calls += 1
            return None if self._calls == 1 else winner  # pre-check empty, re-read finds the winner

        async def create(self, *a: object, **k: object) -> object:
            raise ExchangeOrderConflict(ORDER_GID)

    get_container().exchanges = RaceStore()  # type: ignore[assignment]
    r = client.post(DIALOG, json={"thread_id": tid, "item_index": 1, "size": "L"})
    assert r.status_code == 409, r.text
    body = r.json()
    assert body["ok"] is False
    assert body["already_exchanged"]["requested_size"] == "M"


def test_cancelled_order_refused_even_with_override(client: TestClient, caplog) -> None:
    """A cancelled order is a HARD block: override=true cannot bypass it -- 409, NO needs_override,
    nothing created, and the refusal is audited with the requested override flag."""
    login(client)
    tid = _thread_for(THREAD_PHONE)
    _install(_order(cancelled_at="2026-12-01T00:00:00+00:00"))
    with caplog.at_level("INFO", logger="app.admin"):
        r = client.post(
            DIALOG, json={"thread_id": tid, "item_index": 1, "size": "M", "override": True}
        )
    assert r.status_code == 409, r.text
    body = r.json()
    assert body["ok"] is False
    assert "needs_override" not in body  # a cancelled order is never offered an override
    assert "cancelled" in body["error"]
    assert _list_for_order() == []
    audit = [rec.getMessage() for rec in caplog.records if "exchange_start" in rec.getMessage()]
    assert any("outcome=cancelled" in m and "override=true" in m for m in audit), audit


def test_item_index_out_of_range_is_422(client: TestClient) -> None:
    """A multi-item order with an item_index past the last live line is a clean 422, not a 500."""
    login(client)
    tid = _thread_for(THREAD_PHONE)
    line2 = _line(
        gid="gid://shopify/LineItem/2",
        title="Dupatta",
        variant_title="Blue / M",
        variant_gid=VARIANT2_M,
        product_gid=PRODUCT2_GID,
    )
    _install(_order(line_items=(_line(), line2)))
    r = client.post(DIALOG, json={"thread_id": tid, "item_index": 5, "size": "M"})
    assert r.status_code == 422, r.text
    assert "error" in r.json()["detail"]
    assert _list_for_order() == []


def test_oversized_size_string_is_422(client: TestClient) -> None:
    """The size field is length-bounded (max 40) at the edge -- an oversized string is a 422 from
    request validation, never reaching the handler."""
    login(client)
    tid = _thread_for(THREAD_PHONE)
    _install(_order())
    r = client.post(DIALOG, json={"thread_id": tid, "item_index": 1, "size": "X" * 200})
    assert r.status_code == 422, r.text
    assert _list_for_order() == []


def test_thread_id_out_of_range_is_422_not_500(client: TestClient) -> None:
    """thread_id is bounded to a positive signed-64-bit range (conversations.id is bigint)."""
    login(client)
    _install(_order())
    r = client.post(DIALOG, json={"thread_id": 2**63, "item_index": 1, "size": "M"})
    assert r.status_code == 422, r.text


def test_get_cancelled_order_surfaces_cancelled_code(client: TestClient) -> None:
    """The dialog GET exposes eligibility_code so the UI can hide the override box for a cancelled
    order (which is never overridable)."""
    login(client)
    tid = _thread_for(THREAD_PHONE)
    _install(_order(cancelled_at="2026-12-01T00:00:00+00:00"))
    r = client.get(f"{DIALOG}?thread_id={tid}")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["eligible"] is False
    assert body["eligibility_code"] == "cancelled"


def test_multi_item_order_requires_item_choice(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    line2 = _line(
        gid="gid://shopify/LineItem/2",
        title="Dupatta",
        variant_title="Blue / M",
        variant_gid=VARIANT2_M,
        product_gid=PRODUCT2_GID,
    )
    _install(_order(line_items=(_line(), line2)))
    r = client.post(DIALOG, json={"thread_id": tid, "size": "M"})  # no item_index
    assert r.status_code == 422, r.text
    assert "error" in r.json()["detail"]
    assert _list_for_order() == []


def test_multi_item_order_create_with_explicit_item(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    line2 = _line(
        gid="gid://shopify/LineItem/2",
        title="Dupatta",
        variant_title="Blue / M",
        variant_gid=VARIANT2_M,
        product_gid=PRODUCT2_GID,
    )
    _install(_order(line_items=(_line(), line2)))
    r = client.post(DIALOG, json={"thread_id": tid, "item_index": 2, "size": "M"})
    assert r.status_code == 200, r.text
    assert len(_list_for_order()) == 1


def test_store_failure_is_a_clean_error_not_500(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    _install(_order())

    class BoomStore:
        async def get_by_order_gid(self, order_gid: str) -> object | None:
            return None

        async def create(self, *a: object, **k: object) -> object:
            raise asyncpg.PostgresError("db down")  # a genuine store failure -> clean 502

    get_container().exchanges = BoomStore()  # type: ignore[assignment]
    r = client.post(DIALOG, json={"thread_id": tid, "item_index": 1, "size": "M"})
    assert r.status_code == 502, r.text
    assert r.json()["ok"] is False


def test_variants_read_failure_is_clean_error(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    _install(_order(), variants_error=ShopifyUnavailable("boom"))
    r = client.post(DIALOG, json={"thread_id": tid, "item_index": 1, "size": "M"})
    assert r.status_code == 502, r.text
    assert r.json()["ok"] is False
    assert "boom" not in r.json()["error"]  # raw transport text never leaked
    assert _list_for_order() == []


def test_exchange_refused_when_order_has_open_return(client: TestClient, caplog) -> None:
    """Reverse rule (sub-project C): an order with an OPEN Shopify return cannot also be exchanged.
    The POST refuses with a clear 409 and the refusal is audited; nothing is created."""
    login(client)
    tid = _thread_for(THREAD_PHONE)
    ctx = ReturnContext(
        open_returns=(ReturnInfo(gid="gid://shopify/Return/5", status="OPEN"),),
        returnable_line_items=(),
    )
    _install(_order(), return_context=ctx)
    with caplog.at_level("INFO", logger="app.admin"):
        r = client.post(DIALOG, json={"thread_id": tid, "item_index": 1, "size": "M"})
    assert r.status_code == 409, r.text
    body = r.json()
    assert body["ok"] is False
    assert "open return" in body["error"].lower()
    assert _list_for_order() == []
    audit = [rec.getMessage() for rec in caplog.records if "exchange_start" in rec.getMessage()]
    assert any("blocked_by_return" in m for m in audit), audit


def test_exchange_dialog_flags_open_return(client: TestClient) -> None:
    """The dialog GET exposes blocked_by_return so the panel can hide the create form."""
    login(client)
    tid = _thread_for(THREAD_PHONE)
    ctx = ReturnContext(
        open_returns=(ReturnInfo(gid="gid://shopify/Return/5", status="OPEN"),),
        returnable_line_items=(),
    )
    _install(_order(), return_context=ctx)
    r = client.get(f"{DIALOG}?thread_id={tid}")
    assert r.status_code == 200, r.text
    assert r.json()["blocked_by_return"] is True


def test_exchange_refused_when_return_check_scope_denied(client: TestClient, caplog) -> None:
    """Reverse-rule FAIL CLOSED: a missing-scope ACCESS_DENIED on the returns read now REFUSES the
    exchange (503), exactly like an unavailable read -- nothing is created -- but with a DISTINCT
    return_scope_denied audit line so the owner can see the read_returns scope loss, and a warning
    is logged."""
    login(client)
    tid = _thread_for(THREAD_PHONE)
    denied = ShopifyGraphQLError(["access denied"], ("ACCESS_DENIED",))
    _install(_order(), return_context_error=denied)
    with caplog.at_level("INFO"):
        r = client.post(DIALOG, json={"thread_id": tid, "item_index": 1, "size": "M"})
    assert r.status_code == 503, r.text
    assert r.json()["ok"] is False
    assert _list_for_order() == []  # NOTHING created
    audit = [rec.getMessage() for rec in caplog.records if "exchange_start" in rec.getMessage()]
    assert any("return_scope_denied" in m for m in audit), audit
    assert any("read_returns scope denied" in rec.getMessage() for rec in caplog.records)


def test_exchange_refused_when_return_check_throttled(client: TestClient, caplog) -> None:
    """Reverse-rule FAIL CLOSED: a throttle (NOT a scope denial) on the returns read must refuse the
    exchange (503), not silently allow it; nothing is created and the refusal is audited."""
    login(client)
    tid = _thread_for(THREAD_PHONE)
    _install(_order(), return_context_error=ShopifyThrottled("busy"))
    with caplog.at_level("INFO", logger="app.admin"):
        r = client.post(DIALOG, json={"thread_id": tid, "item_index": 1, "size": "M"})
    assert r.status_code == 503, r.text
    assert r.json()["ok"] is False
    assert _list_for_order() == []
    audit = [rec.getMessage() for rec in caplog.records if "exchange_start" in rec.getMessage()]
    assert any("return_check_failed" in m for m in audit), audit


def test_exchange_refused_when_return_check_transport_error(client: TestClient) -> None:
    """Reverse-rule FAIL CLOSED: a transport error (non-scope) also refuses (503), never allows."""
    login(client)
    tid = _thread_for(THREAD_PHONE)
    _install(_order(), return_context_error=ShopifyUnavailable("network"))
    r = client.post(DIALOG, json={"thread_id": tid, "item_index": 1, "size": "M"})
    assert r.status_code == 503, r.text
    assert _list_for_order() == []


def test_exchange_with_existing_request_does_not_read_returns(client: TestClient) -> None:
    """When an exchange already exists for the order, the dialog blocks on the duplicate and must
    NOT spend a Shopify returns read (cost guard)."""
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order())
    asyncio.run(_exchanges().create(ORDER_GID, ORDER_NAME, THREAD_PHONE, "M"))
    r = client.get(f"{DIALOG}?thread_id={tid}")
    assert r.status_code == 200, r.text
    assert r.json()["already_exchanged"] is not None
    assert fake.return_context_calls == 0


# --------------------------------------------------------------------------- pure units


def test_size_options_scopes_to_ordered_colour_and_shows_stock() -> None:
    from app.admin.exchange_start import size_options

    opts = size_options(_line(), PRODUCT_VARIANTS)
    by_size = {o.size: o.available for o in opts}
    assert by_size == {"L": True, "M": True, "S": False}


def test_classify_size_distinguishes_ok_unavailable_and_unknown() -> None:
    from app.admin.exchange_start import classify_size

    kind, target = classify_size(_line(), PRODUCT_VARIANTS, "m")
    assert kind == "ok" and target is not None and target.gid == VARIANT_M
    assert classify_size(_line(), PRODUCT_VARIANTS, "S")[0] == "unavailable"
    assert classify_size(_line(), PRODUCT_VARIANTS, "4XL")[0] == "unknown"
