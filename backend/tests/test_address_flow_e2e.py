"""End-to-end matrix for the address-confirmation / address-change feature (Plan 3, Task 14).

Everything runs on the in-memory container with a fake Meta sender and ONE stateful fake Shopify
(counts live reads, reflects tags and the updated address), so a test drives the real drain, the
real sweep, the real button dispatcher and the real conversation turn together.
"""

# ruff: noqa: F811  (the imported `h` / `sends` fixtures are re-used as test arguments)
import json
from collections.abc import Callable
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.admin.controls import AdminControls, save_controls
from app.agents.base import AgentReply
from app.channels.copy import copy_for
from app.channels.whatsapp_sender import SendResult
from app.core import conversation as conv
from app.core import order_actions
from app.core.address_flow import AddressChangeFacts
from app.core.address_payloads import decode_update_payload, encode_correct_payload
from app.core.address_rules import ADDRESS_CONFIRMED_TAG, ADDRESS_UPDATED_TAG, AddressChanges
from app.deps import Container
from app.jobs import outbox_drain
from app.jobs.outbox_drain import run_outbox_drain
from app.shopify.models import AuthorizedOrder, Money, Order, ShippingAddress
from app.store.base import MappingUpsert, OutboundDraft
from tests.core.conftest import h  # noqa: F401  (fixture)
from tests.core.harness import PHONE, Harness, event
from tests.core.test_button_dispatch import Sends, _button, sends  # noqa: F401  (fixture)
from tests.test_outbox_drain_address_wiring import FakeSender

# Captured at import, before any fixture stubs it: the real dispatch, not the tests/core stand-in.
ORIGINAL_RUN_AGENT = conv._run_agent

WA_ID = PHONE.lstrip("+")
GID = "gid://shopify/Order/1"
NAME = "tavas6220"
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


def _order(*, cod: bool = True, **kw: object) -> Order:
    base: dict[str, object] = dict(
        gid=GID,
        name=NAME,
        email=None,
        phone=PHONE,
        shipping_phone=None,
        billing_phone=None,
        financial_status="PENDING" if cod else "PAID",
        fulfillment_status="UNFULFILLED",
        cancelled_at=None,
        tags=(),
        payment_gateway_names=("Cash on Delivery",) if cod else ("razorpay",),
        total=Money("1099.00", "INR"),
        customer_locale=None,
        line_items=(),
        shipping_address=ADDRESS,
    )
    base.update(kw)
    return Order(**base)  # type: ignore[arg-type]


class StatefulShopify:
    """One order that reflects its own mutations; counts every live read and write."""

    def __init__(self, order: Order) -> None:
        self.order = order
        self.get_calls = 0
        self.phone_lookups = 0
        self.tag_calls: list[list[str]] = []
        self.update_calls: list[ShippingAddress] = []

    @property
    def live_reads(self) -> int:
        return self.get_calls + self.phone_lookups

    async def get_order(self, gid: str) -> Order | None:
        self.get_calls += 1
        return self.order if self.order.gid == gid else None

    async def find_order_by_name(self, raw_name: str) -> Order | None:
        return None

    async def find_customer_orders_by_phone(self, phone_e164: str) -> list[Order]:
        self.phone_lookups += 1
        return [self.order]

    async def add_tags(self, auth: AuthorizedOrder, tags: list[str]) -> None:
        self.tag_calls.append(list(tags))
        merged = self.order.tags + tuple(t for t in tags if t not in self.order.tags)
        self.order = replace(self.order, tags=merged)

    async def update_shipping_address(
        self, auth: AuthorizedOrder, address: ShippingAddress
    ) -> None:
        self.update_calls.append(address)
        self.order = replace(self.order, shipping_address=address)

    @property
    def mutations(self) -> int:
        return len(self.tag_calls) + len(self.update_calls)


def _arm_shopify(h: Harness, monkeypatch: pytest.MonkeyPatch, order: Order) -> StatefulShopify:
    shopify = StatefulShopify(order)
    monkeypatch.setattr(h.c, "shopify", shopify)
    return shopify


