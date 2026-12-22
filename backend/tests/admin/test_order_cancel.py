"""Admin "Cancel order" action (feature 2).

Cancels via ShopifyClient.cancel_order (notifyCustomer false), stores a required customer-facing
reason on the order note, and honours refund only for a paid order. Re-fetches the order LIVE and
ownership-checks it; refuses an already-cancelled order.
"""

import asyncio

from fastapi.testclient import TestClient

from app.core.cancel_source import (
    ADMIN_CANCEL_REASON_ACTION,
    CANCEL_NOTE_MARKER,
    read_admin_cancel_reason,
)
from app.deps import get_container
from app.shopify.errors import ShopifyThrottled, ShopifyUnavailable, ShopifyUserError
from app.shopify.models import CancelRequested, Money, Order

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
    gateways: tuple[str, ...] = ("Cash on Delivery (COD)",),
    note: str | None = None,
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
        payment_gateway_names=gateways,
        total=Money(amount="999.00", currency="INR"),
        customer_locale="en",
        note=note,
    )


class FakeShopify:
    def __init__(
        self,
        order: Order | None,
        *,
        cancel_error: Exception | None = None,
        note_error: Exception | None = None,
        get_order_error: Exception | None = None,
        refresh_error: Exception | None = None,
    ) -> None:
        self._order = order
        self.cancel_error = cancel_error
        self.note_error = note_error
        self.get_order_error = get_order_error
        # Raised by get_order ONLY after the cancel has committed (i.e. the post-cancel mirror
        # re-read), to model a read-back failure -> confirmed=False without breaking the pre-cancel
        # ownership resolve.
        self.refresh_error = refresh_error
        self.cancel_call: dict | None = None
        self.note_written: str | None = None
        self.tags_added: list[str] = []
        self.tags_removed: list[str] = []

    async def get_order(self, gid: str) -> Order | None:
        if self.get_order_error is not None:
            raise self.get_order_error
        if self.refresh_error is not None and self.cancel_call is not None:
            raise self.refresh_error
        return self._order if self._order is not None and self._order.gid == gid else None

    async def add_tags(self, auth, tags) -> None:
        self.tags_added.extend(tags)

    async def remove_tags(self, auth, tags) -> None:
        self.tags_removed.extend(tags)

    async def find_order_by_name(self, raw_name: str) -> Order | None:
        from app.shopify.models import normalize_order_name

        if self._order is not None and normalize_order_name(raw_name) == self._order.name:
            return self._order
        return None

    async def find_customer_orders_by_phone(self, phone_e164: str) -> list[Order]:
        return []

    async def cancel_order(self, auth, *, reason="CUSTOMER", restock=True, refund=False):
        if self.cancel_error is not None:
            raise self.cancel_error
        self.cancel_call = {"reason": reason, "restock": restock, "refund": refund}
        return CancelRequested(job_id="gid://shopify/Job/1")

    async def set_order_note(self, auth, note: str) -> None:
        if self.note_error is not None:
            raise self.note_error
        self.note_written = note


def _thread_for(phone: str) -> int:
    return asyncio.run(get_container().conversations.get_or_create(phone))


def _install(order: Order | None, **kwargs: object) -> FakeShopify:
    fake = FakeShopify(order, **kwargs)  # type: ignore[arg-type]
    get_container().shopify = fake  # type: ignore[assignment]
    return fake


def _post(client: TestClient, tid: int, **body: object) -> object:
    payload = {
        "thread_id": tid,
        "reason_category": "CUSTOMER",
        "customer_reason": "You asked us to cancel this order.",
    }
    payload.update(body)
    return client.post(f"/admin/orders/{ORDER_NAME}/cancel", json=payload)


# --------------------------------------------------------------------------- auth / ownership


def test_requires_auth(client: TestClient) -> None:
    r = client.post(
        f"/admin/orders/{ORDER_NAME}/cancel",
        json={"thread_id": 1, "reason_category": "CUSTOMER", "customer_reason": "x"},
    )
    assert r.status_code == 401


def test_order_not_owned_by_thread_is_404(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order(phone="+918888888888"))
    assert _post(client, tid).status_code == 404
    assert fake.cancel_call is None


# --------------------------------------------------------------------------- happy path


