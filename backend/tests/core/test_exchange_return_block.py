"""Gap M1 CLOSED (owner decision 2026-12-23): a CUSTOMER WhatsApp exchange on an order that has an
OPEN Shopify return is DECLINED by deterministic code (never the LLM) and handed off to a human.

The decision runs in ``core/conversation`` BEFORE the exchange agent / the LLM is reached, reusing
the shared ``core/return_guard`` classifier (and so ``ShopifyClient.get_return_context``). It reads
ONLY orders the exchange flow could act on (not cancelled and inside the 48h window), so an old or
cancelled order with an open return can never block or hand off an exchange on a newer eligible one.
"""

from datetime import UTC, datetime, timedelta

import pytest

from app.admin.controls import AdminControls, save_controls
from app.channels.copy import SUPPORTED_LANGUAGES, copy_for
from app.core import conversation as conv
from app.core.conversation import _exchange_blocked_by_open_return
from app.shopify.errors import ShopifyGraphQLError, ShopifyThrottled, ShopifyUnavailable
from app.shopify.models import (
    AuthorizedOrder,
    Fulfillment,
    Order,
    ReturnContext,
    ReturnInfo,
)
from tests.core.harness import PHONE, Harness, event

GID = "gid://shopify/Order/1"
GID_B = "gid://shopify/Order/2"
OLD_GID = "gid://shopify/Order/old"

_DELIVERED_RECENT = (datetime.now(UTC) - timedelta(hours=6)).isoformat()
_DELIVERED_OLD = (datetime.now(UTC) - timedelta(days=40)).isoformat()


class _FakeReturns:
    def __init__(
        self,
        *,
        by_gid: dict[str, ReturnContext] | None = None,
        errors: dict[str, Exception] | None = None,
        error: Exception | None = None,
    ) -> None:
        self._by_gid = by_gid or {}
        self._errors = errors or {}
        self._error = error
        self.seen: list[str] = []

    async def get_return_context(self, gid: str) -> ReturnContext:
        self.seen.append(gid)
        if gid in self._errors:
            raise self._errors[gid]
        if self._error is not None:
            raise self._error
        return self._by_gid.get(gid, ReturnContext(open_returns=(), returnable_line_items=()))


def _order(
    gid: str, *, delivered_at: str | None = _DELIVERED_RECENT, cancelled_at: str | None = None
) -> AuthorizedOrder:
    fulfillments: tuple[Fulfillment, ...] = ()
    if delivered_at is not None:
        fulfillments = (
            Fulfillment(
                gid=f"gid://f/{gid}",
                status="SUCCESS",
                tracking_company=None,
                tracking_number=None,
                tracking_url=None,
                delivered_at=delivered_at,
            ),
        )
    order = Order(
        gid=gid,
        name="tavas1",
        email=None,
        phone=PHONE,
        shipping_phone=None,
        billing_phone=None,
        financial_status="paid",
        fulfillment_status="FULFILLED" if delivered_at is not None else None,
        cancelled_at=cancelled_at,
        tags=(),
        payment_gateway_names=(),
        total=None,
        customer_locale=None,
        fulfillments=fulfillments,
    )
    return AuthorizedOrder(order=order, verified_phone=PHONE)


def _eligible(gid: str = GID) -> AuthorizedOrder:
    return _order(gid)


def _ineligible_old(gid: str = OLD_GID) -> AuthorizedOrder:
    return _order(gid, delivered_at=_DELIVERED_OLD)


def _cancelled(gid: str = GID) -> AuthorizedOrder:
    return _order(gid, cancelled_at="2026-12-01T00:00:00+00:00")


def _open_ctx() -> ReturnContext:
    return ReturnContext(
        open_returns=(ReturnInfo(gid="gid://shopify/Return/5", status="OPEN"),),
        returnable_line_items=(),
    )


async def _decide(reader: _FakeReturns, orders: list[AuthorizedOrder], language: str = "en"):
    return await _exchange_blocked_by_open_return(reader, orders, language, datetime.now(UTC))


# --------------------------------------------------------------------------- the pure decision


