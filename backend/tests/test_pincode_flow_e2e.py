"""End-to-end matrix for the pincode verification feature (Plan 4, Task 14; spec section 11).

Everything runs on the in-memory container with a fake Meta sender and ONE stateful fake Shopify
(reflects tags and the updated address, records every mutation including ``cancel_order``), so a
test drives the real drain (and the real flag and warning sweeps inside it), the real button
dispatcher and the real chat turn together. Time is driven by pinning the instant the drain's two
embedded pincode sweeps run at. Every test is guarded by one rule: ``cancel_order`` is never called.
"""

# ruff: noqa: F811  (the imported `h` / `sends` fixtures are re-used as test arguments)
import asyncio
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta

import pytest

from app.admin.controls import AdminControls, save_controls
from app.agents.base import AgentReply
from app.channels.copy import copy_for
from app.channels.whatsapp_sender import SendResult
from app.core import conversation as conv
from app.core import order_actions
from app.core.address_flow import AddressChangeFacts
from app.core.address_payloads import encode_correct_payload
from app.core.address_rules import ADDRESS_CONFIRMED_TAG, ADDRESS_UPDATED_TAG, AddressChanges
from app.core.pincode_check import (
    ADDRESS_FAILED_TAG,
    PINCODE_INVALID_TAG,
    PINCODE_MISMATCH_TAG,
    PINCODE_REVIEW_TAG,
    PINCODE_UNLISTED_TAG,
    PincodeRow,
)
from app.core.pincode_payloads import encode_review_payload
from app.jobs import outbox_drain
from app.jobs.outbox_drain import run_outbox_drain
from app.jobs.tracking_sweep import run_tracking_sweep
from app.shopify.models import AuthorizedOrder, CancelRequested, Money, Order, ShippingAddress
from app.store.base import MappingUpsert, OutboundDraft
from tests.core.conftest import h  # noqa: F401  (fixture)
from tests.core.harness import PHONE, Harness, event
from tests.core.test_button_dispatch import Sends, _button, sends  # noqa: F401  (fixture)
from tests.test_outbox_drain_address_wiring import FakeSender
from tests.tracking_helpers import seed_fulfillment, tracking

WA_ID = PHONE.lstrip("+")
OWNER = "+919999900000"
GID = "gid://shopify/Order/1"
NAME = "tavas1"
NOTHING_DUE = {"drained": 0, "sent": 0, "suppressed": 0, "failed": 0, "undeliverable": 0}
FLAGGED_ONE = {
    "due": 1,
    "ok": 0,
    "flagged": 1,
    "skipped": 0,
    "retry": 0,
    "alert_failed": 0,
    "unknown": 0,
}

# The harness directory knows 395007 as Surat / Gujarat.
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
WRONG_STATE = replace(ADDRESS, province="Maharashtra", province_code="MH")
SOFT_CITY = replace(ADDRESS, city="Mumbai")
# 600079 (Sowcarpet, Chennai) is a real pincode missing from every public directory (prod case).
SOWCARPET = replace(
    ADDRESS, city="Chennai", province="Tamil Nadu", province_code="TN", zip="600079"
)
CHENNAI_ROW = PincodeRow("600001", "Chennai G.P.O.", "Chennai", "TN", "Tamil Nadu")

PLUS_1H, PLUS_2H15, PLUS_3H = 60, 135, 180  # minutes after the flagging drain


def _order(*, cod: bool = True, address: ShippingAddress | None = ADDRESS, **kw: object) -> Order:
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
        shipping_address=address,
    )
    base.update(kw)
    return Order(**base)  # type: ignore[arg-type]


