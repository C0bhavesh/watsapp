"""'Address is Correct' tap and the COD Confirm tap pulling the address prompt forward (Task 9).

Reuses the FakeShopify / container / event helpers of test_button_dispatch. Every test pins a rule:
the tag is added once and idempotently, the gate and cancelled states stop the mutation, ownership
is the same non-enumerable refusal, a failed tag is audited, and the pull-forward is best effort.
"""

# ruff: noqa: F811  (the imported `sends` fixture is re-used as a test argument)
from dataclasses import replace
from datetime import UTC, datetime

import pytest

from app.channels.copy import copy_for
from app.core.address_rules import ADDRESS_CONFIRM_ACTION, ADDRESS_CONFIRMED_TAG
from app.core.order_actions import _parse_payload, dispatch_button
from app.core.pincode_check import PincodeRow
from app.shopify.errors import ShopifyGraphQLError
from app.shopify.models import Order, ShippingAddress
from app.store.base import MappingUpsert
from tests.core.test_button_dispatch import (  # noqa: F401  (sends is a fixture)
    GID,
    ORDER_NAME,
    OWNER_E164,
    FakeShopify,
    Sends,
    _button,
    _interactive,
    _order,
    sends,
)
from tests.core.test_button_dispatch import (
    _container as _base_container,
)


async def _container(master_key: str, shopify: FakeShopify, **kw: object):  # type: ignore[no-untyped-def]
    c = await _base_container(master_key, shopify, **kw)  # type: ignore[arg-type]
    # The pincode gate is real: the directory must know the test address's pincode.
    await c.ingest.replace_pincode_directory(
        [PincodeRow("395001", "Adajan S.O", "Surat", "GJ", "Gujarat")]
    )
    return c


OK_PAYLOAD = f"order:address:ok:{GID}"
ADDRESS = ShippingAddress(
    first_name="A",
    last_name="B",
    address1="1 Main Road",
    address2=None,
    city="Surat",
    province="Gujarat",
    province_code="GJ",
    zip="395001",
    country_code="IN",
    phone=None,
)


def _with_address(order: Order) -> Order:
    return replace(order, shipping_address=ADDRESS)


def _seed_mapping(c: object, gid: str = GID) -> None:
    c.ingest.mappings[gid] = MappingUpsert(  # type: ignore[attr-defined]
        order_gid=gid,
        order_name=ORDER_NAME,
        order_number_int=1,
        phone_e164=OWNER_E164,
        customer_name=None,
        email=None,
        language="en",
        financial_status_at_create="PENDING",
        is_cod=True,
    )


def _confirmed_text() -> str:
    return copy_for("address_confirmed", "en").format(order_name=ORDER_NAME)


# --- _parse_payload ---


def test_parse_address_ok_payload() -> None:
    assert _parse_payload("order:address:ok:gid://shopify/Order/1") == (
        "address_ok",
        "gid://shopify/Order/1",
    )


def test_parse_address_ok_rejects_non_gid() -> None:
    assert _parse_payload("order:address:ok:nope") is None


# --- the tap ---


async def test_cod_tap_confirms_address_and_implicitly_confirms_the_order(
    master_key: str, sends: Sends
) -> None:
    # C1: a COD "Address is Correct" tap that lands before the Confirm Order tap marks BOTH the
    # address AND the order confirmed -- the confirmed tag (same deterministic tagsAdd the Confirm
    # Order tap uses) is added, the confirm action recorded, and the mapping leaves template_sent.
    shopify = FakeShopify(order=_with_address(_order(payment_gateway_names=("Cash on Delivery",))))
    c = await _container(master_key, shopify)
    _seed_mapping(c)
    await dispatch_button(c, _button(OK_PAYLOAD))
    assert shopify.add_tags_calls == [(GID, [ADDRESS_CONFIRMED_TAG]), (GID, ["confirmed"])]
    assert sends.last_text == _confirmed_text()
    addr = [r for r in c.ingest.order_actions if r["action"] == ADDRESS_CONFIRM_ACTION]
    confirm = [r for r in c.ingest.order_actions if r["action"] == "confirm"]
    assert len(addr) == 1 and addr[0]["result"] == "ok"
    assert len(confirm) == 1 and confirm[0]["result"] == "ok"
    assert c.ingest._mapping_status[GID] == "confirmed"