async def test_no_orders_never_reads_and_proceeds() -> None:
    reader = _FakeReturns()
    decision = await _decide(reader, [])
    assert decision.reply is None and decision.scope_denied is False
    assert reader.seen == []


async def test_eligible_clear_order_proceeds() -> None:
    reader = _FakeReturns()
    decision = await _decide(reader, [_eligible()])
    assert decision.reply is None
    assert reader.seen == [GID]


async def test_eligible_open_return_declines_and_hands_off() -> None:
    reader = _FakeReturns(by_gid={GID: _open_ctx()})
    decision = await _decide(reader, [_eligible()])
    assert decision.reply is not None
    assert decision.reply.handoff is True
    assert decision.reply.text == copy_for("exchange_blocked_open_return", "en")
    # The specific reason rides as handoff_pre_ack so it is sent as message 1 (then case_opened).
    assert decision.reply.handoff_pre_ack == decision.reply.text


async def test_scope_denied_on_eligible_order_hands_off_fail_closed() -> None:
    # A missing read_returns scope now FAILS CLOSED exactly like an unavailable read: decline +
    # hand off, and flag scope_denied so the caller records the owner-visible scope-loss event. The
    # state is UNKNOWN (no return was actually read), so the NEUTRAL copy is used -- it must never
    # claim a return is open.
    denied = ShopifyGraphQLError(["access denied"], ("ACCESS_DENIED",))
    decision = await _decide(_FakeReturns(error=denied), [_eligible()])
    assert decision.reply is not None and decision.reply.handoff is True
    assert decision.reply.text == copy_for("exchange_blocked_unavailable", "en")
    assert decision.scope_denied is True


@pytest.mark.parametrize(
    "error",
    [ShopifyThrottled("busy"), ShopifyUnavailable("net"), ShopifyGraphQLError(["order not found"])],
)
async def test_unavailable_on_eligible_order_hands_off(error: Exception) -> None:
    # An unavailable read also leaves the state UNKNOWN -> hand off with the NEUTRAL copy.
    decision = await _decide(_FakeReturns(error=error), [_eligible()])
    assert decision.reply is not None and decision.reply.handoff is True
    assert decision.reply.text == copy_for("exchange_blocked_unavailable", "en")
    assert decision.scope_denied is False


async def test_old_order_with_open_return_does_not_block_a_newer_eligible_order() -> None:
    # item 1: the exchange flow could never act on the old (out-of-window) order, so its open
    # return is never read and cannot block/hand off an exchange on the newer eligible one.
    reader = _FakeReturns(by_gid={OLD_GID: _open_ctx()})
    decision = await _decide(reader, [_ineligible_old(), _eligible()])
    assert decision.reply is None
    assert OLD_GID not in reader.seen
    assert GID in reader.seen


async def test_eligible_return_reads_respect_the_concurrency_bound() -> None:
    # finding 5: with many eligible orders the open-return reads are concurrent but bounded by
    # Semaphore(_MAX_CONCURRENT_RETURN_READS) so a customer with several eligible orders cannot fan
    # out an unbounded burst of Shopify reads. A slow fake reader records the max simultaneous
    # in-flight reads; with 6 eligible orders it must never exceed the bound (3).
    import asyncio

    from app.core.conversation import _MAX_CONCURRENT_RETURN_READS

    class _SlowCounting:
        def __init__(self) -> None:
            self.in_flight = 0
            self.max_in_flight = 0

        async def get_return_context(self, gid: str) -> ReturnContext:
            self.in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self.in_flight)
            try:
                await asyncio.sleep(0.01)
            finally:
                self.in_flight -= 1
            return ReturnContext(open_returns=(), returnable_line_items=())

    reader = _SlowCounting()
    orders = [_eligible(f"gid://shopify/Order/{i}") for i in range(6)]
    decision = await _decide(reader, orders)
    assert decision.reply is None
    assert reader.max_in_flight <= _MAX_CONCURRENT_RETURN_READS == 3


async def test_throttle_on_an_ineligible_order_does_not_hand_off() -> None:
    # item 1: an ineligible order is never read, so even a throttle on it cannot force a hand off.
    reader = _FakeReturns(error=ShopifyThrottled("busy"))
    decision = await _decide(reader, [_ineligible_old()])
    assert decision.reply is None
    assert reader.seen == []


