"""Task 16: replay the two flagged live chats end to end as a regression.

1. Amount chat -- "how much to pay on delivery" -> the order total, COD amount-to-pay included,
   only when the ``amount`` reveal field is on.
2. Size chat -- "Size m karnii haii" -> a Confirm/Keep button, and the Confirm tap applies the
   edit, tags the order, audits ``ok`` and confirms; a re-tap is idempotent.
3. The out-of-stock variant of chat 2 -> a case, an owner alert, the generic 48-hour ack.
"""

from dataclasses import replace

import pytest

from app.admin.controls import AdminControls, save_controls
from app.agents.base import DEFAULT_REVEAL_FIELDS, AgentReply
from app.agents.order_tracking import run as order_tracking_run
from app.channels.copy import copy_for
from app.channels.whatsapp_inbound import InboundButton
from app.channels.whatsapp_sender import SendResult
from app.core import conversation as conv
from app.core.size_change import encode_size_payload
from app.shopify.models import (
    AuthorizedOrder,
    LineItem,
    Money,
    Order,
    ProductVariantInfo,
    ReturnContext,
)
from tests.agents.test_order_tracking import _CapturingProvider, _context
from tests.agents.test_order_tracking import _order as _ot_order
from tests.core.harness import PHONE, Harness, event

GID = "gid://shopify/Order/1"
OLD = "gid://shopify/ProductVariant/1"
NEW = "gid://shopify/ProductVariant/2"
XL = "gid://shopify/ProductVariant/3"
LINE_GID = "gid://shopify/LineItem/10"
PRODUCT = "gid://shopify/Product/5"
WA_ID = "919999999999"


# ----- chat 1: amount disclosure (real order_tracking agent) -------------------------------------


async def test_amount_chat_states_the_cod_amount_to_pay_when_enabled() -> None:
    provider = _CapturingProvider(text='{"reply": "Your order total is Rs 1099, pay on delivery."}')
    order = replace(
        _ot_order("tavas6220", PHONE, fulfillment_status="UNFULFILLED"),
        total=Money("1099.00", "INR"),
        financial_status="PENDING",
    )
    authorized = AuthorizedOrder(order=order, verified_phone=PHONE)
    context = _context(
        provider,
        "Kitna payment karna hai cod mai",
        [authorized],
        reveal_fields=("order_number", "status", "amount"),
    )
    await order_tracking_run(context)
    assert provider.captured_messages is not None
    prompt = provider.captured_messages[0].content
    assert "Order total: ₹1099 (Cash on Delivery: this is the amount to pay on delivery)" in prompt


async def test_amount_chat_withholds_the_amount_when_not_enabled() -> None:
    provider = _CapturingProvider(text='{"reply": "ok"}')
    order = replace(
        _ot_order("tavas6220", PHONE, fulfillment_status="UNFULFILLED"),
        total=Money("1099.00", "INR"),
        financial_status="PENDING",
    )
    authorized = AuthorizedOrder(order=order, verified_phone=PHONE)
    context = _context(
        provider, "Kitna payment karna hai", [authorized], reveal_fields=DEFAULT_REVEAL_FIELDS
    )
    await order_tracking_run(context)
    assert provider.captured_messages is not None
    prompt = provider.captured_messages[0].content
    # The amount-guidance paragraph always names the "Order total" line, so check the RENDERED
    # amount is absent rather than the words.
    assert "Order total: ₹1099" not in prompt and "1099" not in prompt


# ----- chat 2 + 3: size change end to end --------------------------------------------------------


def _variant(vid: str, size: str, *, available: bool = True) -> ProductVariantInfo:
    return ProductVariantInfo(vid, size, "1099.00", (("Color", "Black"), ("Size", size)), available)


def _order() -> Order:
    line = LineItem(
        title="Kurta",
        quantity=1,
        variant_title="Black / M",
        price=Money("1099.00", "INR"),
        gid=LINE_GID,
        variant_gid=OLD,
        product_gid=PRODUCT,
    )
    return Order(
        gid=GID,
        name="tavas6220",
        email=None,
        phone=PHONE,
        shipping_phone=None,
        billing_phone=None,
        financial_status="PENDING",
        fulfillment_status="UNFULFILLED",
        cancelled_at=None,
        tags=(),
        payment_gateway_names=("Cash on Delivery",),
        total=Money("1099.00", "INR"),
        customer_locale=None,
        line_items=(line,),
    )


class _ReplayShopify:
    def __init__(self, order: Order, variants: list[ProductVariantInfo]) -> None:
        self._order = order
        self.variants = variants
        self.edit_calls: list[tuple[str, str]] = []
        self.tag_calls: list[tuple[str, list[str]]] = []

    async def get_order(self, gid: str) -> Order | None:
        return self._order if self._order.gid == gid else None

    async def find_order_by_name(self, raw_name: str) -> Order | None:
        return None

    async def find_customer_orders_by_phone(self, phone_e164: str) -> list[Order]:
        return []

    async def get_product_variants(self, product_gid: str) -> list[ProductVariantInfo]:
        return list(self.variants)

    async def get_return_context(self, gid: str) -> ReturnContext:
        return ReturnContext(open_returns=(), returnable_line_items=())

    async def edit_order_variant(
        self,
        auth,
        *,
        old_variant_gid,
        new_variant_gid,
        quantity,  # type: ignore[no-untyped-def]
        expected_total,
    ) -> None:
        self.edit_calls.append((old_variant_gid, new_variant_gid))

    async def add_tags(self, auth, tags) -> None:  # type: ignore[no-untyped-def]
        self.tag_calls.append((auth.order.gid, list(tags)))
        self._order = replace(self._order, tags=self._order.tags + tuple(tags))