def test_cancel_cod_stores_reason_and_no_refund(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order(note="VIP customer"))
    r = _post(
        client,
        tid,
        reason_category="INVENTORY",
        customer_reason="Sorry, that item just went out of stock.",
        restock=True,
        refund=True,  # requested, but COD has nothing to refund -> forced off
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["refund_applied"] is False  # COD: refund forced off
    assert body["reason_stored"] is True
    assert fake.cancel_call == {"reason": "INVENTORY", "restock": True, "refund": False}
    # note preserves the existing staff note AND adds the marked customer-facing reason line (the
    # human-readable COPY for Shopify admin)
    assert fake.note_written is not None
    assert "VIP customer" in fake.note_written
    assert CANCEL_NOTE_MARKER in fake.note_written
    # the AUTHORITATIVE provenance the bot reads back lives in our own order_actions store
    entries = asyncio.run(
        get_container().ingest.find_order_actions_by_order_gid(
            ORDER_GID, ADMIN_CANCEL_REASON_ACTION
        )
    )
    assert read_admin_cancel_reason(entries) == "Sorry, that item just went out of stock."


def test_cancel_prepaid_applies_refund_when_requested(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order(financial_status="PAID", gateways=("Razorpay",)))
    r = _post(client, tid, refund=True)
    assert r.status_code == 200, r.text
    assert r.json()["refund_applied"] is True
    assert fake.cancel_call["refund"] is True


def test_cancel_prepaid_without_refund_flag_does_not_refund(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order(financial_status="PAID", gateways=("Razorpay",)))
    r = _post(client, tid, refund=False)
    assert r.status_code == 200, r.text
    assert r.json()["refund_applied"] is False
    assert fake.cancel_call["refund"] is False


# --------------------------------------------------------------------------- refusals / validation


def test_already_cancelled_is_409(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order(cancelled_at="2026-12-01T00:00:00Z"))
    r = _post(client, tid)
    assert r.status_code == 409, r.text
    assert fake.cancel_call is None


def test_blank_customer_reason_is_422(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order())
    r = _post(client, tid, customer_reason="   ")
    assert r.status_code == 422, r.text
    assert fake.cancel_call is None


def test_quotes_only_customer_reason_is_422(client: TestClient) -> None:
    # A reason that is only quote-like characters sanitizes to empty, so it is rejected (item 5).
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order())
    r = _post(client, tid, customer_reason='"""')
    assert r.status_code == 422, r.text
    assert fake.cancel_call is None


