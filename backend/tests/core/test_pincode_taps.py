"""Pincode review tap and the hard-flag prompt on 'Address is Correct' (Plan 4, Task 10).

Reuses the harness of test_address_taps. Every test pins a rule: the review tap tags once and
idempotently, a cancelled or foreign order never mutates, a failed tag is audited, and a HARD flag
turns the Address-is-Correct tap into a prompt (no address-confirmed tag) while SOFT/ok still
confirm.
"""

# ruff: noqa: F811  (the imported `sends` fixture is re-used as a test argument)
from dataclasses import replace
from datetime import UTC, datetime

import pytest

from app.channels.copy import copy_for
from app.core.address_rules import ADDRESS_CONFIRM_ACTION, ADDRESS_CONFIRMED_TAG
from app.core.order_actions import _parse_payload, dispatch_button
from app.core.pincode_check import (
    PINCODE_INVALID_TAG,
    PINCODE_MISMATCH_TAG,
    PINCODE_REVIEW_ACTION,
    PINCODE_REVIEW_TAG,
    PINCODE_UNLISTED_TAG,
)
from app.core.pincode_payloads import encode_review_payload
from app.shopify.errors import ShopifyGraphQLError
from app.shopify.models import Order, ShippingAddress
from tests.core.test_address_taps import (
    ADDRESS,
    OK_PAYLOAD,
    _container,
    _seed_mapping,
    _with_address,
)
from tests.core.test_button_dispatch import (  # noqa: F401  (sends is a fixture)
    GID,
    ORDER_NAME,
    FakeShopify,
    Sends,
    _button,
    _order,
    sends,
)

REVIEW_PAYLOAD = encode_review_payload(GID)
OTHER_GID = "gid://shopify/Order/2"

# Directory knows 395001 as Surat/Gujarat (seeded by the shared _container).
STATE_MISMATCH_ADDRESS = replace(ADDRESS, province="Maharashtra", province_code="MH")
INVALID_ADDRESS = replace(ADDRESS, zip="000000")
SOFT_ADDRESS = replace(ADDRESS, city="Mumbai")
UNLISTED_ADDRESS = replace(ADDRESS, zip="395099")  # absent, but 395xxx is a Gujarat prefix


def _addressed(address: ShippingAddress, **kw: object) -> Order:
    return replace(_order(**kw), shipping_address=address)  # type: ignore[arg-type]


def _done_text() -> str:
    return copy_for("pincode_review_done", "en").format(order_name=ORDER_NAME)


def _review_rows(c: object) -> list[dict[str, object]]:
    return [r for r in c.ingest.order_actions if r["action"] == PINCODE_REVIEW_ACTION]  # type: ignore[attr-defined]


def test_parse_review_payload() -> None:
    assert _parse_payload(REVIEW_PAYLOAD) == ("pincode_review", GID)


def test_parse_review_payload_rejects_non_gid() -> None:
    assert _parse_payload("order:pincode:review:notagid") is None


# --- the review tap ---


async def test_review_tap_tags_stamps_audits_and_replies(master_key: str, sends: Sends) -> None:
    shopify = FakeShopify(order=_addressed(STATE_MISMATCH_ADDRESS, tags=(PINCODE_MISMATCH_TAG,)))
    c = await _container(master_key, shopify)
    _seed_mapping(c)
    await c.ingest.record_pincode_check(GID, "state_mismatch", datetime.now(UTC), None)
    assert c.ingest._pincode[GID].review_at is None  # type: ignore[attr-defined]
    await dispatch_button(c, _button(REVIEW_PAYLOAD, mid="r1"))
    assert shopify.add_tags_calls == [(GID, [PINCODE_REVIEW_TAG])]
    assert shopify.remove_tags_calls == []
    assert c.ingest._pincode[GID].review_at is not None  # type: ignore[attr-defined]
    rows = _review_rows(c)
    assert len(rows) == 1 and rows[0]["result"] == "ok" and rows[0]["source_wamid"] == "r1"
    assert sends.last_text == _done_text()
    assert PINCODE_MISMATCH_TAG in shopify._order.tags  # type: ignore[union-attr]


async def test_review_retap_adds_nothing_more(master_key: str, sends: Sends) -> None:
    shopify = FakeShopify(order=_addressed(STATE_MISMATCH_ADDRESS, tags=(PINCODE_MISMATCH_TAG,)))
    c = await _container(master_key, shopify)
    _seed_mapping(c)
    await dispatch_button(c, _button(REVIEW_PAYLOAD, mid="r1"))
    await dispatch_button(c, _button(REVIEW_PAYLOAD, mid="r2"))
    assert len(shopify.add_tags_calls) == 1
    assert len(_review_rows(c)) == 1
    assert [t[1] for t in sends.texts] == [_done_text(), _done_text()]