def _arm_sender(monkeypatch: pytest.MonkeyPatch) -> FakeSender:
    sender = FakeSender()
    monkeypatch.setattr("app.jobs.outbox_drain.send_template", sender)
    return sender


def _sweep_clock(monkeypatch: pytest.MonkeyPatch) -> Callable[[datetime], None]:
    """Make the drain's embedded sweep run at a chosen instant; returns the setter."""
    real_sweep = outbox_drain.run_address_prompts
    moment: dict[str, datetime] = {"now": datetime.now(UTC)}

    async def _sweep(c: Container) -> dict[str, int]:
        return await real_sweep(c, moment["now"])

    monkeypatch.setattr(outbox_drain, "run_address_prompts", _sweep)

    def _set(now: datetime) -> None:
        moment["now"] = now

    return _set


def _spy_skip_reasons(h: Harness, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str | None]]:
    recorded: list[tuple[str, str | None]] = []
    real = h.c.ingest.finish_address_prompt

    async def _finish(order_gid: str, skip_reason: str | None) -> None:
        recorded.append((order_gid, skip_reason))
        await real(order_gid, skip_reason)

    monkeypatch.setattr(h.c.ingest, "finish_address_prompt", _finish)
    return recorded


async def _seed_push(h: Harness, *, cod: bool) -> None:
    mapping = MappingUpsert(
        GID, NAME, 6220, PHONE, "Asha", None, "en", "PENDING" if cod else "PAID", cod
    )
    draft = OutboundDraft(
        dedupe_key=f"order_created:{GID}",
        kind="order_confirmation",
        phone_e164=PHONE,
        payload_json=json.dumps(
            {
                "template": "v2_cod" if cod else "v2_prepaid",
                "language": "en",
                "body_params": {"customer_name": "Asha", "order_id": NAME},
                "buttons": [f"order:confirm:{GID}", f"order:cancel:{GID}"],
            }
        ),
    )
    await h.c.ingest.ingest_order_created("w1", "orders/create", mapping, draft)


async def _seed_sent_push_due_now(h: Harness) -> None:
    """A mapping whose push is already sent and whose address prompt is due one minute ago."""
    await _seed_push(h, cod=True)
    (push,) = await h.c.ingest.claim_queued_outbound()
    await h.c.ingest.mark_outbound_sent(push.id, "wamid.push")
    await h.c.ingest.set_address_due(GID, datetime.now(UTC) - timedelta(minutes=1))


def _templates(sender: FakeSender) -> list[object]:
    return [call["template"] for call in sender.calls]


NOTHING_DUE = {"drained": 0, "sent": 0, "suppressed": 0, "failed": 0, "undeliverable": 0}


# --- the order push, the 10-minute prompt and the COD pull-forward ---


@pytest.mark.parametrize("cod", [False, True], ids=["prepaid", "cod_no_tap"])
async def test_prompt_is_sent_once_after_ten_minutes(
    h: Harness, monkeypatch: pytest.MonkeyPatch, cod: bool
) -> None:
    _arm_shopify(h, monkeypatch, _order(cod=cod))
    sender = _arm_sender(monkeypatch)
    set_now = _sweep_clock(monkeypatch)
    t0 = datetime.now(UTC)
    await _seed_push(h, cod=cod)

    first = await run_outbox_drain(h.c)
    assert first["sent"] == 1 and "address_prompts" not in first
    assert _templates(sender) == ["v2_cod" if cod else "v2_prepaid"]

    set_now(t0 + timedelta(minutes=9))
    assert await run_outbox_drain(h.c) == NOTHING_DUE
    assert len(sender.calls) == 1

    set_now(t0 + timedelta(minutes=11))
    due = await run_outbox_drain(h.c)
    assert due["address_prompts"] == {"due": 1, "queued": 1, "skipped": 0, "retry": 0}
    assert _templates(sender) == ["v2_cod" if cod else "v2_prepaid", "v2_address"]
    assert sender.calls[-1]["button_payloads"] == [encode_correct_payload(GID)]

    set_now(t0 + timedelta(minutes=20))
    assert await run_outbox_drain(h.c) == NOTHING_DUE
    assert len(sender.calls) == 2


