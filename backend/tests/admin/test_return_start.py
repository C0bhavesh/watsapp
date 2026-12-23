"""Admin manual "Start return" action (sub-project C): record a Shopify return from the order panel.

An audited admin override of the store's no-returns-after-delivery policy. Deterministic admin
action -- no LLM, and NO refund / restock / customer WhatsApp message anywhere (owner decision):
the return is recorded in Shopify and nothing is sent. The endpoints re-fetch the order LIVE,
ownership-check it, re-enforce eligibility (delivered + not cancelled, no time window), refuse an
order that already has an exchange or an open return, validate each ticked line against the LIVE
returnable set (id belongs to the order, quantity 1..remaining), and create the return only after
Shopify confirms. Every mutation branch is audited with ``override=policy``.
"""

import asyncio

from fastapi.testclient import TestClient

from app.deps import get_container
from app.shopify.errors import (
    ReturnReasonUnavailable,
    ShopifyGraphQLError,
    ShopifyThrottled,
    ShopifyUnavailable,
    ShopifyUserError,
)
from app.shopify.models import (
    Fulfillment,
    FulfillmentEvent,
    LineItem,
    Money,
    Order,
    ReturnableLineItem,
    ReturnContext,
    ReturnInfo,
)

ADMIN_PW = "test-admin-pass"
THREAD_PHONE = "+919876500050"
ORDER_GID = "gid://shopify/Order/90001"
ORDER_NAME = "tavas9001"
FLI_1 = "gid://shopify/FulfillmentLineItem/1"
FLI_2 = "gid://shopify/FulfillmentLineItem/2"

RETURN = f"/admin/orders/{ORDER_NAME}/return"


def _set_return_button(value: str) -> None:
    asyncio.run(get_container().config.set_plain("return_button", value))


def login(client: TestClient) -> None:
    """Log in AND enable the manual-return feature switch (security M2, default OFF): the feature
    tests below all exercise the enabled behaviour. The dedicated off-switch tests use login_off."""
    assert client.post("/admin/login", json={"password": ADMIN_PW}).status_code == 200
    _set_return_button("on")


def login_off(client: TestClient) -> None:
    """Log in with the manual-return switch left at its default OFF state."""
    assert client.post("/admin/login", json={"password": ADMIN_PW}).status_code == 200
    _set_return_button("off")


def _delivered_fulfillment() -> Fulfillment:
    # Genuinely delivered: displayStatus DELIVERED with the DELIVERED event last (RTO-aware rule).
    return Fulfillment(
        gid="gid://shopify/Fulfillment/1",
        status="success",
        tracking_company=None,
        tracking_number=None,
        tracking_url=None,
        display_status="DELIVERED",
        events=(FulfillmentEvent(status="DELIVERED", happened_at="2026-12-20T10:00:00Z"),),
    )


def _rto_fulfillment() -> Fulfillment:
    # Marked DELIVERED but a LATER scan (returned to origin) means it is NOT genuinely delivered:
    # the DELIVERED event is no longer the newest event, so it is not genuinely delivered.
    return Fulfillment(
        gid="gid://shopify/Fulfillment/1",
        status="success",
        tracking_company=None,
        tracking_number=None,
        tracking_url=None,
        display_status="DELIVERED",
        events=(
            FulfillmentEvent(status="DELIVERED", happened_at="2026-12-20T10:00:00Z"),
            FulfillmentEvent(status="ATTEMPTED_DELIVERY", happened_at="2026-12-21T10:00:00Z"),
        ),
    )


def _order(
    *,
    phone: str = THREAD_PHONE,
    delivered: bool = True,
    rto: bool = False,
    cancelled_at: str | None = None,
) -> Order:
    if rto:
        fulfillments: tuple[Fulfillment, ...] = (_rto_fulfillment(),)
    elif delivered:
        fulfillments = (_delivered_fulfillment(),)
    else:
        fulfillments = ()
    return Order(
        gid=ORDER_GID,
        name=ORDER_NAME,
        email=None,
        phone=phone,
        shipping_phone=None,
        billing_phone=None,
        financial_status="paid",
        fulfillment_status="fulfilled" if delivered else None,
        cancelled_at=cancelled_at,
        tags=(),
        payment_gateway_names=("Cash on Delivery (COD)",),
        total=Money(amount="999.00", currency="INR"),
        customer_locale="en",
        line_items=(
            LineItem(
                title="Kurta",
                quantity=2,
                variant_title="Black / L",
                price=Money(amount="999.00", currency="INR"),
            ),
        ),
        fulfillments=fulfillments,
    )