async def test_cancelled_order_is_skipped() -> None:
    reader = _FakeReturns(by_gid={GID: _open_ctx()})
    decision = await _decide(reader, [_cancelled(GID)])
    assert decision.reply is None
    assert reader.seen == []


async def test_eligible_open_blocks_in_a_multi_order_batch() -> None:
    # item 7: order A clear, order B open -> hand off.
    reader = _FakeReturns(by_gid={GID_B: _open_ctx()})
    decision = await _decide(reader, [_eligible(GID), _eligible(GID_B)])
    assert decision.reply is not None and decision.reply.handoff is True


async def test_scope_denied_first_then_open_second_hands_off() -> None:
    # item 7: a scope-denied read on one eligible order plus an OPEN return on another -> hand off
    # either way. The scope_denied flag is still set (the scope loss is real and owner-visible),
    # so the caller records the scope-loss event even when an OPEN return is also present.
    denied = ShopifyGraphQLError(["access denied"], ("ACCESS_DENIED",))
    reader = _FakeReturns(by_gid={GID_B: _open_ctx()}, errors={GID: denied})
    decision = await _decide(reader, [_eligible(GID), _eligible(GID_B)])
    assert decision.reply is not None and decision.reply.handoff is True
    assert decision.scope_denied is True


async def test_only_the_senders_own_eligible_orders_are_read() -> None:
    reader = _FakeReturns()
    await _decide(reader, [_eligible(GID)])
    assert reader.seen == [GID]
    assert GID_B not in reader.seen


@pytest.mark.parametrize("language", SUPPORTED_LANGUAGES)
async def test_decline_reply_exists_in_every_supported_language(language: str) -> None:
    reader = _FakeReturns(by_gid={GID: _open_ctx()})
    decision = await _decide(reader, [_eligible()], language)
    assert decision.reply is not None
    assert decision.reply.text == copy_for("exchange_blocked_open_return", language)
    assert decision.reply.text.strip()


# --------------------------------------------------------------------------- wired into run_turn


class _WiringReturns:
    def __init__(self, *, ctx: ReturnContext | None = None, error: Exception | None = None) -> None:
        self._ctx = ctx or ReturnContext(open_returns=(), returnable_line_items=())
        self._error = error
        self.calls = 0

    async def get_return_context(self, gid: str) -> ReturnContext:
        self.calls += 1
        if self._error is not None:
            raise self._error
        return self._ctx


async def _arm_exchange(
    h: Harness,
    monkeypatch: pytest.MonkeyPatch,
    *,
    orders: list[AuthorizedOrder],
    shopify: object,
) -> None:
    await save_controls(
        h.c.config, AdminControls(send_mode="live", owner_alert_number="+919925491610")
    )

    async def _resolve(*a: object, **k: object) -> list[AuthorizedOrder]:
        return list(orders)

    async def _no_recover(*a: object, **k: object) -> tuple[list[AuthorizedOrder], None]:
        return [], None

    monkeypatch.setattr(conv, "resolve_by_phone", _resolve)
    monkeypatch.setattr(conv, "_recover_order_by_name", _no_recover)
    monkeypatch.setattr(h.c, "shopify", shopify)


async def _intent(name: str) -> str:
    return name


