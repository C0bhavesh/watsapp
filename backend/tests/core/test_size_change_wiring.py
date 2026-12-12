"""Task 14: the exchange agent's size-change FACTS become a Confirm/Keep button message, built
by the deterministic offer step. No mutation ever happens on this path."""

import pytest

from app.admin.controls import AdminControls, save_controls
from app.agents.base import AgentReply
from app.channels.copy import copy_for
from app.channels.whatsapp_sender import SendResult
from app.core import conversation as conv
from app.core.size_change import SizeChangeFacts, encode_size_payload
from app.shopify.models import LineItem, Money, Order, ProductVariantInfo
from tests.core.harness import PHONE, Harness, event

GID = "gid://shopify/Order/1"
OLD = "gid://shopify/ProductVariant/1"
NEW = "gid://shopify/ProductVariant/2"
LINE_GID = "gid://shopify/LineItem/10"
PRODUCT = "gid://shopify/Product/5"


def _variant(vid: str, size: str, *, available: bool = True) -> ProductVariantInfo:
    return ProductVariantInfo(vid, size, "1099.00", (("Color", "Black"), ("Size", size)), available)


_VARIANTS = [_variant(OLD, "M"), _variant(NEW, "L")]


def _order(**kw: object) -> Order:
    line = LineItem(title="Kurta", quantity=1, variant_title="Black / M",
                    price=Money("1099.00", "INR"), gid=LINE_GID, variant_gid=OLD,
                    product_gid=PRODUCT)
    base: dict[str, object] = dict(
        gid=GID, name="tavas6220", email=None, phone=PHONE, shipping_phone=None,
        billing_phone=None, financial_status="PENDING", fulfillment_status="UNFULFILLED",
        cancelled_at=None, tags=(), payment_gateway_names=("Cash on Delivery",),
        total=Money("1099.00", "INR"), customer_locale=None, line_items=(line,),
    )
    base.update(kw)
    return Order(**base)  # type: ignore[arg-type]


class _WiringShopify:
    def __init__(self, order: Order, variants=_VARIANTS) -> None:
        self._order = order
        self._variants = variants

    async def get_order(self, gid: str) -> Order | None:
        return self._order if self._order.gid == gid else None

    async def find_order_by_name(self, raw_name: str) -> Order | None:
        return None

    async def find_customer_orders_by_phone(self, phone_e164: str) -> list[Order]:
        return []

    async def get_product_variants(self, product_gid: str) -> list[ProductVariantInfo]:
        return list(self._variants)

    async def edit_order_variant(self, *a: object, **k: object) -> None:
        raise AssertionError("the offer step must NEVER mutate")

    async def add_tags(self, *a: object, **k: object) -> None:
        raise AssertionError("the offer step must NEVER mutate")


@pytest.fixture
def buttons(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, list[tuple[str, str]]]]:
    recorded: list[tuple[str, str, list[tuple[str, str]]]] = []

    async def _send_buttons(http, cfg, to, body_text, btns, timeout=20.0):  # type: ignore[no-untyped-def]
        recorded.append((to, body_text, list(btns)))
        return SendResult(ok=True, status_code=200, wamid="wamid.btn", error=None)

    monkeypatch.setattr(conv, "send_buttons", _send_buttons)
    return recorded


async def _arm(h: Harness, monkeypatch: pytest.MonkeyPatch, order: Order, *, variants=_VARIANTS,
               send_mode: str = "live") -> None:
    await save_controls(h.c.config, AdminControls(
        send_mode=send_mode, size_change="on", owner_alert_number="+919925491610"))
    monkeypatch.setattr(h.c, "shopify", _WiringShopify(order, variants))

    async def _exchange_intent(*a: object, **k: object) -> str:
        return "exchange"

    monkeypatch.setattr(conv, "classify_intent", _exchange_intent)
    h.replies.append(AgentReply(text="Let me check that size for you.",
                                size_change=SizeChangeFacts(GID, None, "L")))


async def test_eligible_sends_a_confirm_button_not_text(
    h: Harness, monkeypatch: pytest.MonkeyPatch, buttons: list
) -> None:
    await _arm(h, monkeypatch, _order())
    await conv.run_turn(h.c, event("Size m karnii haii", "wamid.s1"))
    assert len(buttons) == 1
    to, body, btns = buttons[0]
    assert "tavas6220" in body and len(btns) == 2
    assert btns[0] == (encode_size_payload(GID, LINE_GID, OLD, NEW),
                       copy_for("size_change_confirm_title", "en"))
    assert h.sent == []  # no plain text went out
    assert await h.unanswered() == []
    cid = await h.conversation_id()
    history = await h.c.conversations.recent_messages(cid, 10)
    assert history[-1].role == "assistant" and history[-1].content == body


async def test_out_of_stock_opens_a_case_with_the_generic_ack(
    h: Harness, monkeypatch: pytest.MonkeyPatch, buttons: list
) -> None:
    await _arm(h, monkeypatch, _order(),
               variants=[_variant(OLD, "M"), _variant(NEW, "L", available=False)])
    await conv.run_turn(h.c, event("Size m karnii haii", "wamid.s2"))
    assert buttons == []
    assert h.sent == [copy_for("case_opened", "en")]
    cid = await h.conversation_id()
    case = await h.c.cases.get_open(cid)
    assert case is not None and case.category == "other"
    assert len(h.ops_alerts) == 1


async def test_fulfilled_order_is_too_late_no_case(
    h: Harness, monkeypatch: pytest.MonkeyPatch, buttons: list
) -> None:
    await _arm(h, monkeypatch, _order(fulfillment_status="FULFILLED"))
    await conv.run_turn(h.c, event("Size m karnii haii", "wamid.s3"))
    assert buttons == []
    assert h.sent == [copy_for("size_change_too_late", "en")]
    cid = await h.conversation_id()
    assert await h.c.cases.get_open(cid) is None


async def test_shadow_mode_sends_nothing_but_persists_the_offer(
    h: Harness, monkeypatch: pytest.MonkeyPatch, buttons: list
) -> None:
    await _arm(h, monkeypatch, _order(), send_mode="shadow")
    await conv.run_turn(h.c, event("Size m karnii haii", "wamid.s4"))
    assert buttons == [] and h.sent == []
    cid = await h.conversation_id()
    assert await h.c.cases.get_open(cid) is None
    assert await h.unanswered() == []
    history = await h.c.conversations.recent_messages(cid, 10)
    assert history[-1].role == "assistant" and "tavas6220" in history[-1].content
