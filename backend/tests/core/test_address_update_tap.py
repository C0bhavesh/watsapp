"""'Yes, update address' tap dispatch (Task 11).

The dispatcher re-fetches live and ownership-checks before the handler runs; the commit itself is
covered in test_address_flow. These tests pin the wiring: reply, idempotency, refusal,
audit-on-error and that typed text can never mutate.
"""

# ruff: noqa: F811  (the imported `sends` fixture is re-used as a test argument)
import json
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta

import pytest

from app.channels.copy import copy_for
from app.core import order_actions
from app.core.address_payloads import encode_update_payload
from app.core.address_rules import ADDRESS_UPDATE_ACTION
from app.core.order_actions import _parse_payload, dispatch_button
from app.core.pincode_check import PincodeRow
from app.shopify.errors import ShopifyGraphQLError
from app.shopify.models import ShippingAddress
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

CURRENT = ShippingAddress(
    first_name="A",
    last_name="B",
    address1="1 Main Road",
    address2=None,
    city="Surat",
    province="Gujarat",
    province_code="GJ",
    zip="395001",
    country_code="IN",
    phone="+919876543210",
)
NEW = replace(CURRENT, address1="22 New Street")


class UpdateShopify(FakeShopify):
    def __init__(self, *args: object, update_raises: Exception | None = None, **kw: object) -> None:
        super().__init__(*args, **kw)  # type: ignore[arg-type]
        self.update_raises = update_raises
        self.update_calls: list[ShippingAddress] = []

    async def update_shipping_address(self, auth: object, address: ShippingAddress) -> None:
        self.update_calls.append(address)
        if self.update_raises:
            raise self.update_raises


async def _pending(c: object, address: ShippingAddress = NEW, *, ttl_min: int = 30) -> int:
    now = datetime.now(UTC)
    return await c.ingest.create_pending_address(  # type: ignore[attr-defined]
        GID, OWNER_E164, json.dumps(asdict(address)), now, now + timedelta(minutes=ttl_min)
    )


def _payload(pending_id: int) -> str:
    return encode_update_payload(pending_id, GID)


def _updated_text() -> str:
    return copy_for("address_updated", "en").format(order_name=ORDER_NAME)


# --- _parse_payload ---


def test_parse_update_payload() -> None:
    assert _parse_payload(f"order:addr:update:7|{GID}") == ("address_update", GID)


@pytest.mark.parametrize(
    "bad", ["order:addr:update:x|gid://shopify/Order/1", "order:addr:update:7|nope"]
)
def test_parse_update_payload_malformed_is_none(bad: str) -> None:
    assert _parse_payload(bad) is None


async def _container(master_key: str, shopify: object, **kw: object):  # type: ignore[no-untyped-def]
    c = await _base_container(master_key, shopify, **kw)  # type: ignore[arg-type]
    # The pincode gate is real: the directory must know the test address's pincode.
    await c.ingest.replace_pincode_directory(
        [PincodeRow("395001", "Adajan S.O", "Surat", "GJ", "Gujarat")]
    )
    return c


# --- the tap ---


async def test_tap_commits_and_replies_updated(master_key: str, sends: Sends) -> None:
    shopify = UpdateShopify(order=_order())
    c = await _container(master_key, shopify)
    await dispatch_button(c, _button(_payload(await _pending(c))))
    assert shopify.update_calls == [NEW]
    assert sends.last_text == _updated_text()


async def test_interactive_tap_also_handled(master_key: str, sends: Sends) -> None:
    shopify = UpdateShopify(order=_order())
    c = await _container(master_key, shopify)
    await dispatch_button(c, _interactive(_payload(await _pending(c))))
    assert len(shopify.update_calls) == 1


async def test_double_tap_updates_once(master_key: str, sends: Sends) -> None:
    shopify = UpdateShopify(order=_order())
    c = await _container(master_key, shopify)
    payload = _payload(await _pending(c))
    await dispatch_button(c, _button(payload, mid="m1"))
    await dispatch_button(c, _button(payload, mid="m2"))
    assert len(shopify.update_calls) == 1
    assert sends.last_text == copy_for("address_expired", "en")