async def test_run_turn_declines_without_invoking_the_llm_or_creating_an_exchange(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(conv, "classify_intent", lambda *a, **k: _intent("exchange"))
    await _arm_exchange(
        h, monkeypatch, orders=[_eligible()], shopify=_WiringReturns(ctx=_open_ctx())
    )
    await conv.run_turn(h.c, event("I want to exchange this for a different size", "wamid.ex1"))

    # The real agent dispatch is stubbed in the harness to RECORD into h.contexts; the guard must
    # short-circuit BEFORE it, so the exchange agent (and the LLM provider inside it) is never run.
    assert h.contexts == []
    assert await h.c.exchanges.list_for_phone(PHONE) == []
    assert h.sent == [
        copy_for("exchange_blocked_open_return", "en"),
        copy_for("case_opened", "en"),
    ]
    cid = await h.conversation_id()
    assert await h.c.cases.get_open(cid) is not None
    assert len(h.ops_alerts) == 1


async def test_run_turn_scope_denied_hands_off_and_records_a_scope_denied_event(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[tuple[str, str]] = []

    async def _fake_record(c: object, kind: str, detail: str = "", severity: str = "error") -> None:
        events.append((kind, detail))

    denied = ShopifyGraphQLError(["access denied"], ("ACCESS_DENIED",))
    monkeypatch.setattr(conv, "classify_intent", lambda *a, **k: _intent("exchange"))
    monkeypatch.setattr(conv, "record_event", _fake_record)
    await _arm_exchange(
        h, monkeypatch, orders=[_eligible()], shopify=_WiringReturns(error=denied)
    )
    await conv.run_turn(h.c, event("exchange please", "wamid.deg"))

    # Scope-denied now FAILS CLOSED: the agent is NOT reached (no exchange is promised/created), the
    # customer is declined + handed off, and a single owner-visible scope-loss event is recorded --
    # under KIND_RETURN_SCOPE_DENIED (security M1/M5), NOT a TURN_KIND, so it never drives the
    # turn_degraded alert.
    from app.core.health import KIND_RETURN_SCOPE_DENIED
    from app.core.health_rules import TURN_KINDS

    assert h.contexts == []
    # State UNKNOWN (no return was read), so the NEUTRAL copy is sent -- never the open-return copy
    # that would falsely claim a return is already open.
    assert h.sent[:1] == [copy_for("exchange_blocked_unavailable", "en")]
    cid = await h.conversation_id()
    assert await h.c.cases.get_open(cid) is not None
    assert events == [(KIND_RETURN_SCOPE_DENIED, "exchange_return_scope_denied")]
    assert KIND_RETURN_SCOPE_DENIED not in TURN_KINDS


async def test_run_turn_unavailable_hands_off(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(conv, "classify_intent", lambda *a, **k: _intent("exchange"))
    await _arm_exchange(
        h, monkeypatch, orders=[_eligible()], shopify=_WiringReturns(error=ShopifyThrottled("x"))
    )
    await conv.run_turn(h.c, event("exchange please", "wamid.unavail"))
    assert h.contexts == []  # a non-scope failure hands off before the agent
    # Unavailable read -> state UNKNOWN -> NEUTRAL copy (must not claim a return is open).
    assert h.sent[:1] == [copy_for("exchange_blocked_unavailable", "en")]
    cid = await h.conversation_id()
    assert await h.c.cases.get_open(cid) is not None


async def test_order_tracking_turn_never_reads_returns(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    shopify = _WiringReturns(ctx=_open_ctx())
    monkeypatch.setattr(conv, "classify_intent", lambda *a, **k: _intent("order_tracking"))
    await _arm_exchange(h, monkeypatch, orders=[_eligible()], shopify=shopify)
    await conv.run_turn(h.c, event("where is my order", "wamid.ot"))
    # The reverse rule only runs for the exchange intent -- order_tracking must never read returns.
    assert shopify.calls == 0
    assert len(h.contexts) == 1


async def test_repeated_exchange_with_open_case_opens_no_second_case_or_page(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(conv, "classify_intent", lambda *a, **k: _intent("exchange"))
    await _arm_exchange(
        h, monkeypatch, orders=[_eligible()], shopify=_WiringReturns(ctx=_open_ctx())
    )
    await conv.run_turn(h.c, event("I want to exchange this", "wamid.r1"))
    cid = await h.conversation_id()
    first_case = await h.c.cases.get_open(cid)
    assert first_case is not None
    sent_after_first = len(h.sent)
    alerts_after_first = len(h.ops_alerts)

    # A second exchange request while the case is still open: still declined by the guard, but the
    # existing-case handoff is a QUIET follow-up -- no second message, no second case, no re-page.
    await conv.run_turn(h.c, event("still want to exchange", "wamid.r2"))
    assert len(h.sent) == sent_after_first
    assert len(h.ops_alerts) == alerts_after_first
    again = await h.c.cases.get_open(cid)
    assert again is not None and again.id == first_case.id