def _ctx(
    *,
    open_returns: tuple[ReturnInfo, ...] = (),
    lines: tuple[ReturnableLineItem, ...] | None = None,
) -> ReturnContext:
    if lines is None:
        lines = (ReturnableLineItem(FLI_1, 2, "Kurta", "Black / L"),)
    return ReturnContext(open_returns=open_returns, returnable_line_items=lines)


class FakeShopify:
    def __init__(
        self,
        order: Order | None,
        *,
        context: ReturnContext | None = None,
        context_error: Exception | None = None,
        create_error: Exception | None = None,
        refresh_error: Exception | None = None,
    ) -> None:
        self._order = order
        self._context = context if context is not None else _ctx()
        self.context_error = context_error
        self.create_error = create_error
        self.refresh_error = refresh_error
        self.create_call: list = []
        self._created = False
        self.reads = 0  # any Shopify read (order lookup or returns read) increments this

    async def get_order(self, gid: str) -> Order | None:
        self.reads += 1
        if self.refresh_error is not None and self._created:
            raise self.refresh_error
        return self._order if self._order is not None and self._order.gid == gid else None

    async def find_order_by_name(self, raw_name: str) -> Order | None:
        from app.shopify.models import normalize_order_name

        self.reads += 1
        if self._order is not None and normalize_order_name(raw_name) == self._order.name:
            return self._order
        return None

    async def find_customer_orders_by_phone(self, phone_e164: str) -> list[Order]:
        self.reads += 1
        return []

    async def get_return_context(self, gid: str) -> ReturnContext:
        self.reads += 1
        if self.context_error is not None:
            raise self.context_error
        return self._context

    async def create_return(self, auth, items) -> ReturnInfo:
        if self.create_error is not None:
            raise self.create_error
        self.create_call = list(items)
        self._created = True
        return ReturnInfo(gid="gid://shopify/Return/100", status="OPEN")


def _thread_for(phone: str) -> int:
    return asyncio.run(get_container().conversations.get_or_create(phone))


def _install(order: Order | None, **kwargs: object) -> FakeShopify:
    fake = FakeShopify(order, **kwargs)  # type: ignore[arg-type]
    get_container().shopify = fake  # type: ignore[assignment]
    return fake


def _exchanges() -> object:
    return get_container().exchanges


def _item(fli: str = FLI_1, qty: int = 1, reason: str = "DEFECTIVE", note: str | None = None):
    body: dict[str, object] = {"fulfillment_line_item_id": fli, "quantity": qty, "reason": reason}
    if note is not None:
        body["note"] = note
    return body


# --------------------------------------------------------------------------- auth / lookup


def test_endpoints_require_auth(client: TestClient) -> None:
    assert client.get(f"{RETURN}?thread_id=1").status_code == 401
    assert client.post(RETURN, json={"thread_id": 1, "items": [_item()]}).status_code == 401


def test_unknown_thread_returns_404(client: TestClient) -> None:
    login(client)
    _install(_order())
    r = client.post(RETURN, json={"thread_id": 999999, "items": [_item()]})
    assert r.status_code == 404


