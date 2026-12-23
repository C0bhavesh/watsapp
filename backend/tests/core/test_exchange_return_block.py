"""Gap M1 CLOSED (owner decision 2026-12-23): a CUSTOMER WhatsApp exchange on an order that has an
OPEN Shopify return is DECLINED by deterministic code (never the LLM) and handed off to a human.

The decision runs in ``core/conversation`` BEFORE the exchange agent / the LLM is reached, reusing
the shared ``core/return_guard`` classifier (and so ``ShopifyClient.get_return_context``)."""

import pytest

from app.admin.controls import AdminControls, save_controls
from app.channels.copy import SUPPORTED_LANGUAGES, copy_for
from app.core import conversation as conv
from app.core.conversation import _exchange_blocked_by_open_return
from app.shopify.errors import ShopifyGraphQLError, ShopifyThrottled, ShopifyUnavailable
from app.shopify.models import AuthorizedOrder, Order, ReturnContext, ReturnInfo
from tests.core.harness import PHONE, Harness, event, owned_order

GID = "gid://shopify/Order/1"
OTHER_GID = "gid://shopify/Order/2"


class _FakeReturns:
    def __init__(
        self,
        *,
        by_gid: dict[str, ReturnContext] | None = None,
        error: Exception | None = None,
    ) -> None:
        self._by_gid = by_gid or {}
        self._error = error
        self.seen: list[str] = []

    async def get_return_context(self, gid: str) -> ReturnContext:
        self.seen.append(gid)
        if self._error is not None:
            raise self._error
        return self._by_gid.get(gid, ReturnContext(open_returns=(), returnable_line_items=()))


def _order(gid: str) -> AuthorizedOrder:
    order = Order(
        gid=gid,
        name="tavas1",
        email=None,
        phone=PHONE,
        shipping_phone=None,
        billing_phone=None,
        financial_status="paid",
        fulfillment_status="FULFILLED",
        cancelled_at=None,
        tags=(),
        payment_gateway_names=(),
        total=None,
        customer_locale=None,
    )
    return AuthorizedOrder(order=order, verified_phone=PHONE)


def _open_ctx() -> ReturnContext:
    return ReturnContext(
        open_returns=(ReturnInfo(gid="gid://shopify/Return/5", status="OPEN"),),
        returnable_line_items=(),
    )


# --------------------------------------------------------------------------- the pure decision


async def test_no_orders_never_reads_and_proceeds() -> None:
    reader = _FakeReturns()
    assert await _exchange_blocked_by_open_return(reader, [], "en") is None
    assert reader.seen == []


async def test_clear_order_proceeds() -> None:
    reader = _FakeReturns()
    assert await _exchange_blocked_by_open_return(reader, [_order(GID)], "en") is None


async def test_open_return_declines_and_hands_off() -> None:
    reader = _FakeReturns(by_gid={GID: _open_ctx()})
    reply = await _exchange_blocked_by_open_return(reader, [_order(GID)], "en")
    assert reply is not None
    assert reply.handoff is True
    assert reply.text == copy_for("exchange_blocked_open_return", "en")
    # The specific reason rides as handoff_pre_ack so it is sent as message 1 (then case_opened).
    assert reply.handoff_pre_ack == reply.text


async def test_scope_denied_proceeds_fail_open() -> None:
    denied = ShopifyGraphQLError(["access denied"], ("ACCESS_DENIED",))
    reader = _FakeReturns(error=denied)
    assert await _exchange_blocked_by_open_return(reader, [_order(GID)], "en") is None


@pytest.mark.parametrize(
    "error",
    [ShopifyThrottled("busy"), ShopifyUnavailable("net"), ShopifyGraphQLError(["order not found"])],
)
async def test_non_scope_failure_hands_off(error: Exception) -> None:
    reader = _FakeReturns(error=error)
    reply = await _exchange_blocked_by_open_return(reader, [_order(GID)], "en")
    assert reply is not None and reply.handoff is True


async def test_only_the_senders_own_orders_are_read() -> None:
    # Ownership is enforced by the caller: the helper only ever reads the orders it is given, so
    # another customer's order (never in this list) can never affect this sender.
    reader = _FakeReturns()
    await _exchange_blocked_by_open_return(reader, [_order(GID)], "en")
    assert reader.seen == [GID]
    assert OTHER_GID not in reader.seen


@pytest.mark.parametrize("language", SUPPORTED_LANGUAGES)
async def test_decline_reply_exists_in_every_supported_language(language: str) -> None:
    reader = _FakeReturns(by_gid={GID: _open_ctx()})
    reply = await _exchange_blocked_by_open_return(reader, [_order(GID)], language)
    assert reply is not None
    assert reply.text == copy_for("exchange_blocked_open_return", language)
    assert reply.text.strip()


# --------------------------------------------------------------------------- wired into run_turn


class _OpenReturnShopify:
    """Only the reverse-rule read is exercised here (order resolution is monkeypatched)."""

    async def get_return_context(self, gid: str) -> ReturnContext:
        return _open_ctx()


async def test_run_turn_declines_without_invoking_the_llm_or_creating_an_exchange(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    await save_controls(
        h.c.config, AdminControls(send_mode="live", owner_alert_number="+919925491610")
    )

    async def _exchange_intent(*a: object, **k: object) -> str:
        return "exchange"

    async def _resolve(*a: object, **k: object) -> list[AuthorizedOrder]:
        return [owned_order("tavas1", GID)]

    async def _no_recover(*a: object, **k: object) -> tuple[list[AuthorizedOrder], None]:
        return [], None

    monkeypatch.setattr(conv, "classify_intent", _exchange_intent)
    monkeypatch.setattr(conv, "resolve_by_phone", _resolve)
    monkeypatch.setattr(conv, "_recover_order_by_name", _no_recover)
    monkeypatch.setattr(h.c, "shopify", _OpenReturnShopify())

    await conv.run_turn(h.c, event("I want to exchange this for a different size", "wamid.ex1"))

    # The real agent dispatch is stubbed in the harness to RECORD into h.contexts; the guard must
    # short-circuit BEFORE it, so the exchange agent (and the LLM provider inside it) is never run.
    assert h.contexts == []
    # No exchange record was created.
    assert await h.c.exchanges.list_for_phone(PHONE) == []
    # Two messages: the specific "a return is already open" reason, then the standard 48-hour ack.
    assert h.sent == [
        copy_for("exchange_blocked_open_return", "en"),
        copy_for("case_opened", "en"),
    ]
    # A support case was opened and the owner was paged (the handoff mechanism).
    cid = await h.conversation_id()
    assert await h.c.cases.get_open(cid) is not None
    assert len(h.ops_alerts) == 1