class StatefulShopify:
    """One order that reflects its own mutations and records every call, cancel included."""

    def __init__(self, order: Order) -> None:
        self.order = order
        self.added: list[tuple[str, list[str]]] = []
        self.removed: list[tuple[str, list[str]]] = []
        self.update_calls: list[ShippingAddress] = []
        self.cancel_calls: list[str] = []

    async def get_order(self, gid: str) -> Order | None:
        return self.order if self.order.gid == gid else None

    async def find_order_by_name(self, raw_name: str) -> Order | None:
        return None

    async def find_customer_orders_by_phone(self, phone_e164: str) -> list[Order]:
        return [self.order]

    async def add_tags(self, auth: AuthorizedOrder, tags: Sequence[str]) -> None:
        self.added.append((auth.order.gid, list(tags)))
        merged = self.order.tags + tuple(t for t in tags if t not in self.order.tags)
        self.order = replace(self.order, tags=merged)

    async def remove_tags(self, auth: AuthorizedOrder, tags: Sequence[str]) -> None:
        self.removed.append((auth.order.gid, list(tags)))
        kept = tuple(t for t in self.order.tags if t not in tags)
        self.order = replace(self.order, tags=kept)

    async def update_shipping_address(
        self, auth: AuthorizedOrder, address: ShippingAddress
    ) -> None:
        self.update_calls.append(address)
        self.order = replace(self.order, shipping_address=address)

    async def cancel_order(
        self, auth: AuthorizedOrder, *, reason: str = "CUSTOMER", restock: bool = True
    ) -> CancelRequested:
        self.cancel_calls.append(auth.order.gid)
        return CancelRequested(job_id="gid://shopify/Job/1")


@dataclass
class World:
    h: Harness
    shopify: StatefulShopify
    sender: FakeSender
    t0: datetime
    moment: dict[str, datetime]

    async def seed(self, order: Order, *, cod: bool = True) -> None:
        self.shopify.order = order
        mapping = MappingUpsert(
            GID, NAME, 1, PHONE, "Asha", None, "en", "PENDING" if cod else "PAID", cod
        )
        await self.h.c.ingest.ingest_order_created("w1", "orders/create", mapping, None)

    async def drain(self, minutes: int = 0) -> dict[str, object]:
        """Run the real drain with its two pincode sweeps pinned to t0 + ``minutes``."""
        self.moment["now"] = self.t0 + timedelta(minutes=minutes)
        return await run_outbox_drain(self.h.c)

    def pincode_state(self):  # type: ignore[no-untyped-def]
        return self.h.c.ingest._pincode[GID]  # type: ignore[attr-defined]

    @property
    def templates(self) -> list[object]:
        return [call["template"] for call in self.sender.calls]

    async def set_controls(self, mode: str, allowlist: list[str] | None = None) -> None:
        await save_controls(
            self.h.c.config,
            AdminControls(
                send_mode=mode,  # type: ignore[arg-type]
                allowlist_phones=allowlist or [],
                owner_alert_number=OWNER,
            ),
        )


