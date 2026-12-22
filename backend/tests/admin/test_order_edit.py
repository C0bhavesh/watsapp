"""Admin editable Order Details panel (sub-project A): edit shipping address + free tags.

The endpoint re-fetches the order LIVE (never trusts the client), ownership-checks it against
the thread's phone, refuses an address change on a cancelled/dispatched order, validates through
core/address_rules, protects bot-managed system tags, and refreshes the local mirror only after
Shopify confirms. No LLM, deterministic admin action.
"""

import asyncio
from dataclasses import replace

from fastapi.testclient import TestClient

from app.deps import get_container
from app.shopify.errors import ShopifyGraphQLError, ShopifyUnavailable
from app.shopify.models import Money, Order, ShippingAddress

ADMIN_PW = "test-admin-pass"
THREAD_PHONE = "+919876500050"
ORDER_GID = "gid://shopify/Order/90001"
ORDER_NAME = "tavas9001"


def login(client: TestClient) -> None:
    r = client.post("/admin/login", json={"password": ADMIN_PW})
    assert r.status_code == 200, r.text


def _address(**overrides: object) -> ShippingAddress:
    base = dict(
        first_name="Asha",
        last_name="Rao",
        address1="12 MG Road",
        address2="Near Park",
        city="Mumbai",
        province="Maharashtra",
        province_code="MH",
        zip="400001",
        country_code="IN",
        phone="+919876500050",
        company=None,
    )
    base.update(overrides)
    return ShippingAddress(**base)  # type: ignore[arg-type]


def _order(
    *,
    phone: str = THREAD_PHONE,
    tags: tuple[str, ...] = ("vip",),
    cancelled_at: str | None = None,
    fulfillment_status: str | None = None,
    shipping: ShippingAddress | None = None,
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
        tags=tags,
        payment_gateway_names=("Cash on Delivery (COD)",),
        total=Money(amount="999.00", currency="INR"),
        customer_locale="en",
        shipping_address=_address() if shipping is None else shipping,
    )


class FakeShopify:
    """Minimal structural stand-in for ShopifyClient (the bits order_edit + resolvers use)."""

    def __init__(
        self,
        order: Order | None,
        *,
        update_error: Exception | None = None,
        add_error: Exception | None = None,
    ) -> None:
        self._order = order
        self.update_error = update_error
        self.add_error = add_error
        self.updated_address: ShippingAddress | None = None
        self.added: list[str] = []
        self.removed: list[str] = []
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

    async def update_shipping_address(self, auth: object, address: ShippingAddress) -> None:
        if self.update_error is not None:
            raise self.update_error
        self.updated_address = address
        assert self._order is not None
        self._order = replace(self._order, shipping_address=address)

    async def add_tags(self, auth: object, tags: list[str]) -> None:
        if self.add_error is not None:
            raise self.add_error
        self.added.extend(tags)
        assert self._order is not None
        self._order = replace(self._order, tags=tuple(list(self._order.tags) + list(tags)))

    async def remove_tags(self, auth: object, tags: list[str]) -> None:
        self.removed.extend(tags)
        assert self._order is not None
        self._order = replace(
            self._order, tags=tuple(t for t in self._order.tags if t not in tags)
        )


def _thread_for(phone: str) -> int:
    return asyncio.run(get_container().conversations.get_or_create(phone))


def _install(order: Order | None, **kwargs: object) -> FakeShopify:
    fake = FakeShopify(order, **kwargs)  # type: ignore[arg-type]
    get_container().shopify = fake  # type: ignore[assignment]
    return fake


# --------------------------------------------------------------------------- auth / lookup


def test_endpoints_require_auth(client: TestClient) -> None:
    assert client.get(f"/admin/orders/{ORDER_NAME}/details?thread_id=1").status_code == 401
    assert (
        client.post(f"/admin/orders/{ORDER_NAME}/details", json={"thread_id": 1}).status_code
        == 401
    )


