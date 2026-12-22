"""Admin "Mark as paid" action (feature 3).

Marks a COD / payment-pending order as paid via Shopify orderMarkAsPaid (irreversible). Re-fetches
the order LIVE and ownership-checks it; refuses a cancelled or already-settled order.
"""

import asyncio

from fastapi.testclient import TestClient

from app.deps import get_container
from app.shopify.errors import ShopifyThrottled, ShopifyUnavailable, ShopifyUserError
from app.shopify.models import Money, Order

ADMIN_PW = "test-admin-pass"
THREAD_PHONE = "+919876500050"
ORDER_GID = "gid://shopify/Order/90001"
ORDER_NAME = "tavas9001"


def login(client: TestClient) -> None:
    assert client.post("/admin/login", json={"password": ADMIN_PW}).status_code == 200


def _order(
    *,
    phone: str = THREAD_PHONE,
    cancelled_at: str | None = None,
    financial_status: str = "PENDING",
) -> Order:
    return Order(
        gid=ORDER_GID,
        name=ORDER_NAME,
        email=None,
        phone=phone,
        shipping_phone=None,
        billing_phone=None,
        financial_status=financial_status,
        fulfillment_status=None,
        cancelled_at=cancelled_at,
        tags=(),
        payment_gateway_names=("Cash on Delivery (COD)",),
        total=Money(amount="999.00", currency="INR"),
        customer_locale="en",
    )


class FakeShopify:
    def __init__(
        self,
        order: Order | None,
        *,
        mark_error: Exception | None = None,
        get_order_error: Exception | None = None,
    ) -> None:
        self._order = order
        self.mark_error = mark_error
        self.get_order_error = get_order_error
        self.marked = False

    async def get_order(self, gid: str) -> Order | None:
        if self.get_order_error is not None:
            raise self.get_order_error
        return self._order if self._order is not None and self._order.gid == gid else None

    async def find_order_by_name(self, raw_name: str) -> Order | None:
        from app.shopify.models import normalize_order_name

        if self._order is not None and normalize_order_name(raw_name) == self._order.name:
            return self._order
        return None

    async def find_customer_orders_by_phone(self, phone_e164: str) -> list[Order]:
        return []

    async def mark_order_paid(self, auth) -> None:
        if self.mark_error is not None:
            raise self.mark_error
        self.marked = True


def _thread_for(phone: str) -> int:
    return asyncio.run(get_container().conversations.get_or_create(phone))


def _install(order: Order | None, **kwargs: object) -> FakeShopify:
    fake = FakeShopify(order, **kwargs)  # type: ignore[arg-type]
    get_container().shopify = fake  # type: ignore[assignment]
    return fake


def _post(client: TestClient, tid: int) -> object:
    return client.post(f"/admin/orders/{ORDER_NAME}/mark-paid", json={"thread_id": tid})


# --------------------------------------------------------------------------- auth / ownership


def test_requires_auth(client: TestClient) -> None:
    r = client.post(f"/admin/orders/{ORDER_NAME}/mark-paid", json={"thread_id": 1})
    assert r.status_code == 401


def test_order_not_owned_by_thread_is_404(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order(phone="+918888888888"))
    assert _post(client, tid).status_code == 404
    assert fake.marked is False


# --------------------------------------------------------------------------- happy path


def test_mark_pending_order_paid(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order(financial_status="PENDING"))
    r = _post(client, tid)
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is True
    assert fake.marked is True


# --------------------------------------------------------------------------- refusals


def test_cancelled_order_refused(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order(cancelled_at="2026-12-01T00:00:00Z"))
    r = _post(client, tid)
    assert r.status_code == 409, r.text
    assert fake.marked is False


def test_already_paid_refused(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order(financial_status="PAID"))
    r = _post(client, tid)
    assert r.status_code == 409, r.text
    assert fake.marked is False


def test_refunded_order_refused(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order(financial_status="REFUNDED"))
    r = _post(client, tid)
    assert r.status_code == 409, r.text
    assert fake.marked is False


def test_authorized_order_refused(client: TestClient) -> None:
    # An AUTHORIZED order holds a card authorization that needs CAPTURE, not mark-as-paid (fix G).
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order(financial_status="AUTHORIZED"))
    r = _post(client, tid)
    assert r.status_code == 409, r.text
    assert fake.marked is False


def test_partially_paid_order_markable(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order(financial_status="PARTIALLY_PAID"))
    r = _post(client, tid)
    assert r.status_code == 200, r.text
    assert fake.marked is True


# --------------------------------------------------------------------------- Shopify errors


def test_shopify_user_error_passed_through_502(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    _install(_order(), mark_error=ShopifyUserError(["Order cannot be marked as paid"]))
    r = _post(client, tid)
    assert r.status_code == 502, r.text
    assert "marked as paid" in r.json()["error"].lower()


def test_transport_error_clean_502(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    _install(_order(), mark_error=ShopifyUnavailable("boom"))
    r = _post(client, tid)
    assert r.status_code == 502
    assert "boom" not in r.json()["error"]


def test_throttle_is_503(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    _install(_order(), mark_error=ShopifyThrottled("cost"))
    r = _post(client, tid)
    assert r.status_code == 503


def test_readback_failure_reports_saved_unconfirmed(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order(), get_order_error=ShopifyUnavailable("read timeout"))
    r = _post(client, tid)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["saved_unconfirmed"] is True
    assert fake.marked is True