async def test_review_on_order_already_tagged_is_idempotent(master_key: str, sends: Sends) -> None:
    shopify = FakeShopify(order=_addressed(STATE_MISMATCH_ADDRESS, tags=(PINCODE_REVIEW_TAG,)))
    c = await _container(master_key, shopify)
    await dispatch_button(c, _button(REVIEW_PAYLOAD))
    assert shopify.add_tags_calls == []
    assert _review_rows(c) == []
    assert sends.last_text == _done_text()


async def test_review_tap_on_cancelled_order_refused(master_key: str, sends: Sends) -> None:
    shopify = FakeShopify(
        order=_addressed(STATE_MISMATCH_ADDRESS, cancelled_at="2026-12-01T00:00:00Z")
    )
    c = await _container(master_key, shopify)
    await dispatch_button(c, _button(REVIEW_PAYLOAD))
    assert shopify.add_tags_calls == []
    assert sends.last_text == copy_for("already_cancelled", "en")
    assert c.ingest.order_actions == []


async def test_review_tap_foreign_phone_not_found_no_mutation(
    master_key: str, sends: Sends
) -> None:
    shopify = FakeShopify(order=_addressed(ADDRESS, phone="+919999999999"))
    c = await _container(master_key, shopify)
    await dispatch_button(c, _button(REVIEW_PAYLOAD))
    assert shopify.add_tags_calls == []
    assert sends.last_text == copy_for("not_found", "en")
    assert ORDER_NAME not in sends.last_text
    assert c.ingest.order_actions == []


async def test_forged_gid_of_another_customers_order_refused(master_key: str, sends: Sends) -> None:
    # The button id is customer-controllable: a forged payload naming ANOTHER phone's order must be
    # refused by the ownership check before any tag, audit or stamp happens.
    shopify = FakeShopify(
        order=replace(_addressed(STATE_MISMATCH_ADDRESS, phone="+918888888888"), gid=OTHER_GID)
    )
    c = await _container(master_key, shopify)
    _seed_mapping(c, OTHER_GID)
    await c.ingest.record_pincode_check(OTHER_GID, "state_mismatch", datetime.now(UTC), None)
    await dispatch_button(c, _button(encode_review_payload(OTHER_GID)))
    assert shopify.add_tags_calls == []
    assert c.ingest.order_actions == []
    assert c.ingest._pincode[OTHER_GID].review_at is None  # type: ignore[attr-defined]
    assert sends.last_text == copy_for("not_found", "en")


async def test_review_add_tags_failure_audits_error_and_replies_fallback(
    master_key: str, sends: Sends
) -> None:
    shopify = FakeShopify(
        order=_addressed(STATE_MISMATCH_ADDRESS, tags=(PINCODE_MISMATCH_TAG,)),
        add_tags_raises=ShopifyGraphQLError(["boom"], ["X"]),
    )
    c = await _container(master_key, shopify)
    _seed_mapping(c)
    await c.ingest.record_pincode_check(GID, "state_mismatch", datetime.now(UTC), None)
    await dispatch_button(c, _button(REVIEW_PAYLOAD))
    assert sends.last_text == copy_for("error_fallback", "en")
    rows = _review_rows(c)
    assert len(rows) == 1 and rows[0]["result"] == "error"
    assert c.ingest._pincode[GID].review_at is None  # type: ignore[attr-defined]


async def test_malformed_review_payload_generic_reply_no_mutation(
    master_key: str, sends: Sends
) -> None:
    shopify = FakeShopify(order=_addressed(STATE_MISMATCH_ADDRESS))
    c = await _container(master_key, shopify)
    await dispatch_button(c, _button("order:pincode:review:notagid"))
    assert shopify.add_tags_calls == [] and shopify.get_calls == []
    assert sends.last_text == copy_for("error_fallback", "en")
    assert c.ingest.order_actions == []


# --- 'Address is Correct' with a hard flag ---


async def test_hard_state_mismatch_prompts_with_review_button_and_no_confirm_tag(
    master_key: str, sends: Sends
) -> None:
    shopify = FakeShopify(order=_addressed(STATE_MISMATCH_ADDRESS))
    c = await _container(master_key, shopify)
    await dispatch_button(c, _button(OK_PAYLOAD))
    assert shopify.add_tags_calls == []
    assert c.ingest.order_actions == []
    assert sends.texts == []
    assert len(sends.buttons) == 1
    _to, body, buttons = sends.buttons[0]
    assert body == copy_for("pincode_tap_prompt", "en").format(
        pincode="395001", place="Surat", state="Gujarat", city="Surat"
    )
    assert buttons == [(REVIEW_PAYLOAD, copy_for("pincode_review_title", "en"))]