async def test_cod_confirm_tap_pulls_the_prompt_forward(
    h: Harness, monkeypatch: pytest.MonkeyPatch, sends: Sends
) -> None:
    _arm_shopify(h, monkeypatch, _order(cod=True))
    sender = _arm_sender(monkeypatch)
    set_now = _sweep_clock(monkeypatch)
    t0 = datetime.now(UTC)
    await _seed_push(h, cod=True)
    await run_outbox_drain(h.c)  # the push goes out; the prompt is due at +10 min

    set_now(t0 + timedelta(minutes=1))
    assert await run_outbox_drain(h.c) == NOTHING_DUE  # not due yet

    await order_actions.dispatch_button(h.c, _button(f"order:confirm:{GID}", wa_id=WA_ID))
    set_now(t0 + timedelta(minutes=2))
    result = await run_outbox_drain(h.c)

    assert result["address_prompts"] == {"due": 1, "queued": 1, "skipped": 0, "retry": 0}
    assert _templates(sender) == ["v2_cod", "v2_address"]


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"cancelled_at": "2026-12-20T10:00:00Z"}, "cancelled"),
        ({"fulfillment_status": "FULFILLED"}, "dispatched"),
    ],
    ids=["cancelled", "fulfilled"],
)
async def test_order_closed_before_due_sends_nothing_and_is_not_retried(
    h: Harness, monkeypatch: pytest.MonkeyPatch, changes: dict[str, object], reason: str
) -> None:
    _arm_shopify(h, monkeypatch, _order(**changes))
    sender = _arm_sender(monkeypatch)
    skips = _spy_skip_reasons(h, monkeypatch)
    set_now = _sweep_clock(monkeypatch)
    await _seed_sent_push_due_now(h)

    set_now(datetime.now(UTC) + timedelta(minutes=1))
    result = await run_outbox_drain(h.c)
    assert result["address_prompts"] == {"due": 1, "queued": 0, "skipped": 1, "retry": 0}
    assert result["sent"] == 0 and sender.calls == []
    assert skips == [(GID, reason)]

    set_now(datetime.now(UTC) + timedelta(minutes=30))
    assert await run_outbox_drain(h.c) == NOTHING_DUE
    assert skips == [(GID, reason)] and sender.calls == []


@pytest.mark.parametrize(
    ("mode", "allowlist"),
    [("shadow", []), ("allowlist", ["+911111111111"])],
    ids=["shadow", "allowlist_miss"],
)
async def test_suppressed_send_mode_blocks_the_template_and_the_tap(
    h: Harness,
    monkeypatch: pytest.MonkeyPatch,
    sends: Sends,
    mode: str,
    allowlist: list[str],
) -> None:
    shopify = _arm_shopify(h, monkeypatch, _order())
    sender = _arm_sender(monkeypatch)
    set_now = _sweep_clock(monkeypatch)
    await _seed_sent_push_due_now(h)
    await save_controls(
        h.c.config,
        AdminControls(send_mode=mode, allowlist_phones=allowlist),  # type: ignore[arg-type]
    )

    set_now(datetime.now(UTC) + timedelta(minutes=1))
    result = await run_outbox_drain(h.c)
    assert result["suppressed"] == 1 and result["sent"] == 0
    assert sender.calls == []
    views = {v.dedupe_key: v for v in await h.c.ingest.recent_outbound(10)}
    assert views[f"address_prompt:{GID}"].state == "suppressed"

    reads_before = shopify.live_reads
    await order_actions.dispatch_button(h.c, _button(f"order:address:ok:{GID}", wa_id=WA_ID))
    assert sends.texts == [] and sends.buttons == []
    assert shopify.mutations == 0 and shopify.live_reads == reads_before