@pytest.fixture
async def world(h: Harness, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[World]:
    shopify = StatefulShopify(_order())
    monkeypatch.setattr(h.c, "shopify", shopify)
    sender = FakeSender()
    monkeypatch.setattr("app.jobs.outbox_drain.send_template", sender)
    t0 = datetime.now(UTC)
    moment = {"now": t0}
    real_sweep, real_warnings = outbox_drain.run_pincode_sweep, outbox_drain.run_pincode_warnings

    async def sweep(
        c: object, now: datetime | None = None, *, deadline: float | None = None
    ) -> dict[str, int]:
        return await real_sweep(c, moment["now"], deadline=deadline)  # type: ignore[arg-type]

    async def warnings(
        c: object, now: datetime | None = None, *, deadline: float | None = None
    ) -> dict[str, int]:
        return await real_warnings(c, moment["now"], deadline=deadline)  # type: ignore[arg-type]

    monkeypatch.setattr(outbox_drain, "run_pincode_sweep", sweep)
    monkeypatch.setattr(outbox_drain, "run_pincode_warnings", warnings)
    await save_controls(h.c.config, AdminControls(send_mode="live", owner_alert_number=OWNER))
    yield World(h, shopify, sender, t0, moment)
    # Nothing in this feature ever cancels an order, whatever the test did.
    assert shopify.cancel_calls == []


# --- the COD wrong-state timeline ---


async def test_cod_wrong_state_flag_then_one_warning_at_two_hours_ten(world: World) -> None:
    await world.seed(_order(address=WRONG_STATE))

    flagged = await world.drain(0)
    assert flagged["pincode_checks"] == FLAGGED_ONE
    assert world.shopify.added == [(GID, [PINCODE_MISMATCH_TAG])]
    assert len(world.h.ops_alerts) == 1
    to, text = world.h.ops_alerts[0]
    assert to == OWNER and NAME in text and "395007" in text
    assert world.sender.calls == []
    assert world.pincode_state().status == "state_mismatch"
    assert world.pincode_state().warn_due_at == world.t0 + timedelta(hours=2, minutes=10)

    assert await world.drain(PLUS_1H) == NOTHING_DUE
    assert world.sender.calls == []

    due = await world.drain(PLUS_2H15)
    assert due["pincode_warnings"] == {
        "due": 1,
        "queued": 1,
        "skipped": 0,
        "retry": 0,
        "unknown": 0,
    }
    assert due["sent"] == 1 and due["failed"] == 0
    assert len(world.sender.calls) == 1
    call = world.sender.calls[0]
    assert call["template"] == "v2_pincode_warning" and call["to"] == PHONE
    assert call["button_payloads"] == [f"order:pincode:review:{GID}"]
    assert call["body_params"]["order_id"] == NAME  # type: ignore[index]
    assert call["body_params"]["pincode"] == "395007"  # type: ignore[index]

    assert await world.drain(PLUS_3H) == NOTHING_DUE
    assert len(world.sender.calls) == 1
    assert len(world.h.ops_alerts) == 1  # still the single flag alert
    assert world.shopify.added == [(GID, [PINCODE_MISMATCH_TAG])]


async def test_overlapping_drains_never_send_the_warning_twice(world: World) -> None:
    await world.seed(_order(address=WRONG_STATE))
    await world.drain(0)

    world.moment["now"] = world.t0 + timedelta(minutes=PLUS_2H15)
    first, second = await asyncio.gather(run_outbox_drain(world.h.c), run_outbox_drain(world.h.c))
    assert first["failed"] == 0 and second["failed"] == 0
    assert world.templates == ["v2_pincode_warning"]
    rows = [
        v
        for v in await world.h.c.ingest.recent_outbound(20)
        if v.dedupe_key == f"pincode_warning:{GID}"
    ]
    assert len(rows) == 1 and rows[0].state == "sent"

    assert await world.drain(PLUS_3H) == NOTHING_DUE
    assert world.templates == ["v2_pincode_warning"]


# --- never a template 9 ---


@pytest.mark.parametrize(
    ("cod", "address", "status"),
    [
        (False, WRONG_STATE, "state_mismatch"),
        (True, SOFT_CITY, "city_mismatch"),
        (False, SOFT_CITY, "city_mismatch"),
    ],
    ids=["prepaid_wrong_state", "cod_soft_city", "prepaid_soft_city"],
)
async def test_prepaid_and_soft_flags_alert_and_tag_but_never_warn(
    world: World, cod: bool, address: ShippingAddress, status: str
) -> None:
    await world.seed(_order(cod=cod, address=address), cod=cod)

    flagged = await world.drain(0)
    assert flagged["pincode_checks"] == FLAGGED_ONE
    assert world.shopify.added == [(GID, [PINCODE_MISMATCH_TAG])]
    assert len(world.h.ops_alerts) == 1
    assert world.pincode_state().status == status
    assert world.pincode_state().warn_due_at is None

    assert await world.drain(PLUS_2H15) == NOTHING_DUE
    assert await world.drain(PLUS_3H) == NOTHING_DUE
    assert world.sender.calls == []
    assert len(world.h.ops_alerts) == 1


# --- the customer fixes it in chat ---


@pytest.fixture
def readbacks(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, list[tuple[str, str]]]]:
    recorded: list[tuple[str, str, list[tuple[str, str]]]] = []

    async def _send_buttons(http, cfg, to, body_text, btns, timeout=20.0):  # type: ignore[no-untyped-def]
        recorded.append((to, body_text, list(btns)))
        return SendResult(ok=True, status_code=200, wamid="wamid.btn", error=None)

    monkeypatch.setattr(conv, "send_buttons", _send_buttons)
    return recorded