async def test_foreign_phone_gets_not_found_and_pending_untouched(
    master_key: str, sends: Sends
) -> None:
    shopify = UpdateShopify(order=_order(phone="+919999999999"))
    c = await _container(master_key, shopify)
    pending_id = await _pending(c)
    await dispatch_button(c, _button(_payload(pending_id)))
    assert shopify.update_calls == []
    assert sends.last_text == copy_for("not_found", "en")
    # The row was never consumed: it is still claimable.
    assert (
        await c.ingest.consume_pending_address(pending_id, GID, OWNER_E164, datetime.now(UTC))
        is not None
    )


async def test_shopify_error_audits_hands_over_and_replies_address_failed(
    master_key: str, sends: Sends, monkeypatch: pytest.MonkeyPatch
) -> None:
    handovers: list[str] = []

    async def _hand_over(c: object, cfg: object, controls: object, wa_id: str, lang: str) -> None:
        handovers.append(wa_id)

    monkeypatch.setattr(order_actions, "hand_over_to_team", _hand_over)
    shopify = UpdateShopify(order=_order(), update_raises=ShopifyGraphQLError(["boom"], ["X"]))
    c = await _container(master_key, shopify)
    pending_id = await _pending(c)
    await dispatch_button(c, _button(_payload(pending_id)))
    assert sends.last_text == copy_for("address_failed", "en")
    assert len(handovers) == 1
    assert (
        await c.ingest.consume_pending_address(pending_id, GID, OWNER_E164, datetime.now(UTC))
        is None
    )
    rows = [r for r in c.ingest.order_actions if r["action"] == ADDRESS_UPDATE_ACTION]
    assert len(rows) == 1 and rows[0]["result"] == "error"


async def test_malformed_payload_replies_error_fallback(master_key: str, sends: Sends) -> None:
    shopify = UpdateShopify(order=_order())
    c = await _container(master_key, shopify)
    await dispatch_button(c, _button("order:addr:update:x|" + GID))
    assert shopify.update_calls == []
    assert sends.last_text == copy_for("error_fallback", "en")


async def test_handoff_outcome_opens_team_case(
    master_key: str, sends: Sends, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[str] = []

    async def _hand_over(c: object, cfg: object, controls: object, wa_id: str, lang: str) -> None:
        events.append("handover")

    monkeypatch.setattr(order_actions, "hand_over_to_team", _hand_over)
    shopify = UpdateShopify(order=_order(fulfillment_status="FULFILLED"))
    c = await _container(master_key, shopify)
    await dispatch_button(c, _button(_payload(await _pending(c))))
    assert shopify.update_calls == []
    assert events == ["handover"]
    assert sends.last_text == copy_for("address_too_late", "en").format(order_name=ORDER_NAME)


async def test_unparseable_button_payload_never_mutates(master_key: str, sends: Sends) -> None:
    # Only a well-formed update payload reaches the mutation; Task 13 proves typed free text.
    assert _parse_payload("yes") is None
    shopify = UpdateShopify(order=_order())
    c = await _container(master_key, shopify)
    await _pending(c)
    await dispatch_button(c, _button("yes"))
    assert shopify.update_calls == []


async def test_pending_row_of_another_order_is_not_consumed(master_key: str, sends: Sends) -> None:
    other = "gid://shopify/Order/999"
    shopify = UpdateShopify(order=_order())
    c = await _container(master_key, shopify)
    now = datetime.now(UTC)
    other_id = await c.ingest.create_pending_address(
        other, OWNER_E164, json.dumps(asdict(NEW)), now, now + timedelta(minutes=30)
    )
    await dispatch_button(c, _button(encode_update_payload(other_id, GID)))
    assert shopify.update_calls == []
    assert sends.last_text in (copy_for("address_expired", "en"), copy_for("not_found", "en"))
    assert await c.ingest.consume_pending_address(other_id, other, OWNER_E164, now) is not None