async def test_idle_drain_result_keeps_its_pre_change_shape(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    _arm_shopify(h, monkeypatch, _order())
    _arm_sender(monkeypatch)
    assert await run_outbox_drain(h.c) == NOTHING_DUE


# --- "Address is Correct" ---


async def test_address_is_correct_tap_adds_the_tag_once(
    h: Harness, monkeypatch: pytest.MonkeyPatch, sends: Sends
) -> None:
    shopify = _arm_shopify(h, monkeypatch, _order())
    payload = encode_correct_payload(GID)
    await order_actions.dispatch_button(h.c, _button(payload, wa_id=WA_ID, mid="m1"))
    await order_actions.dispatch_button(h.c, _button(payload, wa_id=WA_ID, mid="m2"))

    # C1: a COD address-ok tap also implicitly confirms the order (confirmed tag) on the first tap;
    # the second tap is the idempotent no-op (address tag already present).
    assert shopify.tag_calls == [[ADDRESS_CONFIRMED_TAG], ["confirmed"]]
    expected = copy_for("address_confirmed", "en").format(order_name=NAME)
    assert [text for _, text in sends.texts] == [expected, expected]


# --- typed change, read-back, tap ---


@pytest.fixture
def readbacks(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, list[tuple[str, str]]]]:
    recorded: list[tuple[str, str, list[tuple[str, str]]]] = []

    async def _send_buttons(http, cfg, to, body_text, btns, timeout=20.0):  # type: ignore[no-untyped-def]
        recorded.append((to, body_text, list(btns)))
        return SendResult(ok=True, status_code=200, wamid="wamid.btn", error=None)

    monkeypatch.setattr(conv, "send_buttons", _send_buttons)
    return recorded


async def _typed_change(
    h: Harness, monkeypatch: pytest.MonkeyPatch, changes: AddressChanges, mid: str
) -> None:
    async def _address_intent(*a: object, **k: object) -> str:
        return "address_change"

    monkeypatch.setattr(conv, "classify_intent", _address_intent)
    h.replies.append(
        AgentReply(text="Noting that.", address_change=AddressChangeFacts(GID, changes))
    )
    await conv.run_turn(h.c, event("deliver to 99 New Road", mid))


async def test_typed_change_then_tap_updates_the_order_with_live_reads(
    h: Harness,
    monkeypatch: pytest.MonkeyPatch,
    readbacks: list[tuple[str, str, list[tuple[str, str]]]],
    sends: Sends,
) -> None:
    shopify = _arm_shopify(h, monkeypatch, _order())
    await _typed_change(h, monkeypatch, AddressChanges(address1="99 New Road"), "wamid.t1")

    # Step 1: the read-back was built from a LIVE read and nothing was mutated.
    assert shopify.live_reads >= 1 and shopify.mutations == 0
    assert len(readbacks) == 1 and "99 New Road" in readbacks[0][1]
    payload = readbacks[0][2][0][0]
    reads_after_typed = shopify.live_reads
    gets_after_typed = shopify.get_calls

    # Step 2: the tap re-fetches the order by id, then commits the merged address.
    await order_actions.dispatch_button(h.c, _button(payload, wa_id=WA_ID))
    assert shopify.live_reads > reads_after_typed and shopify.get_calls > gets_after_typed
    (updated,) = shopify.update_calls
    assert updated.address1 == "99 New Road"
    assert (updated.city, updated.zip, updated.province_code, updated.first_name) == (
        ADDRESS.city,
        ADDRESS.zip,
        ADDRESS.province_code,
        ADDRESS.first_name,
    )
    assert shopify.tag_calls == [[ADDRESS_UPDATED_TAG]]
    assert sends.last_text == copy_for("address_updated", "en").format(order_name=NAME)

    # A repeat of the same tap cannot update twice.
    await order_actions.dispatch_button(h.c, _button(payload, wa_id=WA_ID, mid="m2"))
    assert len(shopify.update_calls) == 1