async def test_hard_invalid_pincode_uses_invalid_prompt(master_key: str, sends: Sends) -> None:
    shopify = FakeShopify(order=_addressed(INVALID_ADDRESS))
    c = await _container(master_key, shopify)
    await dispatch_button(c, _button(OK_PAYLOAD))
    assert shopify.add_tags_calls == []
    assert len(sends.buttons) == 1
    _to, body, buttons = sends.buttons[0]
    assert body == copy_for("pincode_tap_prompt_invalid", "en").format(pincode="000000")
    assert buttons == [(REVIEW_PAYLOAD, copy_for("pincode_review_title", "en"))]


async def test_soft_city_mismatch_still_confirms(master_key: str, sends: Sends) -> None:
    shopify = FakeShopify(order=_addressed(SOFT_ADDRESS))
    c = await _container(master_key, shopify)
    await dispatch_button(c, _button(OK_PAYLOAD))
    # C1: a COD address-ok tap also implicitly confirms the order (adds the confirmed tag).
    assert shopify.add_tags_calls == [(GID, [ADDRESS_CONFIRMED_TAG]), (GID, ["confirmed"])]
    assert sends.buttons == []
    assert sends.last_text == copy_for("address_confirmed", "en").format(order_name=ORDER_NAME)
    rows = [r for r in c.ingest.order_actions if r["action"] == ADDRESS_CONFIRM_ACTION]
    assert len(rows) == 1 and rows[0]["result"] == "ok"


async def test_soft_unlisted_pincode_still_confirms(master_key: str, sends: Sends) -> None:
    shopify = FakeShopify(order=_addressed(UNLISTED_ADDRESS, tags=(PINCODE_UNLISTED_TAG,)))
    c = await _container(master_key, shopify)
    await dispatch_button(c, _button(OK_PAYLOAD))
    # C1: a COD address-ok tap also implicitly confirms the order (adds the confirmed tag).
    assert shopify.add_tags_calls == [(GID, [ADDRESS_CONFIRMED_TAG]), (GID, ["confirmed"])]
    assert sends.buttons == []
    assert sends.last_text == copy_for("address_confirmed", "en").format(order_name=ORDER_NAME)
    rows = [r for r in c.ingest.order_actions if r["action"] == ADDRESS_CONFIRM_ACTION]
    assert len(rows) == 1 and rows[0]["result"] == "ok"


async def test_passing_address_confirms_as_before(master_key: str, sends: Sends) -> None:
    shopify = FakeShopify(order=_with_address(_order()))
    c = await _container(master_key, shopify)
    await dispatch_button(c, _button(OK_PAYLOAD))
    # C1: a COD address-ok tap also implicitly confirms the order (adds the confirmed tag).
    assert shopify.add_tags_calls == [(GID, [ADDRESS_CONFIRMED_TAG]), (GID, ["confirmed"])]
    assert sends.last_text == copy_for("address_confirmed", "en").format(order_name=ORDER_NAME)


async def test_empty_directory_never_blocks_address_is_correct(
    master_key: str, sends: Sends
) -> None:
    shopify = FakeShopify(order=_addressed(INVALID_ADDRESS))
    c = await _container(master_key, shopify)
    await c.ingest.replace_pincode_directory([])
    await dispatch_button(c, _button(OK_PAYLOAD))
    # C1: a COD address-ok tap also implicitly confirms the order (adds the confirmed tag).
    assert shopify.add_tags_calls == [(GID, [ADDRESS_CONFIRMED_TAG]), (GID, ["confirmed"])]
    assert sends.buttons == []
    assert sends.last_text == copy_for("address_confirmed", "en").format(order_name=ORDER_NAME)


async def test_a_store_error_in_the_pincode_check_fails_open_on_address_is_correct(
    master_key: str, sends: Sends, caplog: pytest.LogCaptureFixture
) -> None:
    shopify = FakeShopify(order=_addressed(STATE_MISMATCH_ADDRESS))
    c = await _container(master_key, shopify)

    async def boom(pincode: str) -> list[object]:
        raise RuntimeError("relation pincode_directory does not exist")

    c.ingest.pincode_rows = boom  # type: ignore[method-assign]
    await dispatch_button(c, _button(OK_PAYLOAD))
    # C1: a COD address-ok tap also implicitly confirms the order (adds the confirmed tag).
    assert shopify.add_tags_calls == [(GID, [ADDRESS_CONFIRMED_TAG]), (GID, ["confirmed"])]
    assert sends.last_text == copy_for("address_confirmed", "en").format(order_name=ORDER_NAME)
    assert "RuntimeError" in caplog.text
    assert "does not exist" not in caplog.text