async def _typed_change(
    world: World, monkeypatch: pytest.MonkeyPatch, changes: AddressChanges, mid: str
) -> None:
    async def _address_intent(*a: object, **k: object) -> str:
        return "address_change"

    monkeypatch.setattr(conv, "classify_intent", _address_intent)
    world.h.replies.append(
        AgentReply(text="Noting that.", address_change=AddressChangeFacts(GID, changes))
    )
    await conv.run_turn(world.h.c, event("deliver to the right place", mid))


async def test_chat_fix_before_the_warning_clears_tags_and_sends_no_template(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    readbacks: list[tuple[str, str, list[tuple[str, str]]]],
    sends: Sends,
) -> None:
    await world.seed(_order(address=WRONG_STATE))
    await world.drain(0)
    assert world.pincode_state().status == "state_mismatch"
    assert world.shopify.order.tags == (PINCODE_MISMATCH_TAG,)

    await _typed_change(world, monkeypatch, AddressChanges(state="Gujarat"), "wamid.fix1")
    assert len(readbacks) == 1 and world.shopify.update_calls == []
    await order_actions.dispatch_button(world.h.c, _button(readbacks[0][2][0][0], wa_id=WA_ID))

    (updated,) = world.shopify.update_calls
    assert (updated.province, updated.province_code, updated.zip) == ("Gujarat", "GJ", "395007")
    assert world.shopify.removed == [(GID, [PINCODE_MISMATCH_TAG])]
    assert world.shopify.order.tags == (ADDRESS_UPDATED_TAG,)
    assert world.pincode_state().status == "ok"
    assert world.pincode_state().warn_due_at is None
    assert sends.last_text == copy_for("address_updated", "en").format(order_name=NAME)

    assert await world.drain(PLUS_2H15) == NOTHING_DUE
    assert await world.drain(PLUS_3H) == NOTHING_DUE
    assert world.sender.calls == []
    assert len(world.h.ops_alerts) == 1  # the original flag alert only


@pytest.mark.parametrize(
    "changes",
    [AddressChanges(pincode="999999"), AddressChanges(state="Maharashtra")],
    ids=["unknown_pincode", "state_contradicts_pincode"],
)
async def test_chat_change_to_a_hard_failing_pincode_is_refused_with_the_reason(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    readbacks: list[tuple[str, str, list[tuple[str, str]]]],
    changes: AddressChanges,
) -> None:
    await world.seed(_order())

    await _typed_change(world, monkeypatch, changes, "wamid.hard1")

    assert readbacks == []  # no read-back, so no button to tap
    assert world.h.sent[-1] == copy_for("address_problem_pincode", "en")
    assert world.shopify.update_calls == [] and world.shopify.added == []
    assert world.shopify.order.shipping_address == ADDRESS


async def test_chat_change_with_a_soft_city_mismatch_is_allowed(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    readbacks: list[tuple[str, str, list[tuple[str, str]]]],
    sends: Sends,
) -> None:
    await world.seed(_order())

    await _typed_change(world, monkeypatch, AddressChanges(city="Mumbai"), "wamid.soft1")
    assert len(readbacks) == 1 and "Mumbai" in readbacks[0][1]
    await order_actions.dispatch_button(world.h.c, _button(readbacks[0][2][0][0], wa_id=WA_ID))

    (updated,) = world.shopify.update_calls
    assert updated.city == "Mumbai" and updated.zip == "395007"
    assert sends.last_text == copy_for("address_updated", "en").format(order_name=NAME)
    assert world.pincode_state().status == "city_mismatch"
    assert world.pincode_state().warn_due_at is None
    assert world.shopify.order.tags == (ADDRESS_UPDATED_TAG, PINCODE_MISMATCH_TAG)


# --- "Address is Correct" on a hard-flagged order, then the review tap ---


