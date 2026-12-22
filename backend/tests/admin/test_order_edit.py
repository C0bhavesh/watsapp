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
from app.shopify.errors import (
    ShopifyGraphQLError,
    ShopifyThrottled,
    ShopifyUnavailable,
    ShopifyUserError,
)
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
        remove_error: Exception | None = None,
        get_order_error: Exception | None = None,
    ) -> None:
        self._order = order
        self.update_error = update_error
        self.add_error = add_error
        self.remove_error = remove_error
        self.get_order_error = get_order_error
        self.updated_address: ShippingAddress | None = None
        self.added: list[str] = []
        self.removed: list[str] = []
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
        if self.remove_error is not None:
            raise self.remove_error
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
    # A field-level userError ("Zip is not valid") IS safe to show -> passed through verbatim.
    fake = _install(_order(), update_error=ShopifyUserError(["Zip is not valid"]))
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


def test_shopify_top_level_graphql_error_is_not_leaked_to_panel(client: TestClient) -> None:
    """A TOP-LEVEL GraphQL error (not a userError) may carry internal detail -- the panel must get a
    generic message, never the raw error text."""
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(
        _order(),
        update_error=ShopifyGraphQLError(
            ["internal field 'x' is not accessible"], ("ACCESS_DENIED",)
        ),
    )
    r = client.post(
        f"/admin/orders/{ORDER_NAME}/details", json={"thread_id": tid, "city": "Pune"}
    )
    assert r.status_code == 502, r.text
    body = r.json()
    assert body["ok"] is False
    assert body["error"] == "Shopify rejected the change."
    assert "internal" not in body["error"]  # raw top-level text never leaked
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


# --------------------------------------------------------- finding 1: unchanged name not rewritten


def test_unchanged_multiword_name_survives_address_only_edit(client: TestClient) -> None:
    """The panel prefills Name as "first last" and may post it back verbatim. A multi-word first
    name + multi-word last name must NOT be re-split on the first space by an address-only edit."""
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order(shipping=_address(first_name="Mary Ann", last_name="Van Der Berg")))
    r = client.post(
        f"/admin/orders/{ORDER_NAME}/details",
        json={
            "thread_id": tid,
            "name": "Mary Ann Van Der Berg",  # posted unchanged, as the old panel did
            "city": "Pune",  # the only real change
        },
    )
    assert r.status_code == 200, r.text
    addr = fake.updated_address
    assert addr is not None
    assert addr.city == "Pune"
    assert addr.first_name == "Mary Ann"  # untouched, NOT re-split to "Mary"
    assert addr.last_name == "Van Der Berg"  # NOT collapsed to "Ann Van Der Berg"


def test_posting_only_unchanged_fields_writes_nothing(client: TestClient) -> None:
    """If every submitted field equals the live value, no Shopify mutation fires."""
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order())
    r = client.post(
        f"/admin/orders/{ORDER_NAME}/details",
        json={"thread_id": tid, "city": "Mumbai", "name": "Asha Rao"},  # both already live
    )
    assert r.status_code == 200, r.text
    assert fake.updated_address is None  # nothing written


def test_true_noop_skips_shopify_readback(client: TestClient) -> None:
    """A no-op (no changed field, no tag edit) must NOT make the post-write get_order read-back:
    nothing was written, so there is nothing to confirm. Response shape still matches a write."""
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order())
    r = client.post(
        f"/admin/orders/{ORDER_NAME}/details",
        json={"thread_id": tid, "city": "Mumbai"},  # already live -> no-op
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["order_name"] == ORDER_NAME
    assert body["shipping_address"]["city"] == "Mumbai"
    assert "saved_unconfirmed" not in body  # confirmed, not degraded
    assert fake.get_order_calls == 0  # the mirror read-back was skipped entirely


def test_thread_id_out_of_range_is_422_not_500(client: TestClient) -> None:
    """thread_id is bounded to a positive signed-64-bit range (conversations.id is bigint); an
    overflowing id is a clean 422 at the edge, never a downstream 500."""
    login(client)
    _install(_order())
    r = client.post(
        f"/admin/orders/{ORDER_NAME}/details",
        json={"thread_id": 2**63, "city": "Pune"},  # one past the signed-64-bit max
    )
    assert r.status_code == 422, r.text


# ------------------------------------------------- finding 3: odd legacy state does not block edits


def test_city_only_edit_keeps_unmapped_legacy_state(client: TestClient) -> None:
    """A legacy order whose State would not re-map (province_code already set, name not in the
    India map) must stay editable in its other fields: State is neither re-mapped nor re-validated
    when the admin did not touch it, and its live provinceCode is preserved."""
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order(shipping=_address(province="Oddland", province_code="OD")))
    r = client.post(
        f"/admin/orders/{ORDER_NAME}/details",
        json={"thread_id": tid, "city": "Pune", "state": "Oddland"},  # state posted unchanged
    )
    assert r.status_code == 200, r.text
    addr = fake.updated_address
    assert addr is not None
    assert addr.city == "Pune"
    assert addr.province == "Oddland"
    assert addr.province_code == "OD"  # live code preserved, not blanked by a failed re-map


