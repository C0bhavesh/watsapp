"""Task 13: the address agent's FACTS become a one-button read-back built by the deterministic
offer step. Nothing on this path (nor a typed "yes") ever mutates the order."""

from datetime import UTC, datetime

import pytest

from app.admin.controls import AdminControls, save_controls
from app.agents.base import AgentReply
from app.channels.copy import copy_for
from app.channels.whatsapp_sender import SendResult
from app.core import address_flow as af
from app.core import conversation as conv
from app.core.address_flow import AddressChangeFacts
from app.core.address_payloads import decode_update_payload
from app.core.address_rules import AddressChanges
from app.shopify.models import AuthorizedOrder, Money, Order, ShippingAddress
from tests.core.harness import PHONE, Harness, event

GID = "gid://shopify/Order/1"

ADDRESS = ShippingAddress(
    first_name="Asha",
    last_name="Shah",
    address1="12 Old Street",
    address2=None,
    city="Surat",
    province="Gujarat",
    province_code="GJ",
    zip="395007",
    country_code="IN",
    phone="9999999999",
)


def _order(**kw: object) -> Order:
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
        line_items=(),
        shipping_address=ADDRESS,
    )
    base.update(kw)
    return Order(**base)  # type: ignore[arg-type]


class _LiveShopify:
    def __init__(self, order: Order) -> None:
        self._order = order
        self.live_phone_lookups = 0
        self.mutations: list[str] = []

    async def get_order(self, gid: str) -> Order | None:
        return self._order if self._order.gid == gid else None

    async def find_order_by_name(self, raw_name: str) -> Order | None:
        return None

    async def find_customer_orders_by_phone(self, phone_e164: str) -> list[Order]:
        self.live_phone_lookups += 1
        return [self._order]

    async def update_shipping_address(self, auth: AuthorizedOrder, address: object) -> None:
        self.mutations.append("update_shipping_address")

    async def add_tags(self, auth: AuthorizedOrder, tags: list[str]) -> None:
        self.mutations.append("add_tags")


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
    changes: AddressChanges | None,
) -> _LiveShopify:
    await save_controls(
        h.c.config, AdminControls(send_mode="live", owner_alert_number="+919925491610")
    )
    shopify = _LiveShopify(order)
    monkeypatch.setattr(h.c, "shopify", shopify)

    async def _address_intent(*a: object, **k: object) -> str:
        return "address_change"

    monkeypatch.setattr(conv, "classify_intent", _address_intent)
    facts = AddressChangeFacts(GID, changes) if changes is not None else None
    h.replies.append(AgentReply(text="Sure, noting that down.", address_change=facts))
    return shopify


async def test_typed_address_sends_a_one_button_readback_and_never_mutates(
    h: Harness, monkeypatch: pytest.MonkeyPatch, buttons: list
) -> None:
    shopify = await _arm(h, monkeypatch, _order(), AddressChanges(address1="99 New Road"))
    await conv.run_turn(h.c, event("deliver to 99 New Road", "wamid.a1"))

    assert len(buttons) == 1
    _, body, btns = buttons[0]
    assert "99 New Road" in body and "tavas6220" in body
    assert len(btns) == 1
    decoded = decode_update_payload(btns[0][0])
    assert decoded is not None and decoded[1] == GID
    assert btns[0][1] == copy_for("address_update_title", "en")
    assert h.sent == []
    assert shopify.mutations == []
    assert await h.unanswered() == []


async def test_invalid_pincode_sends_the_problem_copy_and_no_button(
    h: Harness, monkeypatch: pytest.MonkeyPatch, buttons: list
) -> None:
    shopify = await _arm(h, monkeypatch, _order(), AddressChanges(pincode="123"))
    await conv.run_turn(h.c, event("pincode 123", "wamid.a2"))

    assert buttons == []
    assert h.sent == [copy_for("address_problem_pincode", "en")]
    assert shopify.mutations == []


async def test_dispatched_order_is_too_late_and_opens_a_case(
    h: Harness, monkeypatch: pytest.MonkeyPatch, buttons: list
) -> None:
    shopify = await _arm(
        h, monkeypatch, _order(fulfillment_status="FULFILLED"), AddressChanges(address1="99 New")
    )
    await conv.run_turn(h.c, event("change address", "wamid.a3"))

    assert buttons == []
    assert h.sent == [
        copy_for("address_too_late", "en").format(order_name="tavas6220"),
        copy_for("case_opened", "en"),
    ]
    cid = await h.conversation_id()
    assert await h.c.cases.get_open(cid) is not None
    assert shopify.mutations == []


async def test_agent_question_without_facts_sends_its_text_and_stores_nothing(
    h: Harness, monkeypatch: pytest.MonkeyPatch, buttons: list
) -> None:
    shopify = await _arm(h, monkeypatch, _order(), None)
    await conv.run_turn(h.c, event("I want to change my address", "wamid.a4"))

    assert buttons == []
    assert h.sent == ["Sure, noting that down."]
    assert shopify.mutations == []
    now = datetime.now(UTC)
    for pending_id in range(1, 4):
        assert await h.c.ingest.consume_pending_address(pending_id, GID, PHONE, now) is None


async def test_address_change_resolves_orders_live_not_from_the_mirror(
    h: Harness, monkeypatch: pytest.MonkeyPatch, buttons: list
) -> None:
    shopify = await _arm(h, monkeypatch, _order(), None)

    def _no_mirror(*a: object, **k: object) -> object:
        raise AssertionError("the mirror has no shipping address; address_change must go live")

    monkeypatch.setattr(conv, "MirrorOrderSource", _no_mirror)
    await conv.run_turn(h.c, event("change my address", "wamid.a5"))

    assert shopify.live_phone_lookups >= 1
    assert [o.order.gid for o in h.contexts[-1].orders] == [GID]


@pytest.mark.parametrize("word", ["yes", "haan"])
async def test_typed_yes_never_mutates_and_leaves_the_pending_row_claimable(
    h: Harness, monkeypatch: pytest.MonkeyPatch, buttons: list, word: str
) -> None:
    shopify = await _arm(h, monkeypatch, _order(), AddressChanges(address1="99 New Road"))
    await conv.run_turn(h.c, event("deliver to 99 New Road", "wamid.y1"))
    decoded = decode_update_payload(buttons[0][2][0][0])
    assert decoded is not None
    pending_id = decoded[0]

    # The typed "yes" is classified like any message (here: a plain support reply, no facts).
    async def _support(*a: object, **k: object) -> str:
        return "customer_support"

    monkeypatch.setattr(conv, "classify_intent", _support)
    await conv.run_turn(h.c, event(word, "wamid.y2"))

    assert shopify.mutations == []
    assert h.sent == ["reply2"]
    claimed = await h.c.ingest.consume_pending_address(pending_id, GID, PHONE, datetime.now(UTC))
    assert claimed is not None


async def test_encode_payload_valueerror_degrades_to_the_generic_fallback(
    h: Harness, monkeypatch: pytest.MonkeyPatch, buttons: list
) -> None:
    # Same contract as the size flow: an unbuildable button never sends a half-built offer; the
    # ValueError propagates to the dispatch wrapper which sends the generic error_fallback.
    shopify = await _arm(h, monkeypatch, _order(), AddressChanges(address1="99 New Road"))

    def _boom(*a: object, **k: object) -> str:
        raise ValueError("payload too long")

    monkeypatch.setattr(af, "encode_update_payload", _boom)
    await conv.run_turn(h.c, event("deliver to 99 New Road", "wamid.v1"))

    assert buttons == []
    assert h.sent == [copy_for("error_fallback", "en")]
    assert shopify.mutations == []