def test_bad_reason_category_is_422(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    _install(_order())
    r = _post(client, tid, reason_category="BOGUS")
    assert r.status_code == 422, r.text


# --------------------------------------------------------------------------- Shopify errors


def test_shopify_user_error_passed_through_502(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order(), cancel_error=ShopifyUserError(["Order already cancelled"]))
    r = _post(client, tid)
    assert r.status_code == 502, r.text
    assert "already cancelled" in r.json()["error"].lower()
    assert fake.note_written is None  # cancel failed -> no reason stored


def test_transport_error_clean_502(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    _install(_order(), cancel_error=ShopifyUnavailable("boom"))
    r = _post(client, tid)
    assert r.status_code == 502
    assert "boom" not in r.json()["error"]


def test_throttle_is_503(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    _install(_order(), cancel_error=ShopifyThrottled("cost"))
    r = _post(client, tid)
    assert r.status_code == 503


# ------------------------------------------------ reason-note write failure is reported, not fatal


def test_note_copy_write_failure_still_cancels_and_stores_provenance(client: TestClient) -> None:
    # The Shopify NOTE is only a human-readable copy; its failure must NOT clear reason_stored,
    # because the bot reads the authoritative reason from order_actions (which still wrote).
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order(), note_error=ShopifyUnavailable("note write failed"))
    r = _post(client, tid)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["reason_stored"] is True
    assert fake.cancel_call is not None  # the cancel DID commit
    entries = asyncio.run(
        get_container().ingest.find_order_actions_by_order_gid(
            ORDER_GID, ADMIN_CANCEL_REASON_ACTION
        )
    )
    assert read_admin_cancel_reason(entries) is not None


def test_reason_unstored_notice_is_accurate_and_combines_with_unconfirmed(
    client: TestClient, monkeypatch
) -> None:
    # When the AUTHORITATIVE provenance write fails (reason_stored False) AND the mirror read-back
    # fails (saved_unconfirmed), both notices must be surfaced -- the reason notice must not clobber
    # the saved_unconfirmed note -- and the wording must be accurate (the reason record failed; the
    # bot gives a general reason), NOT "could not be saved to Shopify" (item 5).
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order(), refresh_error=ShopifyUnavailable("readback boom"))
    ingest = get_container().ingest

    async def _boom(*args: object, **kwargs: object) -> None:
        raise ShopifyUnavailable("provenance boom")

    monkeypatch.setattr(ingest, "record_order_action", _boom)
    r = _post(client, tid)
    assert r.status_code == 200, r.text
    body = r.json()
    assert fake.cancel_call is not None  # the cancel DID commit
    assert body["reason_stored"] is False
    assert body["saved_unconfirmed"] is True
    note = body["note"].lower()
    assert "reload" in note  # the saved_unconfirmed note survived (not clobbered)
    assert "general reason" in note  # the reason-not-recorded notice is present
    assert "could not be saved to shopify" not in note  # inaccurate old wording is gone


# --------------------------------------------------------------- double-click / second-tab guard


def test_second_cancel_while_pending_is_409(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    # First cancel tags the order cancel_requested; the provisional tag is now on the live order.
    fake = _install(_order())
    assert _post(client, tid).status_code == 200
    assert fake.tags_added  # the provisional cancel_requested tag was written
    # Simulate the live re-fetch now showing that provisional tag (a racing second click/tab).
    pending = _order()
    pending = Order(
        gid=pending.gid,
        name=pending.name,
        email=pending.email,
        phone=pending.phone,
        shipping_phone=None,
        billing_phone=None,
        financial_status=pending.financial_status,
        fulfillment_status=None,
        cancelled_at=None,
        tags=tuple(fake.tags_added),
        payment_gateway_names=pending.payment_gateway_names,
        total=pending.total,
        customer_locale="en",
    )
    fake2 = _install(pending)
    r = _post(client, tid)
    assert r.status_code == 409, r.text
    assert fake2.cancel_call is None  # no second orderCancel fired
    assert fake2.tags_removed == []  # a pre-existing tag is NEVER removed by us
    assert "stuck" in r.json()["detail"].lower()  # 409 tells the admin how to clear it


# --------------------------------------------------- silent cancel: never enrolled in reconcile


def test_admin_cancel_is_silent_not_enrolled_in_reconcile(client: TestClient) -> None:
    # jobs/reconcile.run_reconcile_cancels scans mapping status 'cancel_requested' and WhatsApps the
    # customer cod_cancel. An admin cancel must be SILENT: it must never leave the order in that
    # state. On success the mapping goes terminally to 'cancelled' (reconcile ignores it).
    from app.store.base import MappingUpsert

    login(client)
    tid = _thread_for(THREAD_PHONE)
    ingest = get_container().ingest
    # Seed a mapping row for this order (as the order-created webhook would have), so the terminal
    # status transition is observable via get_mapping_status.
    ingest.mappings[ORDER_GID] = MappingUpsert(  # type: ignore[attr-defined]
        order_gid=ORDER_GID,
        order_name=ORDER_NAME,
        order_number_int=9001,
        phone_e164=THREAD_PHONE,
        customer_name=None,
        email=None,
        language="en",
        financial_status_at_create="PENDING",
        is_cod=True,
    )
    _install(_order())
    r = _post(client, tid)
    assert r.status_code == 200, r.text
    # On success the mapping is set terminally to 'cancelled' -- never the reconcile-triggering
    # 'cancel_requested' (that status is what WhatsApps the customer cod_cancel).
    assert asyncio.run(ingest.get_mapping_status(ORDER_GID)) == "cancelled"
    assert asyncio.run(ingest.get_mapping_status(ORDER_GID)) != "cancel_requested"
    # The order must NOT be claimable by the cancel-reconcile sweep (that sweep is the only path
    # that WhatsApps the customer cod_cancel). With the old 'cancel_requested' status it WOULD be.
    claimed = asyncio.run(ingest.orders_awaiting_cancel_reconcile())
    assert ORDER_GID not in claimed


# ---------------------------------------------------- stuck-state rollback on a failed cancel


def test_cancel_failure_rolls_back_our_tag_and_allows_retry(client: TestClient) -> None:
    login(client)
    tid = _thread_for(THREAD_PHONE)
    fake = _install(_order(), cancel_error=ShopifyUnavailable("boom"))
    r = _post(client, tid)
    assert r.status_code == 502, r.text
    # we added the provisional tag, so on failure we roll it back -> a retry is allowed
    assert fake.tags_added  # tag was added this request
    assert fake.tags_removed == fake.tags_added  # and rolled back
    # retry on a fresh (now untagged) order succeeds
    fake2 = _install(_order())
    r2 = _post(client, tid)
    assert r2.status_code == 200, r2.text
    assert fake2.cancel_call is not None