# ----------------------------------------------- finding 2: read-back / partial failure reporting


def test_writes_succeed_but_readback_fails_reports_saved_unconfirmed(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order(), get_order_error=ShopifyUnavailable("read timeout"))
    r = client.post(
        f"/admin/orders/{ORDER_NAME}/details", json={"thread_id": tid, "city": "Pune"}
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["saved_unconfirmed"] is True
    assert "reload" in body["note"].lower()
    assert fake.updated_address is not None  # the write DID happen


def test_partial_failure_reports_what_succeeded(client: TestClient) -> None:
    """Address write commits, then the tag add fails: the admin must be told it was half-applied,
    never "nothing changed"."""
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(
        _order(), add_error=ShopifyGraphQLError(["tags add failed"])
    )
    r = client.post(
        f"/admin/orders/{ORDER_NAME}/details",
        json={"thread_id": tid, "city": "Pune", "add_tags": ["gift"]},
    )
    assert r.status_code == 502, r.text
    body = r.json()
    assert body["ok"] is False
    assert body["partial"] is True
    assert "address" in body["applied"]
    assert fake.updated_address is not None  # address DID commit
    assert fake.added == []  # the tag add never committed


def test_throttle_on_first_write_reports_busy(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    _install(_order(), update_error=ShopifyThrottled("cost throttle"))
    r = client.post(
        f"/admin/orders/{ORDER_NAME}/details", json={"thread_id": tid, "city": "Pune"}
    )
    assert r.status_code == 503, r.text
    assert r.json()["ok"] is False
    assert "busy" in r.json()["error"].lower()


# --------------------------------------------------- finding 5: order name with '#' through route


def test_order_name_with_hash_resolves(client: TestClient) -> None:
    """The UI sends order names; a leading '#' arrives URL-encoded (%23) and must resolve."""
    login(client)
    tid = _thread_for(THREAD_PHONE)
    _install(_order())
    r = client.get(f"/admin/orders/%23{ORDER_NAME}/details?thread_id={tid}")
    assert r.status_code == 200, r.text
    assert r.json()["order_name"] == ORDER_NAME


# ----------------------------------------------------------- finding 7: tag add/remove validation


def test_tag_in_both_add_and_remove_is_rejected(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order(tags=("vip", "gift")))
    r = client.post(
        f"/admin/orders/{ORDER_NAME}/details",
        json={"thread_id": tid, "add_tags": ["gift"], "remove_tags": ["gift"]},
    )
    assert r.status_code == 422, r.text
    assert fake.added == []
    assert fake.removed == []


def test_tag_with_comma_is_rejected(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order())
    r = client.post(
        f"/admin/orders/{ORDER_NAME}/details",
        json={"thread_id": tid, "add_tags": ["gift,wholesale"]},
    )
    assert r.status_code == 422, r.text
    assert fake.added == []


def test_duplicate_add_tags_are_deduped(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order())
    r = client.post(
        f"/admin/orders/{ORDER_NAME}/details",
        json={"thread_id": tid, "add_tags": ["gift", "Gift", "gift"]},
    )
    assert r.status_code == 200, r.text
    assert fake.added == ["gift"]  # deduped case-insensitively, first spelling kept


# ---------------------------------------------- finding 9: no-shipping-address + cancelled tag edit


def test_no_shipping_address_order_refuses_address_change_409(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(
        Order(
            gid=ORDER_GID,
            name=ORDER_NAME,
            email=None,
            phone=THREAD_PHONE,
            shipping_phone=None,
            billing_phone=None,
            financial_status="pending",
            fulfillment_status=None,
            cancelled_at=None,
            tags=("vip",),
            payment_gateway_names=("Cash on Delivery (COD)",),
            total=Money(amount="999.00", currency="INR"),
            customer_locale="en",
            shipping_address=None,
        )
    )
    r = client.post(
        f"/admin/orders/{ORDER_NAME}/details", json={"thread_id": tid, "city": "Pune"}
    )
    assert r.status_code == 409, r.text
    assert fake.updated_address is None


def test_tag_only_edit_allowed_on_cancelled_order(client: TestClient) -> None:
    """A cancelled order blocks an ADDRESS change but not a tag-only edit (current behaviour)."""
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order(tags=("vip",), cancelled_at="2026-12-01T00:00:00Z"))
    r = client.post(
        f"/admin/orders/{ORDER_NAME}/details",
        json={"thread_id": tid, "add_tags": ["gift"]},
    )
    assert r.status_code == 200, r.text
    assert fake.added == ["gift"]