# --- F5: the idempotent re-tap still stamps the review (takes the order out of the warning flow)


async def test_review_retap_on_a_tagged_order_still_stamps_the_review(
    master_key: str, sends: Sends
) -> None:
    shopify = FakeShopify(
        order=_addressed(STATE_MISMATCH_ADDRESS, tags=(PINCODE_MISMATCH_TAG, PINCODE_REVIEW_TAG))
    )
    c = await _container(master_key, shopify)
    _seed_mapping(c)
    await c.ingest.record_pincode_check(GID, "state_mismatch", datetime.now(UTC), None)
    await dispatch_button(c, _button(REVIEW_PAYLOAD))
    assert shopify.add_tags_calls == []
    assert _review_rows(c) == []
    assert c.ingest._pincode[GID].review_at is not None  # type: ignore[attr-defined]
    assert sends.last_text == _done_text()


# --- F9: the review tap only mutates a live, undispatched, hard-flagged order


@pytest.mark.parametrize(
    "order_kw",
    [
        {"tags": ()},
        {"tags": ("vip",)},
        {"tags": (PINCODE_INVALID_TAG,), "fulfillment_status": "FULFILLED"},
        {"tags": (PINCODE_UNLISTED_TAG,)},  # a soft flag never gets the review flow
    ],
)
async def test_review_tap_without_a_standing_hard_flag_replies_done_without_mutating(
    master_key: str, sends: Sends, order_kw: dict[str, object]
) -> None:
    shopify = FakeShopify(order=_addressed(STATE_MISMATCH_ADDRESS, **order_kw))
    c = await _container(master_key, shopify)
    _seed_mapping(c)
    await c.ingest.record_pincode_check(GID, "state_mismatch", datetime.now(UTC), None)
    await dispatch_button(c, _button(REVIEW_PAYLOAD))
    assert shopify.add_tags_calls == []
    assert _review_rows(c) == []
    assert c.ingest._pincode[GID].review_at is None  # type: ignore[attr-defined]
    assert sends.last_text == _done_text()


async def test_review_tap_on_an_invalid_tagged_order_mutates(master_key: str, sends: Sends) -> None:
    shopify = FakeShopify(order=_addressed(INVALID_ADDRESS, tags=(PINCODE_INVALID_TAG,)))
    c = await _container(master_key, shopify)
    _seed_mapping(c)
    await c.ingest.record_pincode_check(GID, "invalid", datetime.now(UTC), None)
    await dispatch_button(c, _button(REVIEW_PAYLOAD))
    assert shopify.add_tags_calls == [(GID, [PINCODE_REVIEW_TAG])]
    assert c.ingest._pincode[GID].review_at is not None  # type: ignore[attr-defined]


# --- F7: the hard-flag prompt never prints "None"


async def test_missing_zip_uses_the_generic_prompt(master_key: str, sends: Sends) -> None:
    shopify = FakeShopify(order=_addressed(replace(ADDRESS, zip=None)))
    c = await _container(master_key, shopify)
    await dispatch_button(c, _button(OK_PAYLOAD))
    assert shopify.add_tags_calls == []
    _to, body, buttons = sends.buttons[0]
    assert body == copy_for("pincode_tap_prompt_generic", "en")
    assert "None" not in body
    assert buttons == [(REVIEW_PAYLOAD, copy_for("pincode_review_title", "en"))]


async def test_missing_city_on_a_state_mismatch_uses_the_generic_prompt(
    master_key: str, sends: Sends
) -> None:
    shopify = FakeShopify(order=_addressed(replace(STATE_MISMATCH_ADDRESS, city=None)))
    c = await _container(master_key, shopify)
    await dispatch_button(c, _button(OK_PAYLOAD))
    assert shopify.add_tags_calls == []
    _to, body, _buttons = sends.buttons[0]
    assert body == copy_for("pincode_tap_prompt_generic", "en")
    assert "None" not in body


async def test_blank_zip_uses_the_generic_prompt(master_key: str, sends: Sends) -> None:
    shopify = FakeShopify(order=_addressed(replace(ADDRESS, zip="  ")))
    c = await _container(master_key, shopify)
    await dispatch_button(c, _button(OK_PAYLOAD))
    _to, body, _buttons = sends.buttons[0]
    assert body == copy_for("pincode_tap_prompt_generic", "en")