@pytest.fixture
def replay_buttons(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, list[tuple[str, str]]]]:
    recorded: list[tuple[str, str, list[tuple[str, str]]]] = []

    async def _send_buttons(http, cfg, to, body_text, btns, timeout=20.0):  # type: ignore[no-untyped-def]
        recorded.append((to, body_text, list(btns)))
        return SendResult(ok=True, status_code=200, wamid="wamid.btn", error=None)

    monkeypatch.setattr(conv, "send_buttons", _send_buttons)
    return recorded


async def _arm(h: Harness, monkeypatch: pytest.MonkeyPatch, shopify: _ReplayShopify) -> None:
    from app.core import order_actions

    await save_controls(
        h.c.config,
        AdminControls(send_mode="live", size_change="on", owner_alert_number="+919925491610"),
    )
    monkeypatch.setattr(h.c, "shopify", shopify)

    async def _exchange(*a: object, **k: object) -> str:
        return "exchange"

    monkeypatch.setattr(conv, "classify_intent", _exchange)

    # The deterministic tap path sends through order_actions.send_text (not conv.send_text); route
    # it to the same recorder so the tap replies are observable alongside the conversation's.
    async def _tap_send_text(http, cfg, to, body, timeout=20.0):  # type: ignore[no-untyped-def]
        h.sent.append(body)
        return SendResult(ok=True, status_code=200, wamid="w", error=None)

    monkeypatch.setattr(order_actions, "send_text", _tap_send_text)


def _confirm_button() -> InboundButton:
    return InboundButton(
        message_id="wamid.tap1",
        wa_id=WA_ID,
        payload=encode_size_payload(GID, LINE_GID, OLD, NEW),
        button_text="",
        context_message_id=None,
        timestamp="",
    )


async def test_size_chat_offer_then_confirm_tap_edits_and_is_idempotent(
    h: Harness, monkeypatch: pytest.MonkeyPatch, replay_buttons: list
) -> None:
    from app.core.order_actions import dispatch_button
    from app.core.size_change import SizeChangeFacts

    shopify = _ReplayShopify(_order(), [_variant(OLD, "M"), _variant(NEW, "L"), _variant(XL, "XL")])
    await _arm(h, monkeypatch, shopify)
    h.replies.append(
        AgentReply(
            text="Let me check that size for you.", size_change=SizeChangeFacts(GID, None, "L")
        )
    )

    await conv.run_turn(h.c, event("Size m karnii haii", "wamid.s1"))
    assert len(replay_buttons) == 1 and len(replay_buttons[0][2]) == 2
    assert h.sent == []

    # The Confirm tap: the only mutation point.
    await dispatch_button(h.c, _confirm_button())
    assert shopify.edit_calls == [(OLD, NEW)]
    assert shopify.tag_calls == [(GID, ["size-changed"])]
    rows = await h.c.ingest.find_order_actions_by_wa_ids([WA_ID])
    assert [(r.action, r.result) for r in rows] == [
        ("size_change_requested", "started"),
        ("size_change_requested", "ok"),
    ]
    assert h.sent == [
        copy_for("size_change_done", "en").format(order="tavas6220", product="Kurta", new="L")
    ]

    # A second Confirm tap is idempotent: no second edit.
    await dispatch_button(h.c, replace(_confirm_button(), message_id="wamid.tap2"))
    assert shopify.edit_calls == [(OLD, NEW)]
    assert h.sent[-1] == copy_for("size_change_already", "en")


async def test_size_chat_out_of_stock_opens_a_case(
    h: Harness, monkeypatch: pytest.MonkeyPatch, replay_buttons: list
) -> None:
    from app.core.size_change import SizeChangeFacts

    shopify = _ReplayShopify(_order(), [_variant(OLD, "M"), _variant(NEW, "L", available=False)])
    await _arm(h, monkeypatch, shopify)
    h.replies.append(
        AgentReply(
            text="Let me check that size for you.", size_change=SizeChangeFacts(GID, None, "L")
        )
    )

    await conv.run_turn(h.c, event("Size m karnii haii", "wamid.s2"))
    assert replay_buttons == []
    # The specific out-of-stock reason first, then the standard 48-hour case ack (owner 2026-12-12).
    assert h.sent == [
        copy_for("size_change_unavailable", "en").format(new="L"),
        copy_for("case_opened", "en"),
    ]
    cid = await h.conversation_id()
    case = await h.c.cases.get_open(cid)
    assert case is not None and case.category == "other"
    assert len(h.ops_alerts) == 1
    assert shopify.edit_calls == []