async def test_address_is_correct_on_a_hard_flag_prompts_and_the_review_tap_stops_the_warning(
    world: World, sends: Sends
) -> None:
    await world.seed(_order(address=WRONG_STATE))
    await world.drain(0)
    assert world.shopify.added == [(GID, [PINCODE_MISMATCH_TAG])]

    await order_actions.dispatch_button(
        world.h.c, _button(encode_correct_payload(GID), wa_id=WA_ID, mid="m-ok")
    )
    assert sends.texts == []
    assert len(sends.buttons) == 1
    _to, body, buttons = sends.buttons[0]
    assert "395007" in body and "Gujarat" in body
    assert buttons == [(encode_review_payload(GID), copy_for("pincode_review_title", "en"))]
    assert ADDRESS_CONFIRMED_TAG not in world.shopify.order.tags
    assert world.shopify.added == [(GID, [PINCODE_MISMATCH_TAG])]
    assert world.h.c.ingest.order_actions == []  # type: ignore[attr-defined]

    await order_actions.dispatch_button(
        world.h.c, _button(encode_review_payload(GID), wa_id=WA_ID, mid="m-review")
    )
    assert world.shopify.added == [
        (GID, [PINCODE_MISMATCH_TAG]),
        (GID, [PINCODE_REVIEW_TAG]),
    ]
    assert world.pincode_state().review_at is not None
    assert sends.last_text == copy_for("pincode_review_done", "en").format(order_name=NAME)

    assert await world.drain(PLUS_2H15) == NOTHING_DUE
    assert await world.drain(PLUS_3H) == NOTHING_DUE
    assert world.sender.calls == []


# --- the order moves on before the warning is due ---


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"cancelled_at": "2026-12-21T09:00:00Z"}, "cancelled"),
        ({"fulfillment_status": "FULFILLED"}, "dispatched"),
    ],
    ids=["cancelled", "dispatched"],
)
async def test_order_closed_before_due_skips_the_warning_with_the_reason(
    world: World, changes: dict[str, object], reason: str
) -> None:
    await world.seed(_order(address=WRONG_STATE))
    await world.drain(0)
    world.shopify.order = replace(world.shopify.order, **changes)  # type: ignore[arg-type]

    due = await world.drain(PLUS_2H15)
    assert due["pincode_warnings"] == {
        "due": 1,
        "queued": 0,
        "skipped": 1,
        "retry": 0,
        "unknown": 0,
    }
    assert due["sent"] == 0 and world.sender.calls == []
    assert world.pincode_state().warn_skip_reason == reason
    assert await world.h.c.ingest.find_outbound_by_dedupe_key(f"pincode_warning:{GID}") is None

    assert await world.drain(PLUS_3H) == NOTHING_DUE
    assert world.sender.calls == []


# --- courier address failure ---