async def test_prepaid_tap_confirms_address_only_not_the_order(
    master_key: str, sends: Sends
) -> None:
    # C1 is COD-only: a prepaid order's address tap adds ONLY the address tag, never the confirmed
    # tag (a prepaid order is marked confirmed at template-send time, B1, and the confirmed tag is
    # the COD-confirmation tag).
    shopify = FakeShopify(order=_with_address(_order(payment_gateway_names=("razorpay",))))
    c = await _container(master_key, shopify)
    await dispatch_button(c, _button(OK_PAYLOAD))
    assert shopify.add_tags_calls == [(GID, [ADDRESS_CONFIRMED_TAG])]
    assert sends.last_text == _confirmed_text()
    assert [r["action"] for r in c.ingest.order_actions] == [ADDRESS_CONFIRM_ACTION]


async def test_interactive_tap_also_handled(master_key: str, sends: Sends) -> None:
    shopify = FakeShopify(order=_with_address(_order()))
    c = await _container(master_key, shopify)
    await dispatch_button(c, _interactive(OK_PAYLOAD))
    # COD order (default gateway): address tag + implicit confirm tag (C1).
    assert shopify.add_tags_calls == [(GID, [ADDRESS_CONFIRMED_TAG]), (GID, ["confirmed"])]


async def test_second_tap_makes_no_second_mutation(master_key: str, sends: Sends) -> None:
    shopify = FakeShopify(order=_with_address(_order()))
    c = await _container(master_key, shopify)
    await dispatch_button(c, _button(OK_PAYLOAD, mid="m1"))
    await dispatch_button(c, _button(OK_PAYLOAD, mid="m2"))
    # First tap: address tag + implicit confirm tag (COD, C1). Second tap: the live order already
    # carries the address tag, so the early idempotent return makes NO further mutation.
    assert shopify.add_tags_calls == [(GID, [ADDRESS_CONFIRMED_TAG]), (GID, ["confirmed"])]
    assert [t[1] for t in sends.texts] == [_confirmed_text(), _confirmed_text()]
    assert len([r for r in c.ingest.order_actions if r["action"] == ADDRESS_CONFIRM_ACTION]) == 1


async def test_tap_without_shipping_address_still_confirms(master_key: str, sends: Sends) -> None:
    # The gate is only consulted when the live order carries an address; a COD order still gets the
    # implicit order confirm (C1).
    shopify = FakeShopify(order=_order())
    c = await _container(master_key, shopify)
    await dispatch_button(c, _button(OK_PAYLOAD))
    assert shopify.add_tags_calls == [(GID, [ADDRESS_CONFIRMED_TAG]), (GID, ["confirmed"])]


async def test_address_ok_after_cancel_confirm_does_not_confirm_order(
    master_key: str, sends: Sends
) -> None:
    # Fix 1: Address-OK on an order whose cancel was already requested confirms the ADDRESS but must
    # NEVER (implicitly) confirm the order -- no confirmed tag, status stays cancel_requested.
    shopify = FakeShopify(
        order=_with_address(
            _order(payment_gateway_names=("Cash on Delivery",), tags=("bot-cancel-requested",))
        )
    )
    c = await _container(master_key, shopify)
    _seed_mapping(c)
    c.ingest._mapping_status[GID] = "cancel_requested"  # type: ignore[attr-defined]
    await dispatch_button(c, _button(OK_PAYLOAD))
    assert shopify.add_tags_calls == [(GID, [ADDRESS_CONFIRMED_TAG])]  # address only, never confirm
    assert sends.last_text == _confirmed_text()
    assert [r["action"] for r in c.ingest.order_actions] == [ADDRESS_CONFIRM_ACTION]
    assert c.ingest._mapping_status[GID] == "cancel_requested"