def test_unknown_thread_returns_404(client: TestClient) -> None:
    login(client)
    _install(_order())
    r = client.post(
        f"/admin/orders/{ORDER_NAME}/details", json={"thread_id": 999999, "city": "Pune"}
    )
    assert r.status_code == 404


def test_order_not_owned_by_thread_returns_404(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    _install(_order(phone="+918888888888"))  # order belongs to a different number
    r = client.post(
        f"/admin/orders/{ORDER_NAME}/details", json={"thread_id": tid, "city": "Pune"}
    )
    assert r.status_code == 404


# --------------------------------------------------------------------------- GET prefill


def test_get_returns_shipping_address_tags_and_lock_flags(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    _install(_order(tags=("vip", "confirmed", "cod")))
    r = client.get(f"/admin/orders/{ORDER_NAME}/details?thread_id={tid}")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["shipping_address"]["city"] == "Mumbai"
    assert body["shipping_address"]["name"] == "Asha Rao"
    assert body["shipping_address"]["state"] == "Maharashtra"
    assert body["shipping_address"]["pincode"] == "400001"
    assert set(body["tags"]) == {"vip", "confirmed", "cod"}
    # confirmed + cod are bot-managed -> locked; vip is a free tag.
    assert set(body["system_tags"]) == {"confirmed", "cod"}
    assert body["address_editable"] is True


# --------------------------------------------------------------------------- address success


def test_address_update_success_maps_state_splits_name_and_refreshes_mirror(
    client: TestClient,
) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order())
    r = client.post(
        f"/admin/orders/{ORDER_NAME}/details",
        json={
            "thread_id": tid,
            "name": "Ravi Kumar Singh",
            "address1": "5 New Street",
            "city": "Jaipur",
            "state": "Rajasthan",
            "pincode": "302001",
        },
    )
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is True
    addr = fake.updated_address
    assert addr is not None
    assert addr.address1 == "5 New Street"
    assert addr.city == "Jaipur"
    assert addr.province_code == "RJ"  # mapped via core/address_rules
    assert addr.zip == "302001"
    assert addr.first_name == "Ravi"  # split on the first space
    assert addr.last_name == "Kumar Singh"
    # untouched fields preserved (orderUpdate replaces the whole object)
    assert addr.phone == "+919876500050"
    assert addr.country_code == "IN"
    # mirror refreshed from a fresh Shopify read after the write confirmed
    assert fake.get_order_calls >= 1
    mirrored = asyncio.run(get_container().ingest.get_mirrored_order(ORDER_GID))
    assert mirrored is not None


def test_address_only_edited_field_changes(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order())
    r = client.post(
        f"/admin/orders/{ORDER_NAME}/details", json={"thread_id": tid, "city": "Pune"}
    )
    assert r.status_code == 200, r.text
    addr = fake.updated_address
    assert addr is not None
    assert addr.city == "Pune"
    assert addr.address1 == "12 MG Road"  # unchanged
    assert addr.first_name == "Asha"  # name untouched


# --------------------------------------------------------------------------- validation (422)


def test_invalid_state_returns_422_with_field_error(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order())
    r = client.post(
        f"/admin/orders/{ORDER_NAME}/details", json={"thread_id": tid, "state": "Westeros"}
    )
    assert r.status_code == 422, r.text
    assert "state" in r.json()["detail"]["field_errors"]
    assert fake.updated_address is None  # nothing written


def test_invalid_pincode_returns_422_with_field_error(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order())
    r = client.post(
        f"/admin/orders/{ORDER_NAME}/details", json={"thread_id": tid, "pincode": "12"}
    )
    assert r.status_code == 422, r.text
    assert "pincode" in r.json()["detail"]["field_errors"]
    assert fake.updated_address is None


# --------------------------------------------------------------------------- refusals (409)


def test_cancelled_order_refuses_address_change_409(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order(cancelled_at="2026-12-01T00:00:00Z"))
    r = client.post(
        f"/admin/orders/{ORDER_NAME}/details", json={"thread_id": tid, "city": "Pune"}
    )
    assert r.status_code == 409, r.text
    assert fake.updated_address is None


def test_dispatched_order_refuses_address_change_409(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order(fulfillment_status="fulfilled"))
    r = client.post(
        f"/admin/orders/{ORDER_NAME}/details", json={"thread_id": tid, "city": "Pune"}
    )
    assert r.status_code == 409, r.text
    assert fake.updated_address is None


# ------------------------------------------------------------------- Shopify error passthrough


def test_shopify_user_error_returns_502_and_leaves_mirror_unchanged(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order(), update_error=ShopifyGraphQLError(["Zip is not valid"]))
    r = client.post(
        f"/admin/orders/{ORDER_NAME}/details", json={"thread_id": tid, "city": "Pune"}
    )
    assert r.status_code == 502, r.text
    body = r.json()
    assert body["ok"] is False
    assert "Zip" in body["error"]
    # no mirror refresh happened (the fresh read runs only after a confirmed write)
    assert asyncio.run(get_container().ingest.get_mirrored_order(ORDER_GID)) is None
    assert fake.updated_address is None


def test_shopify_transport_error_returns_502_generic(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    _install(_order(), update_error=ShopifyUnavailable("boom"))
    r = client.post(
        f"/admin/orders/{ORDER_NAME}/details", json={"thread_id": tid, "city": "Pune"}
    )
    assert r.status_code == 502
    assert r.json()["ok"] is False
    assert "boom" not in r.json()["error"]  # raw transport text never leaked


# --------------------------------------------------------------------------- tags


def test_add_and_remove_free_tags_succeeds(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order(tags=("vip", "wholesale")))
    r = client.post(
        f"/admin/orders/{ORDER_NAME}/details",
        json={"thread_id": tid, "add_tags": ["gift"], "remove_tags": ["wholesale"]},
    )
    assert r.status_code == 200, r.text
    assert fake.added == ["gift"]
    assert fake.removed == ["wholesale"]


def test_adding_a_system_tag_is_rejected_422(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order())
    r = client.post(
        f"/admin/orders/{ORDER_NAME}/details",
        json={"thread_id": tid, "add_tags": ["address-confirmed"]},
    )
    assert r.status_code == 422, r.text
    assert fake.added == []


def test_removing_a_system_tag_is_rejected_422(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order(tags=("confirmed", "vip")))
    r = client.post(
        f"/admin/orders/{ORDER_NAME}/details",
        json={"thread_id": tid, "remove_tags": ["confirmed"]},
    )
    assert r.status_code == 422, r.text
    assert fake.removed == []


def test_system_tag_check_is_case_insensitive(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order())
    r = client.post(
        f"/admin/orders/{ORDER_NAME}/details",
        json={"thread_id": tid, "add_tags": ["COD"]},
    )
    assert r.status_code == 422
    assert fake.added == []


# --------------------------------------------------------------------------- pure units


def test_split_name_splits_on_first_space() -> None:
    from app.admin.order_edit import split_name

    assert split_name("Ravi Kumar Singh") == ("Ravi", "Kumar Singh")
    assert split_name("Asha") == ("Asha", None)
    assert split_name("   ") == (None, None)


def test_system_tags_includes_static_and_config_driven() -> None:
    from app.admin.controls import AdminControls
    from app.admin.order_edit import system_tags

    locked = system_tags(AdminControls())
    for t in ("address-confirmed", "address-updated", "size-changed", "pincode-invalid", "cod"):
        assert t in locked
    # config defaults: confirmed / cancelled / COD pending / bot-cancel-requested
    assert "confirmed" in locked
    assert "cancelled" in locked
    assert "cod pending" in locked
    assert "bot-cancel-requested" in locked
