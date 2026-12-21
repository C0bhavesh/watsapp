import pytest

from app.core.address_gate import pincode_gate
from app.core.address_payloads import (
    decode_correct_payload,
    decode_update_payload,
    encode_correct_payload,
    encode_update_payload,
)
from app.shopify.models import ShippingAddress

GID = "gid://shopify/Order/123"


def test_correct_payload_round_trip() -> None:
    payload = encode_correct_payload(GID)
    assert payload == f"order:address:ok:{GID}"
    assert decode_correct_payload(payload) == GID


def test_update_payload_round_trip() -> None:
    payload = encode_update_payload(42, GID)
    assert payload == f"order:addr:update:42|{GID}"
    assert decode_update_payload(payload) == (42, GID)


@pytest.mark.parametrize(
    "payload",
    [
        "",
        "order:addr:update:",
        "order:addr:update:abc|gid://shopify/Order/1",
        "order:addr:update:-1|gid://shopify/Order/1",
        "order:addr:update:|gid://shopify/Order/1",
        "order:addr:update:5|notagid",
        "order:addr:update:5",
        "order:confirm:gid://shopify/Order/1",
        "order:addr:update:\u00b2|gid://shopify/Order/1",
        "order:addr:update:\u0663|gid://shopify/Order/1",
    ],
)
def test_malformed_update_payloads_decode_to_none(payload: str) -> None:
    assert decode_update_payload(payload) is None


@pytest.mark.parametrize(
    "payload",
    [
        "",
        "order:address:ok:",
        "order:address:ok:notagid",
        "order:confirm:" + GID,
        GID,
    ],
)
def test_malformed_correct_payloads_decode_to_none(payload: str) -> None:
    assert decode_correct_payload(payload) is None


def test_payload_at_exactly_256_chars_is_accepted_and_257_rejected() -> None:
    prefix = "order:address:ok:gid://shopify/Order/"
    ok = encode_correct_payload(GID.replace("123", "") + "9" * (256 - len(prefix)))
    assert len(ok) == 256
    with pytest.raises(ValueError):
        encode_correct_payload(GID.replace("123", "") + "9" * (257 - len(prefix)))

    uprefix = "order:addr:update:7|gid://shopify/Order/"
    ok_u = encode_update_payload(7, "gid://shopify/Order/" + "9" * (256 - len(uprefix)))
    assert len(ok_u) == 256
    assert decode_update_payload(ok_u) is not None
    with pytest.raises(ValueError):
        encode_update_payload(7, "gid://shopify/Order/" + "9" * (257 - len(uprefix)))


def test_overlong_payload_is_rejected() -> None:
    with pytest.raises(ValueError):
        encode_update_payload(1, "gid://shopify/Order/" + "9" * 300)
    with pytest.raises(ValueError):
        encode_correct_payload("gid://shopify/Order/" + "9" * 300)


async def test_pincode_gate_is_a_no_op_until_plan_4() -> None:
    address = ShippingAddress(None, None, "a", None, "c", "p", "GJ", "395007", "IN", None)
    assert await pincode_gate(object(), address) == ()  # type: ignore[arg-type]