def test_foreign_order_returns_404(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    _install(_order(phone="+918888888888"))
    assert client.get(f"{RETURN}?thread_id={tid}").status_code == 404
    fake = _install(_order(phone="+918888888888"))
    r = client.post(RETURN, json={"thread_id": tid, "items": [_item()]})
    assert r.status_code == 404
    assert fake.create_call == []


# --------------------------------------------------------------------------- GET dialog


def test_get_returns_eligibility_lines_and_reasons(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    _install(_order())
    r = client.get(f"{RETURN}?thread_id={tid}")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["eligible"] is True
    assert body["eligibility_code"] == "delivered"
    assert body["already_exchanged"] is None
    assert body["open_return"] is None
    assert len(body["items"]) == 1
    assert body["items"][0]["fulfillment_line_item_id"] == FLI_1
    assert body["items"][0]["returnable_quantity"] == 2
    reasons = {o["value"] for o in body["reasons"]}
    assert {"DEFECTIVE", "OTHER", "SIZE_TOO_LARGE"} <= reasons


def test_get_not_delivered_order_offers_no_lines(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    _install(_order(delivered=False))
    r = client.get(f"{RETURN}?thread_id={tid}")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["eligible"] is False
    assert body["eligibility_code"] == "not_delivered"
    assert body["items"] == []


def test_get_shows_existing_open_return(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    ctx = _ctx(open_returns=(ReturnInfo(gid="gid://shopify/Return/5", status="OPEN"),))
    _install(_order(), context=ctx)
    r = client.get(f"{RETURN}?thread_id={tid}")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["open_return"]["id"] == "gid://shopify/Return/5"
    assert body["items"] == []


def test_get_shows_existing_exchange(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    _install(_order())
    asyncio.run(_exchanges().create(ORDER_GID, ORDER_NAME, THREAD_PHONE, "M"))
    r = client.get(f"{RETURN}?thread_id={tid}")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["already_exchanged"] is not None
    assert body["already_exchanged"]["requested_size"] == "M"
    assert body["items"] == []


# --------------------------------------------------------------------------- POST create


def test_happy_path_records_return_and_is_audited(client: TestClient, caplog) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order())
    with caplog.at_level("INFO", logger="app.admin"):
        r = client.post(
            RETURN, json={"thread_id": tid, "items": [_item(qty=2, reason="DEFECTIVE")]}
        )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["return"]["id"] == "gid://shopify/Return/100"
    assert body.get("saved_unconfirmed") is None
    assert len(fake.create_call) == 1
    sent = fake.create_call[0]
    assert sent.fulfillment_line_item_gid == FLI_1
    assert sent.quantity == 2
    assert sent.reason == "DEFECTIVE"
    audit = [rec.getMessage() for rec in caplog.records if "return_start" in rec.getMessage()]
    assert any("outcome=success" in m and "override=policy" in m for m in audit), audit


def test_other_reason_note_is_recorded(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order())
    r = client.post(
        RETURN,
        json={"thread_id": tid, "items": [_item(reason="OTHER", note="zipper broke")]},
    )
    assert r.status_code == 200, r.text
    assert fake.create_call[0].note == "zipper broke"


def test_submitted_note_is_sanitised_before_create(client: TestClient) -> None:
    """A note with a newline / Unicode separator is control-char-sanitised before it reaches
    create_return (so a Shopify-bound note can never carry a forged line)."""
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order())
    r = client.post(
        RETURN,
        json={"thread_id": tid, "items": [_item(reason="OTHER", note="line1\nline2\u2028x")]},
    )
    assert r.status_code == 200, r.text
    assert fake.create_call[0].note == "line1 line2 x"


def test_rto_delivered_then_returned_is_refused_as_not_delivered(client: TestClient) -> None:
    """RTO guard: a shipment marked DELIVERED but with a LATER return scan is NOT genuinely
    delivered (RTO-aware rule), so a return is refused (409 not-delivered); nothing is created."""
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order(delivered=False, rto=True))
    r = client.post(RETURN, json={"thread_id": tid, "items": [_item()]})
    assert r.status_code == 409, r.text
    assert "not been delivered" in r.json()["error"]
    assert fake.create_call == []


def test_refusal_branches_are_audited_with_override_marker(client: TestClient, caplog) -> None:
    """Every non-success branch writes an audit line carrying override=policy (not just success)."""
    login(client)
    tid = _thread_for(THREAD_PHONE)
    _install(_order(delivered=False))
    with caplog.at_level("INFO", logger="app.admin"):
        r = client.post(RETURN, json={"thread_id": tid, "items": [_item()]})
    assert r.status_code == 409
    audit = [rec.getMessage() for rec in caplog.records if "return_start" in rec.getMessage()]
    assert any("outcome=not_delivered" in m and "override=policy" in m for m in audit), audit


def test_not_delivered_refused(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order(delivered=False))
    r = client.post(RETURN, json={"thread_id": tid, "items": [_item()]})
    assert r.status_code == 409, r.text
    assert r.json()["ok"] is False
    assert "not been delivered" in r.json()["error"]
    assert fake.create_call == []


def test_cancelled_refused(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order(cancelled_at="2026-12-01T00:00:00+00:00"))
    r = client.post(RETURN, json={"thread_id": tid, "items": [_item()]})
    assert r.status_code == 409, r.text
    assert "cancelled" in r.json()["error"]
    assert fake.create_call == []


def test_exchange_exists_refused_and_shown(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order())
    asyncio.run(_exchanges().create(ORDER_GID, ORDER_NAME, THREAD_PHONE, "M"))
    r = client.post(RETURN, json={"thread_id": tid, "items": [_item()]})
    assert r.status_code == 409, r.text
    body = r.json()
    assert body["ok"] is False
    assert body["already_exchanged"]["requested_size"] == "M"
    assert fake.create_call == []


def test_open_return_refused_and_shown(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    ctx = _ctx(open_returns=(ReturnInfo(gid="gid://shopify/Return/5", status="OPEN"),))
    fake = _install(_order(), context=ctx)
    r = client.post(RETURN, json={"thread_id": tid, "items": [_item()]})
    assert r.status_code == 409, r.text
    body = r.json()
    assert body["open_return"]["id"] == "gid://shopify/Return/5"
    assert fake.create_call == []


def test_quantity_over_remaining_refused(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    ctx = _ctx(lines=(ReturnableLineItem(FLI_1, 1, "Kurta", "Black / L"),))
    fake = _install(_order(), context=ctx)
    r = client.post(RETURN, json={"thread_id": tid, "items": [_item(qty=2)]})
    assert r.status_code == 422, r.text
    assert "error" in r.json()["detail"]
    assert fake.create_call == []


def test_foreign_line_item_refused(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order())  # returnable set is FLI_1 only
    r = client.post(RETURN, json={"thread_id": tid, "items": [_item(fli=FLI_2)]})
    assert r.status_code == 422, r.text
    assert fake.create_call == []


def test_invalid_reason_is_422(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    _install(_order())
    r = client.post(RETURN, json={"thread_id": tid, "items": [_item(reason="BOGUS")]})
    assert r.status_code == 422, r.text


def test_missing_reason_is_422(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    _install(_order())
    r = client.post(
        RETURN,
        json={"thread_id": tid, "items": [{"fulfillment_line_item_id": FLI_1, "quantity": 1}]},
    )
    assert r.status_code == 422, r.text


def test_other_without_note_is_422(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order())
    r = client.post(RETURN, json={"thread_id": tid, "items": [_item(reason="OTHER")]})
    assert r.status_code == 422, r.text
    r2 = client.post(
        RETURN, json={"thread_id": tid, "items": [_item(reason="OTHER", note="   ")]}
    )
    assert r2.status_code == 422, r2.text
    assert fake.create_call == []


def test_duplicate_line_is_422(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order())
    r = client.post(RETURN, json={"thread_id": tid, "items": [_item(), _item()]})
    assert r.status_code == 422, r.text
    assert fake.create_call == []


def test_empty_items_is_422(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    _install(_order())
    r = client.post(RETURN, json={"thread_id": tid, "items": []})
    assert r.status_code == 422, r.text


def test_thread_id_out_of_range_is_422(client: TestClient) -> None:
    login(client)
    _install(_order())
    r = client.post(RETURN, json={"thread_id": 2**63, "items": [_item()]})
    assert r.status_code == 422, r.text


# --------------------------------------------------------------------------- Shopify failures


def test_user_error_passed_through(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    _install(_order(), create_error=ShopifyUserError(["line is not returnable"]))
    r = client.post(RETURN, json={"thread_id": tid, "items": [_item()]})
    assert r.status_code == 502, r.text
    assert "not returnable" in r.json()["error"]


def test_top_level_graphql_error_not_leaked(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    _install(_order(), create_error=ShopifyGraphQLError(["secret internal detail"], ("INTERNAL",)))
    r = client.post(RETURN, json={"thread_id": tid, "items": [_item()]})
    assert r.status_code == 502, r.text
    assert "secret" not in r.json()["error"]


def test_throttle_is_503(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    _install(_order(), create_error=ShopifyThrottled("busy"))
    r = client.post(RETURN, json={"thread_id": tid, "items": [_item()]})
    assert r.status_code == 503, r.text
    assert r.json()["ok"] is False


def test_reason_definition_unresolved_fails_closed(client: TestClient, caplog) -> None:
    """If the return reason's ReturnReasonDefinition cannot be resolved to an id (missing/deleted
    handle), create_return raises ReturnReasonUnavailable -- the router fails closed with a clean
    502, never claims a return was created, and audits the override."""
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order(), create_error=ReturnReasonUnavailable(["too-small"]))
    with caplog.at_level("INFO", logger="app.admin"):
        r = client.post(RETURN, json={"thread_id": tid, "items": [_item(reason="SIZE_TOO_SMALL")]})
    assert r.status_code == 502, r.text
    body = r.json()
    assert body["ok"] is False
    assert "return reason" in body["error"].lower()
    assert "too-small" not in body["error"]  # internal handle never leaked
    assert fake.create_call == []  # nothing recorded
    audit = [rec.getMessage() for rec in caplog.records if "return_start" in rec.getMessage()]
    assert any("outcome=reason_unresolved" in m and "override=policy" in m for m in audit), audit


def test_context_read_failure_is_clean_error(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    _install(_order(), context_error=ShopifyUnavailable("boom"))
    r = client.post(RETURN, json={"thread_id": tid, "items": [_item()]})
    assert r.status_code == 502, r.text
    assert "boom" not in r.json()["error"]


def test_read_back_failure_marks_saved_unconfirmed(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order(), refresh_error=ShopifyUnavailable("read-back down"))
    r = client.post(RETURN, json={"thread_id": tid, "items": [_item()]})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["saved_unconfirmed"] is True
    assert len(fake.create_call) == 1  # the return WAS created despite the read-back failure


def test_transport_failure_after_mutation_is_ambiguous_not_nothing_created(
    client: TestClient, caplog
) -> None:
    # security L3: a TRANSPORT/outage error from create_return (the mutation may have reached
    # Shopify) has an UNKNOWN outcome. The admin message must NOT claim "Nothing was created"; it
    # must tell the admin to check the order in Shopify admin before retrying, and the audit line
    # records the ambiguous outcome (shopify_unconfirmed), not a plain error.
    login(client)
    tid = _thread_for(THREAD_PHONE)
    _install(_order(), create_error=ShopifyUnavailable("timeout mid-mutation"))
    with caplog.at_level("INFO", logger="app.admin"):
        r = client.post(RETURN, json={"thread_id": tid, "items": [_item()]})
    assert r.status_code == 502, r.text
    error = r.json()["error"]
    assert "Nothing was created" not in error
    assert "Could not confirm with Shopify" in error and "Shopify admin" in error
    assert "timeout" not in error  # the raw transport detail is never leaked
    audit = [rec.getMessage() for rec in caplog.records if "return_start" in rec.getMessage()]
    assert any("outcome=shopify_unconfirmed" in m and "override=policy" in m for m in audit), audit


# --------------------------------------------------------------------------- off switch (M2)


def test_switch_off_get_refuses_409_and_makes_no_shopify_call(client: TestClient) -> None:
    login_off(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order())
    r = client.get(f"{RETURN}?thread_id={tid}")
    assert r.status_code == 409, r.text
    assert fake.create_call == []  # no mutation
    assert fake.reads == 0  # the gate is BEFORE any order resolution / Shopify read
    detail = r.json()["detail"]
    assert detail["enabled"] is False and "disabled" in detail["error"]


def test_switch_off_post_refuses_409_and_creates_nothing(client: TestClient, caplog) -> None:
    login_off(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order())
    with caplog.at_level("INFO", logger="app.admin"):
        r = client.post(RETURN, json={"thread_id": tid, "items": [_item()]})
    assert r.status_code == 409, r.text
    body = r.json()
    assert body["ok"] is False and body["enabled"] is False
    assert "disabled" in body["error"]
    assert fake.create_call == [] and fake.reads == 0  # no mutation, no Shopify call at all
    # The refusal is audited (override=policy, like every other return_start branch).
    audit = [rec.getMessage() for rec in caplog.records if "return_start" in rec.getMessage()]
    assert any("outcome=disabled" in m and "override=policy" in m for m in audit), audit


def test_switch_on_get_carries_enabled_true(client: TestClient) -> None:
    login(client)  # login() enables the switch
    tid = _thread_for(THREAD_PHONE)
    _install(_order())
    r = client.get(f"{RETURN}?thread_id={tid}")
    assert r.status_code == 200, r.text
    assert r.json()["enabled"] is True


# --------------------------------------------------------------------------- pure units


def test_return_eligibility_delivered_cancelled_and_not_delivered() -> None:
    from app.admin.return_start import return_eligibility

    assert return_eligibility(_order()).code == "delivered"
    assert return_eligibility(_order(delivered=False)).code == "not_delivered"
    assert (
        return_eligibility(_order(cancelled_at="2026-12-01T00:00:00+00:00")).code == "cancelled"
    )


def test_sanitize_note_strips_controls_and_caps() -> None:
    from app.admin.return_start import sanitize_note

    assert sanitize_note("a\nb\tc") == "a b c"
    assert sanitize_note("   ") == ""
    assert sanitize_note(None) == ""
    assert len(sanitize_note("x" * 500)) == 255


def test_sanitize_note_strips_unicode_separators_and_bidi() -> None:
    from app.admin.return_start import sanitize_note

    # U+2028 line sep, U+2029 paragraph sep, U+202E right-to-left override, U+2066 isolate.
    assert sanitize_note("a\u2028b\u2029c") == "a b c"
    assert sanitize_note("x\u202ey\u2066z") == "x y z"
