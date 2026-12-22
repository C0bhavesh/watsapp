"""Admin "Dispatch" / "Update tracking" action (feature 1).

Creates the Shopify fulfillment with tracking for a not-yet-dispatched order (notifyCustomer false),
or updates the existing fulfillment's tracking for one already dispatched. Re-fetches the order LIVE
and ownership-checks it before any mutation; refuses a cancelled order or one with nothing to
dispatch.
"""

import asyncio

from fastapi.testclient import TestClient

from app.deps import get_container
from app.shopify.errors import ShopifyThrottled, ShopifyUnavailable, ShopifyUserError
from app.shopify.models import Fulfillment, FulfillmentOrderInfo, Money, Order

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
    fulfillment_status: str | None = None,
    fulfillments: tuple[Fulfillment, ...] = (),
) -> Order:
    return Order(
        gid=ORDER_GID,
        name=ORDER_NAME,
        email=None,
        phone=phone,
        shipping_phone=None,
        billing_phone=None,
        financial_status="PENDING",
        fulfillment_status=fulfillment_status,
        cancelled_at=cancelled_at,
        tags=(),
        payment_gateway_names=("Cash on Delivery (COD)",),
        total=Money(amount="999.00", currency="INR"),
        customer_locale="en",
        fulfillments=fulfillments,
    )


def _fulfillment(gid: str = "gid://shopify/Fulfillment/5") -> Fulfillment:
    return Fulfillment(
        gid=gid,
        status="SUCCESS",
        tracking_company="OldCourier",
        tracking_number="OLD1",
        tracking_url=None,
    )


class FakeShopify:
    def __init__(
        self,
        order: Order | None,
        *,
        fulfillment_orders: list[FulfillmentOrderInfo] | None = None,
        create_error: Exception | None = None,
        update_error: Exception | None = None,
        get_order_error: Exception | None = None,
    ) -> None:
        self._order = order
        self._fos = fulfillment_orders or []
        self.create_error = create_error
        self.update_error = update_error
        self.get_order_error = get_order_error
        self.created: dict | None = None
        self.updated: dict | None = None
        self.get_order_calls = 0

    async def get_order(self, gid: str) -> Order | None:
        self.get_order_calls += 1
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

    async def get_fulfillment_orders(self, gid: str) -> list[FulfillmentOrderInfo]:
        return self._fos

    async def create_fulfillment(
        self, auth, *, fulfillment_order_ids, company, number, url
    ) -> None:
        if self.create_error is not None:
            raise self.create_error
        self.created = {
            "ids": list(fulfillment_order_ids),
            "company": company,
            "number": number,
            "url": url,
        }

    async def update_fulfillment_tracking(
        self, auth, *, fulfillment_id, company, number, url
    ) -> None:
        if self.update_error is not None:
            raise self.update_error
        self.updated = {
            "fulfillment_id": fulfillment_id,
            "company": company,
            "number": number,
            "url": url,
        }


def _thread_for(phone: str) -> int:
    return asyncio.run(get_container().conversations.get_or_create(phone))


def _install(order: Order | None, **kwargs: object) -> FakeShopify:
    fake = FakeShopify(order, **kwargs)  # type: ignore[arg-type]
    get_container().shopify = fake  # type: ignore[assignment]
    return fake


def _post(client: TestClient, tid: int, **body: object) -> object:
    payload = {"thread_id": tid, "courier": "Delhivery", "tracking_number": "AWB123"}
    payload.update(body)
    return client.post(f"/admin/orders/{ORDER_NAME}/dispatch", json=payload)


# --------------------------------------------------------------------------- auth / ownership


def test_requires_auth(client: TestClient) -> None:
    r = client.post(
        f"/admin/orders/{ORDER_NAME}/dispatch",
        json={"thread_id": 1, "courier": "X", "tracking_number": "Y"},
    )
    assert r.status_code == 401