async def test_typed_yes_without_a_tap_never_mutates(
    h: Harness,
    monkeypatch: pytest.MonkeyPatch,
    readbacks: list[tuple[str, str, list[tuple[str, str]]]],
) -> None:
    shopify = _arm_shopify(h, monkeypatch, _order())
    await _typed_change(h, monkeypatch, AddressChanges(address1="99 New Road"), "wamid.y1")
    decoded = decode_update_payload(readbacks[0][2][0][0])
    assert decoded is not None

    async def _support(*a: object, **k: object) -> str:
        return "customer_support"

    monkeypatch.setattr(conv, "classify_intent", _support)
    await conv.run_turn(h.c, event("yes", "wamid.y2"))

    assert shopify.mutations == 0
    claimed = await h.c.ingest.consume_pending_address(decoded[0], GID, PHONE, datetime.now(UTC))
    assert claimed is not None


async def test_dispatched_between_readback_and_tap_is_refused_and_row_kept(
    h: Harness,
    monkeypatch: pytest.MonkeyPatch,
    readbacks: list[tuple[str, str, list[tuple[str, str]]]],
    sends: Sends,
) -> None:
    handovers: list[str] = []

    async def _hand_over(c: object, cfg: object, controls: object, wa_id: str, lang: str) -> None:
        handovers.append(wa_id)

    monkeypatch.setattr(order_actions, "hand_over_to_team", _hand_over)
    shopify = _arm_shopify(h, monkeypatch, _order())
    await _typed_change(h, monkeypatch, AddressChanges(address1="99 New Road"), "wamid.d1")
    payload = readbacks[0][2][0][0]
    decoded = decode_update_payload(payload)
    assert decoded is not None

    shopify.order = replace(shopify.order, fulfillment_status="FULFILLED")  # courier picked up
    await order_actions.dispatch_button(h.c, _button(payload, wa_id=WA_ID))

    assert shopify.update_calls == []
    assert sends.last_text == copy_for("address_too_late", "en").format(order_name=NAME)
    assert handovers == [WA_ID]
    claimed = await h.c.ingest.consume_pending_address(decoded[0], GID, PHONE, datetime.now(UTC))
    assert claimed is not None


async def test_pending_row_is_stored_for_the_offer_only(
    h: Harness,
    monkeypatch: pytest.MonkeyPatch,
    readbacks: list[tuple[str, str, list[tuple[str, str]]]],
) -> None:
    """The stored candidate is the MERGED address (not the raw typed text)."""
    _arm_shopify(h, monkeypatch, _order())
    await _typed_change(h, monkeypatch, AddressChanges(address1="99 New Road"), "wamid.p1")
    decoded = decode_update_payload(readbacks[0][2][0][0])
    assert decoded is not None
    pending = await h.c.ingest.consume_pending_address(decoded[0], GID, PHONE, datetime.now(UTC))
    assert pending is not None
    assert json.loads(pending.address_json) == asdict(replace(ADDRESS, address1="99 New Road"))


# --- the ORIGINAL _run_agent dispatch (tests/core stubs it; we hold the import-time original) ---


@pytest.mark.parametrize(
    ("intent", "module"),
    [
        ("order_tracking", "order_tracking"),
        ("product_search", "product_search"),
        ("policy", "policy"),
        ("recommendations", "recommendations"),
        ("exchange", "exchange"),
        ("address_change", "address"),
        ("customer_support", "customer_support"),
    ],
)
async def test_original_run_agent_routes_each_intent_to_its_agent(
    monkeypatch: pytest.MonkeyPatch, intent: str, module: str
) -> None:
    called: list[str] = []

    def _fake(name: str) -> Callable[..., object]:
        async def _run(*args: object, **kwargs: object) -> AgentReply:
            called.append(name)
            return AgentReply(text=name)

        return _run

    for name in (
        "order_tracking",
        "product_search",
        "policy",
        "recommendations",
        "exchange",
        "address",
        "customer_support",
    ):
        monkeypatch.setattr(getattr(conv, name), "run", _fake(name))
    container = SimpleNamespace(
        http=object(), ingest=object(), shopify=object(), exchanges=object()
    )

    reply = await ORIGINAL_RUN_AGENT(object(), intent, container)  # type: ignore[arg-type]

    assert called == [module] and reply.text == module