async def test_address_ok_when_order_already_confirmed_adds_no_confirm_tag(
    master_key: str, sends: Sends
) -> None:
    # Fix 2: the live order already carries the confirmed tag; Address-OK adds the address tag and
    # the implicit confirm is an idempotent no-op (no second confirmed tag), status stays confirmed.
    shopify = FakeShopify(order=_with_address(_order(tags=("confirmed",))))
    c = await _container(master_key, shopify)
    _seed_mapping(c)
    c.ingest._mapping_status[GID] = "confirmed"  # type: ignore[attr-defined]
    await dispatch_button(c, _button(OK_PAYLOAD))
    assert shopify.add_tags_calls == [(GID, [ADDRESS_CONFIRMED_TAG])]
    assert c.ingest._mapping_status[GID] == "confirmed"


async def test_implicit_confirm_shopify_error_is_audited_and_address_stands(
    master_key: str, sends: Sends, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Fix 3: when the implicit order confirm's tagsAdd raises a ShopifyError, the failed confirm is
    # AUDITED (confirm/error) but the address confirmation still stands (reply + address tag + ok).
    shopify = FakeShopify(order=_with_address(_order()))
    c = await _container(master_key, shopify)
    _seed_mapping(c)
    original_add_tags = shopify.add_tags

    async def failing_add_tags(auth: object, tags: object) -> None:
        if list(tags) == ["confirmed"]:  # type: ignore[call-overload]
            raise ShopifyGraphQLError(["boom"], ["X"])
        await original_add_tags(auth, tags)  # type: ignore[arg-type]

    monkeypatch.setattr(shopify, "add_tags", failing_add_tags)
    await dispatch_button(c, _button(OK_PAYLOAD))
    assert shopify.add_tags_calls == [(GID, [ADDRESS_CONFIRMED_TAG])]  # address tag recorded
    assert sends.last_text == _confirmed_text()  # address confirmation still stands
    confirm = [r for r in c.ingest.order_actions if r["action"] == "confirm"]
    assert len(confirm) == 1 and confirm[0]["result"] == "error"
    # The order was not confirmed (tag failed), so the status was never advanced.
    assert c.ingest._mapping_status.get(GID) != "confirmed"


async def test_hard_pincode_address_ok_does_not_confirm_order(
    master_key: str, sends: Sends
) -> None:
    # Fix 6: a HARD pincode flag sends the review button and returns BEFORE any tag -- the order is
    # neither address-confirmed nor (implicitly) order-confirmed.
    hard = FakeShopify(order=replace(_order(), shipping_address=replace(ADDRESS, zip="000000")))
    c = await _container(master_key, hard)
    _seed_mapping(c)
    await dispatch_button(c, _button(OK_PAYLOAD))
    assert hard.add_tags_calls == []  # no address tag, no confirmed tag
    assert len(sends.buttons) == 1  # the review-button prompt
    assert c.ingest._mapping_status.get(GID) != "confirmed"  # order never confirmed


async def test_cancelled_order_refuses_without_mutation(master_key: str, sends: Sends) -> None:
    shopify = FakeShopify(order=_with_address(_order(cancelled_at="2026-12-01T00:00:00Z")))
    c = await _container(master_key, shopify)
    await dispatch_button(c, _button(OK_PAYLOAD))
    assert shopify.add_tags_calls == []
    assert sends.last_text == copy_for("already_cancelled", "en")
    assert c.ingest.order_actions == []


async def test_foreign_phone_gets_not_found_and_no_mutation(master_key: str, sends: Sends) -> None:
    shopify = FakeShopify(order=_with_address(_order(phone="+919999999999")))
    c = await _container(master_key, shopify)
    await dispatch_button(c, _button(OK_PAYLOAD))
    assert shopify.add_tags_calls == []
    assert sends.last_text == copy_for("not_found", "en")
    assert ORDER_NAME not in sends.last_text
    assert c.ingest.order_actions == []


async def test_add_tags_failure_audits_error_and_replies_fallback(
    master_key: str, sends: Sends
) -> None:
    shopify = FakeShopify(
        order=_with_address(_order()),
        add_tags_raises=ShopifyGraphQLError(["boom"], ["X"]),
    )
    c = await _container(master_key, shopify)
    await dispatch_button(c, _button(OK_PAYLOAD))
    assert sends.last_text == copy_for("error_fallback", "en")
    rows = [r for r in c.ingest.order_actions if r["action"] == ADDRESS_CONFIRM_ACTION]
    assert len(rows) == 1 and rows[0]["result"] == "error"


async def test_shadow_mode_suppresses_tap(master_key: str, sends: Sends) -> None:
    shopify = FakeShopify(order=_with_address(_order()))
    c = await _container(master_key, shopify, send_mode="shadow")
    await dispatch_button(c, _button(OK_PAYLOAD))
    assert shopify.get_calls == [] and shopify.add_tags_calls == []
    assert c.ingest.order_actions == []
    assert sends.texts == []


# --- COD Confirm pulls the address prompt forward ---


async def _due_gids(c: object) -> list[str]:
    due = await c.ingest.find_due_address_prompts(datetime.now(UTC))  # type: ignore[attr-defined]
    return [d.order_gid for d in due]


async def test_cod_confirm_pulls_address_prompt_due(master_key: str, sends: Sends) -> None:
    shopify = FakeShopify(order=_order())
    c = await _container(master_key, shopify)
    _seed_mapping(c)
    assert await _due_gids(c) == []
    await dispatch_button(c, _button(f"order:confirm:{GID}"))
    assert await _due_gids(c) == [GID]
    assert sends.last_text == copy_for("order_confirmed", "en").format(order_name=ORDER_NAME)


async def test_non_confirm_taps_do_not_schedule_prompt(master_key: str, sends: Sends) -> None:
    shopify = FakeShopify(order=_with_address(_order()))
    c = await _container(master_key, shopify)
    _seed_mapping(c)
    await dispatch_button(c, _button(OK_PAYLOAD))
    await dispatch_button(c, _button(f"order:cancel:{GID}"))
    assert await _due_gids(c) == []


async def test_pull_forward_failure_never_breaks_confirmation(
    master_key: str, sends: Sends, monkeypatch: pytest.MonkeyPatch
) -> None:
    shopify = FakeShopify(order=_order())
    c = await _container(master_key, shopify)
    _seed_mapping(c)

    async def _boom(gid: str, due_at: datetime) -> None:
        raise RuntimeError("db down")

    monkeypatch.setattr(c.ingest, "set_address_due", _boom)
    await dispatch_button(c, _button(f"order:confirm:{GID}"))
    assert len(shopify.add_tags_calls) == 1
    assert sends.last_text == copy_for("order_confirmed", "en").format(order_name=ORDER_NAME)
    rows = [r for r in c.ingest.order_actions if r["action"] == "confirm"]
    assert rows[0]["result"] == "ok"


async def test_retap_on_confirmed_cod_does_not_break(master_key: str, sends: Sends) -> None:
    # The early already-tagged return never reaches the pull-forward: acceptable (it was set on
    # the first tap).
    shopify = FakeShopify(order=_order())
    c = await _container(master_key, shopify)
    _seed_mapping(c)
    await dispatch_button(c, _button(f"order:confirm:{GID}", mid="m1"))
    await dispatch_button(c, _button(f"order:confirm:{GID}", mid="m2"))
    assert len(shopify.add_tags_calls) == 1
    assert sends.last_text == copy_for("order_confirmed", "en").format(order_name=ORDER_NAME)
    assert await _due_gids(c) == [GID]