def test_order_not_owned_by_thread_is_404(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    _install(_order(phone="+918888888888"))
    assert _post(client, tid).status_code == 404


# ------------------------------------------------------------------- create (order not dispatched)


def test_create_fulfillment_happy_path(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(
        _order(),
        fulfillment_orders=[
            FulfillmentOrderInfo("gid://shopify/FulfillmentOrder/11", "OPEN"),
            FulfillmentOrderInfo("gid://shopify/FulfillmentOrder/12", "CLOSED"),
        ],
    )
    r = _post(client, tid, tracking_url="https://track.example/AWB123")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["action"] == "created"
    assert fake.created is not None
    assert fake.created["ids"] == ["gid://shopify/FulfillmentOrder/11"]  # only fulfillable
    assert fake.created["company"] == "Delhivery"
    assert fake.created["url"] == "https://track.example/AWB123"
    assert fake.get_order_calls >= 1  # mirror read-back


def test_create_refused_when_nothing_fulfillable(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(
        _order(),
        fulfillment_orders=[FulfillmentOrderInfo("x", "CLOSED")],
    )
    r = _post(client, tid)
    assert r.status_code == 409, r.text
    assert fake.created is None


# --------------------------------------------------------------------------- update (dispatched)


def test_update_existing_fulfillment_tracking(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(
        _order(fulfillment_status="FULFILLED", fulfillments=(_fulfillment(),))
    )
    r = _post(client, tid, courier="BlueDart", tracking_number="BD99")
    assert r.status_code == 200, r.text
    assert r.json()["action"] == "updated"
    assert fake.updated is not None
    assert fake.updated["fulfillment_id"] == "gid://shopify/Fulfillment/5"
    assert fake.updated["company"] == "BlueDart"
    assert fake.created is None


def _cancelled_fulfillment(gid: str = "gid://shopify/Fulfillment/9") -> Fulfillment:
    return Fulfillment(gid=gid, status="CANCELLED", tracking_company=None, tracking_number=None,
                       tracking_url=None)


def test_cancelled_fulfillment_is_ignored_and_creates(client: TestClient) -> None:
    # A CANCELLED fulfillment must not be treated as an existing one to update (fix H): with only a
    # cancelled fulfillment present, dispatch CREATES a fresh one.
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(
        _order(fulfillments=(_cancelled_fulfillment(),)),
        fulfillment_orders=[FulfillmentOrderInfo("gid://shopify/FulfillmentOrder/11", "OPEN")],
    )
    r = _post(client, tid)
    assert r.status_code == 200, r.text
    assert r.json()["action"] == "created"
    assert fake.created is not None
    assert fake.updated is None


def test_multiple_active_fulfillments_refused_409(client: TestClient) -> None:
    # More than one non-cancelled fulfillment -> refuse, don't edit an arbitrary one (fix H).
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(
        _order(
            fulfillment_status="FULFILLED",
            fulfillments=(
                _fulfillment("gid://shopify/Fulfillment/5"),
                _fulfillment("gid://shopify/Fulfillment/6"),
            ),
        )
    )
    r = _post(client, tid)
    assert r.status_code == 409, r.text
    assert "more than one" in r.json()["detail"].lower()
    assert fake.updated is None and fake.created is None


def test_one_active_plus_one_cancelled_updates_the_active(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(
        _order(
            fulfillment_status="FULFILLED",
            fulfillments=(_fulfillment("gid://shopify/Fulfillment/5"), _cancelled_fulfillment()),
        )
    )
    r = _post(client, tid, courier="BlueDart", tracking_number="BD99")
    assert r.status_code == 200, r.text
    assert r.json()["action"] == "updated"
    assert fake.updated is not None
    assert fake.updated["fulfillment_id"] == "gid://shopify/Fulfillment/5"


# --------------------------------------------------------------------------- refusals / errors


def test_cancelled_order_refused(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order(cancelled_at="2026-12-01T00:00:00Z"))
    r = _post(client, tid)
    assert r.status_code == 409, r.text
    assert fake.created is None and fake.updated is None


def test_shopify_user_error_passed_through_502(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    _install(
        _order(fulfillment_status="FULFILLED", fulfillments=(_fulfillment(),)),
        update_error=ShopifyUserError(["Tracking number is invalid"]),
    )
    r = _post(client, tid)
    assert r.status_code == 502, r.text
    assert "Tracking number is invalid" in r.json()["error"]


def test_transport_error_clean_502(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    _install(
        _order(fulfillment_status="FULFILLED", fulfillments=(_fulfillment(),)),
        update_error=ShopifyUnavailable("boom"),
    )
    r = _post(client, tid)
    assert r.status_code == 502
    assert "boom" not in r.json()["error"]


def test_throttle_is_503(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    _install(
        _order(fulfillment_status="FULFILLED", fulfillments=(_fulfillment(),)),
        update_error=ShopifyThrottled("cost"),
    )
    r = _post(client, tid)
    assert r.status_code == 503
    assert "busy" in r.json()["error"].lower()


def test_readback_failure_reports_saved_unconfirmed(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(
        _order(fulfillment_status="FULFILLED", fulfillments=(_fulfillment(),)),
        get_order_error=ShopifyUnavailable("read timeout"),
    )
    r = _post(client, tid)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["saved_unconfirmed"] is True
    assert fake.updated is not None  # the write DID happen


# --------------------------------------------------------------------------- validation


def test_missing_tracking_number_is_422(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    _install(_order())
    r = client.post(
        f"/admin/orders/{ORDER_NAME}/dispatch",
        json={"thread_id": tid, "courier": "Delhivery", "tracking_number": "   "},
    )
    assert r.status_code == 422, r.text


def test_bad_tracking_url_is_422(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    _install(_order())
    r = _post(client, tid, tracking_url="javascript:alert(1)")
    assert r.status_code == 422, r.text
