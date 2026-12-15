"""Task 14: the exchange agent's size-change FACTS become a Confirm/Keep button message, built
by the deterministic offer step. No mutation ever happens on this path."""

from dataclasses import replace

import pytest

from app.admin.controls import AdminControls, save_controls
from app.agents.base import AgentReply
from app.agents.exchange import run as exchange_run
from app.channels.copy import copy_for
from app.channels.whatsapp_sender import SendResult
from app.core import conversation as conv
from app.core import size_change_flow as scf
from app.core.size_change import SizeChangeFacts, encode_size_payload
from app.shopify.models import LineItem, Money, Order, ProductVariantInfo
from tests.agents.test_exchange import _CapturingProvider, _FakeExchangeStore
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
    line = LineItem(
        title="Kurta",
        quantity=1,
        variant_title="Black / M",
        price=Money("1099.00", "INR"),
        gid=LINE_GID,
        variant_gid=OLD,
        product_gid=PRODUCT,
    )
    base: dict[str, object] = dict(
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


async def _arm(
    h: Harness,
    monkeypatch: pytest.MonkeyPatch,
    order: Order,
    *,
    variants=_VARIANTS,
    send_mode: str = "live",
) -> None:
    await save_controls(
        h.c.config,
        AdminControls(send_mode=send_mode, size_change="on", owner_alert_number="+919925491610"),
    )
    monkeypatch.setattr(h.c, "shopify", _WiringShopify(order, variants))

    async def _exchange_intent(*a: object, **k: object) -> str:
        return "exchange"

    monkeypatch.setattr(conv, "classify_intent", _exchange_intent)
    h.replies.append(
        AgentReply(
            text="Let me check that size for you.", size_change=SizeChangeFacts(GID, None, "L")
        )
    )


async def test_eligible_sends_a_confirm_button_not_text(
    h: Harness, monkeypatch: pytest.MonkeyPatch, buttons: list
) -> None:
    await _arm(h, monkeypatch, _order())
    await conv.run_turn(h.c, event("Size m karnii haii", "wamid.s1"))
    assert len(buttons) == 1
    to, body, btns = buttons[0]
    assert "tavas6220" in body and len(btns) == 2
    assert btns[0] == (
        encode_size_payload(GID, LINE_GID, OLD, NEW),
        copy_for("size_change_confirm_title", "en"),
    )
    assert h.sent == []  # no plain text went out
    assert await h.unanswered() == []
    cid = await h.conversation_id()
    history = await h.c.conversations.recent_messages(cid, 10)
    assert history[-1].role == "assistant" and history[-1].content == body


async def test_out_of_stock_opens_a_case_with_the_reason_then_the_ack(
    h: Harness, monkeypatch: pytest.MonkeyPatch, buttons: list
) -> None:
    await _arm(
        h, monkeypatch, _order(), variants=[_variant(OLD, "M"), _variant(NEW, "L", available=False)]
    )
    await conv.run_turn(h.c, event("Size m karnii haii", "wamid.s2"))
    assert buttons == []
    # Two messages, in order: the specific reason first, then the standard 48-hour case ack.
    assert h.sent == [
        copy_for("size_change_unavailable", "en").format(new="L"),
        copy_for("case_opened", "en"),
    ]
    cid = await h.conversation_id()
    case = await h.c.cases.get_open(cid)
    assert case is not None and case.category == "other"
    assert len(h.ops_alerts) == 1
    # Both messages are persisted in transcript order.
    history = await h.c.conversations.recent_messages(cid, 10)
    assistant = [m.content for m in history if m.role == "assistant"]
    assert assistant[-2:] == [
        copy_for("size_change_unavailable", "en").format(new="L"),
        copy_for("case_opened", "en"),
    ]


async def test_fulfilled_order_is_too_late_no_case(
    h: Harness, monkeypatch: pytest.MonkeyPatch, buttons: list
) -> None:
    await _arm(h, monkeypatch, _order(fulfillment_status="FULFILLED"))
    await conv.run_turn(h.c, event("Size m karnii haii", "wamid.s3"))
    assert buttons == []
    assert h.sent == [copy_for("size_change_too_late", "en")]
    cid = await h.conversation_id()
    assert await h.c.cases.get_open(cid) is None


async def test_encode_payload_valueerror_degrades_to_the_generic_fallback(
    h: Harness, monkeypatch: pytest.MonkeyPatch, buttons: list
) -> None:
    # A ValueError while building the Confirm button (a gid with the reserved '|', or an over-long
    # id) must NOT crash the turn or send a half-built offer: it propagates out of the offer step
    # and the conversation agent-dispatch wrapper degrades to the generic error_fallback reply.
    await _arm(h, monkeypatch, _order())

    def _boom(*a: object, **k: object) -> str:
        raise ValueError("gid holds the reserved '|' separator")

    monkeypatch.setattr(scf, "encode_size_payload", _boom)
    await conv.run_turn(h.c, event("Size m karnii haii", "wamid.verr"))
    assert buttons == []
    assert h.sent == [copy_for("error_fallback", "en")]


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


async def test_shadow_mode_offer_case_persists_both_messages_sends_neither(
    h: Harness, monkeypatch: pytest.MonkeyPatch, buttons: list
) -> None:
    # Two-message case handoff under shadow: NEITHER message is sent and NO case opens, but both
    # the reason and the ack are persisted for the transcript (both-or-neither on sending).
    await _arm(
        h,
        monkeypatch,
        _order(),
        variants=[_variant(OLD, "M"), _variant(NEW, "L", available=False)],
        send_mode="shadow",
    )
    await conv.run_turn(h.c, event("Size m karnii haii", "wamid.s5"))
    assert buttons == [] and h.sent == []
    cid = await h.conversation_id()
    assert await h.c.cases.get_open(cid) is None
    history = await h.c.conversations.recent_messages(cid, 10)
    assistant = [m.content for m in history if m.role == "assistant"]
    assert assistant[-2:] == [
        copy_for("size_change_unavailable", "en").format(new="L"),
        copy_for("case_opened", "en"),
    ]


# --- the size_change switch must reach the exchange agent's AgentContext (blocker fix) ---
# A canned AgentReply (as the tests above inject) can never catch a missing context flag: the
# exchange agent is stubbed out. These go through the REAL turn-path context build (and, below,
# the REAL agent prompt builder) so a dropped flag fails loudly.


@pytest.mark.parametrize("mode,expected", [("on", True), ("off", False)])
async def test_context_size_change_enabled_follows_controls(
    h: Harness, monkeypatch: pytest.MonkeyPatch, buttons: list, mode: str, expected: bool
) -> None:
    await save_controls(
        h.c.config,
        AdminControls(send_mode="live", size_change=mode, owner_alert_number="+919925491610"),
    )
    monkeypatch.setattr(h.c, "shopify", _WiringShopify(_order()))

    async def _exchange_intent(*a: object, **k: object) -> str:
        return "exchange"

    monkeypatch.setattr(conv, "classify_intent", _exchange_intent)
    await conv.run_turn(h.c, event("Size m karnii haii", "wamid.ctx"))
    assert h.contexts[-1].size_change_enabled is expected


async def test_switch_on_renders_the_contract_off_is_byte_identical_to_today(
    h: Harness, monkeypatch: pytest.MonkeyPatch, buttons: list
) -> None:
    # Build the AgentContext through the REAL turn path for both switch states, then feed each to
    # the REAL exchange-agent prompt builder (not a canned reply) and inspect the system prompt.
    async def _exchange_intent(*a: object, **k: object) -> str:
        return "exchange"

    monkeypatch.setattr(conv, "classify_intent", _exchange_intent)

    async def _context_for(mode: str, mid: str) -> object:
        await save_controls(
            h.c.config,
            AdminControls(send_mode="live", size_change=mode, owner_alert_number="+919925491610"),
        )
        monkeypatch.setattr(h.c, "shopify", _WiringShopify(_order()))
        await conv.run_turn(h.c, event("Size m karnii haii", mid))
        return h.contexts[-1]

    ctx_on = await _context_for("on", "wamid.on")
    ctx_off = await _context_for("off", "wamid.off")

    async def _prompt(ctx: object) -> str:
        provider = _CapturingProvider('{"reply": "ok", "handoff": false, "create_exchange": null}')
        await exchange_run(replace(ctx, provider=provider), _FakeExchangeStore())  # type: ignore[arg-type]
        assert provider.captured_messages is not None
        return provider.captured_messages[0].content

    on_prompt = await _prompt(ctx_on)
    off_prompt = await _prompt(ctx_off)

    assert '"size_change"' in on_prompt
    assert "DIFFERENT SIZE of the SAME item before it ships" in on_prompt
    assert "size_change" not in off_prompt
    assert "not dispatched yet" not in off_prompt
    # Byte-identical to the pre-feature prompt: forcing the captured on-context's flag False must
    # produce exactly the off-prompt, proving the switch is the ONLY thing that changes the prompt.
    assert off_prompt == await _prompt(replace(ctx_on, size_change_enabled=False))  # type: ignore[arg-type]


@pytest.mark.parametrize(("preferred", "locale"), [("hi", "en-IN"), ("en", "hi-IN")])
async def test_offer_uses_the_customer_preference_over_the_order_locale(
    h: Harness, monkeypatch: pytest.MonkeyPatch, buttons: list, preferred: str, locale: str
) -> None:
    # Task 10: the offer and the tap reply (dispatch_button) both put the preference first.
    await h.c.ingest.set_customer_language(PHONE, preferred)
    await _arm(h, monkeypatch, _order(customer_locale=locale))
    # The stored preference only counts while the v2 rollout switch is on.
    await h.c.config.set_plain("templates_v2", "on")
    await conv.run_turn(h.c, event("Size m karnii haii", "wamid.s1"))
    assert len(buttons) == 1
    assert buttons[0][1] == copy_for("size_change_ask", preferred).format(
        order="tavas6220", product="Kurta (Black)", old="M", new="L"
    )
