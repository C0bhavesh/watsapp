from dataclasses import replace

import pytest

from app.core.pincode_check import (
    PINCODE_INVALID_TAG,
    PINCODE_MISMATCH_TAG,
    PincodeRow,
    accepted_names,
    check_pincode,
    is_hard,
    is_valid_pincode,
    name_key,
    tags_for,
)
from app.shopify.models import ShippingAddress

SURAT = [
    PincodeRow("395007", "Adajan S.O", "Surat", "GJ", "Gujarat"),
    PincodeRow("395007", "Pal H.O", "Surat", "GJ", "Gujarat"),
]


def _addr(**kw: object) -> ShippingAddress:
    base = ShippingAddress(
        "Suman",
        "Shah",
        "12 Ring Road",
        None,
        "Surat",
        "Gujarat",
        "GJ",
        "395007",
        "IN",
        "+919664290413",
    )
    return replace(base, **kw)  # type: ignore[arg-type]


def test_ok_when_pincode_state_and_city_agree() -> None:
    assert check_pincode(_addr(), SURAT, []).status == "ok"


def test_city_can_be_a_post_office_name() -> None:
    assert check_pincode(_addr(city="Adajan"), SURAT, []).status == "ok"


def test_office_suffix_noise_is_stripped() -> None:
    assert name_key("Pal H.O") == "pal"
    assert name_key("Surat City") == "surat"
    assert name_key("Bangalore Urban") == "bengaluru"


@pytest.mark.parametrize("zip_", ["", "39500", "3950070", "095007", "39500a", "३९५००७"])
def test_malformed_pincode_is_invalid(zip_: str) -> None:
    assert check_pincode(_addr(zip=zip_), SURAT, []).status == "invalid"


def test_unknown_pincode_is_invalid() -> None:
    assert check_pincode(_addr(), [], []).status == "invalid"


def test_wrong_state_is_state_mismatch_with_expected_values() -> None:
    result = check_pincode(_addr(province="Maharashtra", province_code="MH"), SURAT, [])
    assert (result.status, result.expected_state, result.expected_place) == (
        "state_mismatch",
        "Gujarat",
        "Surat",
    )


def test_state_taken_from_name_when_code_missing() -> None:
    assert check_pincode(_addr(province_code=None, province="Gujarat"), SURAT, []).status == "ok"


def test_unmappable_state_does_not_hard_flag() -> None:
    assert check_pincode(_addr(province_code=None, province="Atlantis"), SURAT, []).status == "ok"


def test_wrong_city_is_soft_city_mismatch() -> None:
    result = check_pincode(_addr(city="Ahmedabad"), SURAT, [])
    assert result.status == "city_mismatch"
    assert not is_hard(result.status)


def test_alias_makes_a_city_pass() -> None:
    assert (
        check_pincode(_addr(city="Sunrise Residency"), SURAT, ["Sunrise Residency"]).status == "ok"
    )


def test_blank_city_is_city_mismatch() -> None:
    assert check_pincode(_addr(city=""), SURAT, []).status == "city_mismatch"


def test_hard_and_tags() -> None:
    assert is_hard("invalid") and is_hard("state_mismatch")
    assert not is_hard("city_mismatch") and not is_hard("ok")
    assert tags_for("invalid") == (PINCODE_INVALID_TAG,)
    assert tags_for("state_mismatch") == (PINCODE_MISMATCH_TAG,)
    assert tags_for("city_mismatch") == (PINCODE_MISMATCH_TAG,)
    assert tags_for("ok") == ()


def test_accepted_names_include_district_offices_and_aliases() -> None:
    assert accepted_names(SURAT, ["Sunrise"]) == frozenset({"surat", "adajan", "pal", "sunrise"})


def test_is_valid_pincode_is_ascii_only() -> None:
    assert is_valid_pincode("395007") and not is_valid_pincode("०९५००७")


DNHDD = [PincodeRow("396210", "Silvassa S.O", "Silvassa", "DN", "Dadra And Nagar Haveli")]


@pytest.mark.parametrize("code", ["DN", "DD", "DH"])
def test_merged_union_territory_codes_are_one_state(code: str) -> None:
    result = check_pincode(_addr(city="Silvassa", province_code=code), DNHDD, [])
    assert result.status == "ok"


def test_other_state_against_merged_union_territory_is_still_state_mismatch() -> None:
    result = check_pincode(_addr(city="Silvassa", province_code="MH"), DNHDD, [])
    assert result.status == "state_mismatch"