async def test_courier_address_failure_tags_and_alerts_once_across_repeated_sweeps(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    await world.seed(_order(fulfillment_status="FULFILLED"))
    _, fgid = await seed_fulfillment(1)
    fetched: list[str] = []

    async def fake_fetch(http: object, awb: str, *, timeout: float = 4.0):  # type: ignore[no-untyped-def]
        fetched.append(awb)
        return tracking("in_transit", remark="Incorrect address")

    async def no_inline_send(c: object, outbound_id: int | None, timeout: float = 3.0) -> None:
        return None

    monkeypatch.setattr("app.jobs.tracking_sweep.fetch_tracking", fake_fetch)
    monkeypatch.setattr("app.channels.shopify_webhook.send_inline_outbound", no_inline_send)
    c = world.h.c

    first = await run_tracking_sweep(c)
    assert first["checked"] == 1 and first["errors"] == 0
    assert world.shopify.added == [(GID, [ADDRESS_FAILED_TAG])]
    assert len(world.h.ops_alerts) == 1
    to, text = world.h.ops_alerts[0]
    assert to == OWNER and NAME in text and ADDRESS_FAILED_TAG in text

    for sweep_no in (2, 3):
        # Age the recorded check past the 50 minute re-check window so the parcel is polled again.
        await c.ingest.set_fulfillment_shipment_status(
            fgid, "in_transit", checked_at=datetime.now(UTC) - timedelta(hours=2)
        )
        again = await run_tracking_sweep(c)
        assert again["checked"] == 1 and again["errors"] == 0, sweep_no

    assert fetched == ["AWB1", "AWB1", "AWB1"]  # the sweeps really did poll it each time
    assert world.shopify.added == [(GID, [ADDRESS_FAILED_TAG])]
    assert len(world.h.ops_alerts) == 1
    assert world.sender.calls == []  # nothing is ever sent to the customer for this


# --- send_mode policy ---


@pytest.mark.parametrize(
    ("mode", "allowlist"),
    [("shadow", []), ("allowlist", ["+911111111111"])],
    ids=["shadow", "allowlist_miss"],
)
async def test_suppressed_send_mode_suppresses_the_warning_row_and_the_tap(
    world: World, sends: Sends, mode: str, allowlist: list[str]
) -> None:
    await world.seed(_order(address=WRONG_STATE))
    await world.drain(0)  # flagged under live mode: one alert
    assert len(world.h.ops_alerts) == 1
    await world.set_controls(mode, allowlist)

    due = await world.drain(PLUS_2H15)
    assert due["pincode_warnings"] == {
        "due": 1,
        "queued": 1,
        "skipped": 0,
        "retry": 0,
        "unknown": 0,
    }
    assert due["suppressed"] == 1 and due["sent"] == 0
    assert world.sender.calls == []
    views = {v.dedupe_key: v for v in await world.h.c.ingest.recent_outbound(20)}
    assert views[f"pincode_warning:{GID}"].state == "suppressed"

    # The tap path is governed by the same policy and is untouched by this feature: no reply and
    # no mutation for a suppressed number.
    await order_actions.dispatch_button(world.h.c, _button(encode_review_payload(GID), wa_id=WA_ID))
    assert sends.texts == [] and sends.buttons == []
    assert world.shopify.added == [(GID, [PINCODE_MISMATCH_TAG])]
    assert world.pincode_state().review_at is None

    assert await world.drain(PLUS_3H) == NOTHING_DUE  # the suppressed row is never retried
    assert world.sender.calls == []


async def test_allowlisted_customer_gets_the_warning_and_the_review_tap_replies(
    world: World, sends: Sends
) -> None:
    await world.seed(_order(address=WRONG_STATE))
    await world.drain(0)
    await world.set_controls("allowlist", [PHONE])

    due = await world.drain(PLUS_2H15)
    assert due["sent"] == 1 and due["suppressed"] == 0
    assert world.templates == ["v2_pincode_warning"]

    await order_actions.dispatch_button(world.h.c, _button(encode_review_payload(GID), wa_id=WA_ID))
    assert world.shopify.added[-1] == (GID, [PINCODE_REVIEW_TAG])
    assert sends.last_text == copy_for("pincode_review_done", "en").format(order_name=NAME)


# --- drain result shape ---


async def test_drain_with_nothing_due_keeps_the_pre_change_result_shape(world: World) -> None:
    assert await world.drain(0) == NOTHING_DUE

    await world.seed(_order())  # a clean address: checked ok, nothing flagged
    checked = await world.drain(0)
    assert checked["pincode_checks"] == {
        "due": 1,
        "ok": 1,
        "flagged": 0,
        "skipped": 0,
        "retry": 0,
        "alert_failed": 0,
        "unknown": 0,
    }
    assert "pincode_warnings" not in checked
    assert world.shopify.added == [] and world.h.ops_alerts == []

    assert await world.drain(PLUS_3H) == NOTHING_DUE

    await world.h.c.ingest.enqueue_outbound(
        OutboundDraft(
            dedupe_key="order_reminder:gid://shopify/Order/2",
            kind="order_reminder",
            phone_e164=PHONE,
            payload_json='{"template": "v2_cod", "language": "en",'
            ' "body_params": {"customer_name": "A", "order_id": "tavas2"}}',
        )
    )
    assert await world.drain(PLUS_3H) == {**NOTHING_DUE, "drained": 1, "sent": 1}


# --- a real pincode missing from the directory (deviation #13: soft ``unlisted``) ---


async def _with_chennai_prefix(world: World) -> None:
    """Add one Tamil Nadu 600xxx row so the 600 prefix is known; 600079 itself stays absent."""
    rows = [PincodeRow(z, "Adajan S.O", "Surat", "GJ", "Gujarat") for z in ("395001", "395007")]
    await world.h.c.ingest.replace_pincode_directory([*rows, CHENNAI_ROW])


async def test_cod_unlisted_pincode_tags_and_alerts_the_owner_but_never_the_customer(
    world: World, sends: Sends
) -> None:
    await _with_chennai_prefix(world)
    await world.seed(_order(address=SOWCARPET))

    flagged = await world.drain(0)
    assert flagged["pincode_checks"] == FLAGGED_ONE
    assert world.shopify.added == [(GID, [PINCODE_UNLISTED_TAG])]
    assert len(world.h.ops_alerts) == 1
    to, text = world.h.ops_alerts[0]
    assert to == OWNER and NAME in text and "600079" in text
    assert "not in the postal directory" in text
    assert world.pincode_state().status == "unlisted"
    assert world.pincode_state().warn_due_at is None

    assert await world.drain(PLUS_2H15) == NOTHING_DUE
    assert await world.drain(PLUS_3H) == NOTHING_DUE
    assert world.sender.calls == []  # never a template 9
    assert len(world.h.ops_alerts) == 1

    # "Address is Correct" confirms as usual: no prompt, no review button.
    await order_actions.dispatch_button(
        world.h.c, _button(encode_correct_payload(GID), wa_id=WA_ID, mid="m-ok")
    )
    assert sends.buttons == []
    assert sends.last_text == copy_for("address_confirmed", "en").format(order_name=NAME)
    # C1: a COD address-ok tap also implicitly confirms the order (adds the confirmed tag).
    assert world.shopify.order.tags == (PINCODE_UNLISTED_TAG, ADDRESS_CONFIRMED_TAG, "confirmed")


async def test_absent_pincode_whose_prefix_is_another_states_stays_a_hard_flag(
    world: World,
) -> None:
    await _with_chennai_prefix(world)
    await world.seed(_order(address=replace(ADDRESS, zip="600079")))  # 6xxxxx on a Gujarat address

    await world.drain(0)
    assert world.shopify.added == [(GID, [PINCODE_INVALID_TAG])]
    assert world.pincode_state().status == "invalid"
    due = await world.drain(PLUS_2H15)
    assert due["sent"] == 1
    assert world.templates == ["v2_pincode_warning"]


async def test_chat_change_to_an_unlisted_pincode_is_allowed(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    readbacks: list[tuple[str, str, list[tuple[str, str]]]],
    sends: Sends,
) -> None:
    await _with_chennai_prefix(world)
    await world.seed(_order())

    changes = AddressChanges(city="Chennai", state="Tamil Nadu", pincode="600079")
    await _typed_change(world, monkeypatch, changes, "wamid.unlisted1")
    assert len(readbacks) == 1 and "600079" in readbacks[0][1]
    await order_actions.dispatch_button(world.h.c, _button(readbacks[0][2][0][0], wa_id=WA_ID))

    (updated,) = world.shopify.update_calls
    assert (updated.city, updated.province_code, updated.zip) == ("Chennai", "TN", "600079")
    assert sends.last_text == copy_for("address_updated", "en").format(order_name=NAME)
    assert world.pincode_state().status == "unlisted"
    assert world.pincode_state().warn_due_at is None
    assert world.shopify.order.tags == (ADDRESS_UPDATED_TAG, PINCODE_UNLISTED_TAG)
    assert await world.drain(PLUS_3H) == NOTHING_DUE
    assert world.sender.calls == []


async def test_chat_change_to_an_absent_pincode_of_another_state_is_refused(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    readbacks: list[tuple[str, str, list[tuple[str, str]]]],
) -> None:
    await _with_chennai_prefix(world)
    await world.seed(_order())

    await _typed_change(world, monkeypatch, AddressChanges(pincode="600079"), "wamid.hard2")
    assert readbacks == []
    assert world.h.sent[-1] == copy_for("address_problem_pincode", "en")
    assert world.shopify.update_calls == [] and world.shopify.added == []
