import pytest

from app.core.pincode_payloads import decode_review_payload, encode_review_payload

GID = "gid://shopify/Order/123"


def test_round_trip() -> None:
    assert decode_review_payload(encode_review_payload(GID)) == GID


def test_foreign_prefix_and_non_gid_return_none() -> None:
    assert decode_review_payload("order:address:ok:" + GID) is None
    assert decode_review_payload("order:pincode:review:123") is None


def test_over_256_raises() -> None:
    with pytest.raises(ValueError):
        encode_review_payload("gid://" + "x" * 256)
