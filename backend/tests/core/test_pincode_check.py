from dataclasses import replace

import pytest

from app.core.pincode_check import (
    PINCODE_HARD_TAGS,
    PINCODE_INVALID_TAG,
    PINCODE_MISMATCH_TAG,
    PINCODE_TAGS,
    PINCODE_UNLISTED_TAG,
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


# --- unlisted: a well-formed pincode absent from the directory (deviation #13) ---
# 600079 (Sowcarpet, Chennai) is real but missing from every public source.

CHENNAI = _addr(city="Chennai", province="Tamil Nadu", province_code="TN", zip="600079")


def test_absent_pincode_whose_prefix_belongs_to_the_state_is_soft_unlisted() -> None:
    result = check_pincode(CHENNAI, [], [], prefix_states=frozenset({"TN"}))
    assert (result.status, result.expected_state, result.expected_place) == (
        "unlisted",
        None,
        None,
    )
    assert not is_hard(result.status)


def test_absent_pincode_whose_prefix_is_another_states_stays_invalid() -> None:
    gujarat = _addr(zip="600079")  # a 6xxxxx pincode on a Gujarat address
    assert check_pincode(gujarat, [], [], prefix_states=frozenset({"TN"})).status == "invalid"


def test_absent_pincode_whose_prefix_no_pincode_uses_stays_invalid() -> None:
    assert check_pincode(CHENNAI, [], [], prefix_states=frozenset()).status == "invalid"


def test_prefix_shared_by_several_states_counts_if_one_is_the_customers() -> None:
    states = frozenset({"KA", "TN"})
    assert check_pincode(CHENNAI, [], [], prefix_states=states).status == "unlisted"


def test_absent_pincode_without_prefix_evidence_stays_invalid() -> None:
    assert check_pincode(CHENNAI, [], []).status == "invalid"


def test_absent_pincode_with_unmappable_state_stays_invalid() -> None:
    nowhere = replace(CHENNAI, province="Atlantis", province_code=None)
    assert check_pincode(nowhere, [], [], prefix_states=frozenset({"TN"})).status == "invalid"


def test_absent_pincode_state_taken_from_name_when_code_missing() -> None:
    by_name = replace(CHENNAI, province_code=None)
    assert check_pincode(by_name, [], [], prefix_states=frozenset({"TN"})).status == "unlisted"


@pytest.mark.parametrize("zip_", ["", "60007", "060079", "६००७९०"])
def test_malformed_pincode_stays_invalid_even_with_prefix_evidence(zip_: str) -> None:
    result = check_pincode(replace(CHENNAI, zip=zip_), [], [], prefix_states=frozenset({"TN"}))
    assert result.status == "invalid"


@pytest.mark.parametrize("code", ["DN", "DD", "DH"])
@pytest.mark.parametrize("directory_code", ["DN", "DD", "DH"])
def test_merged_union_territory_codes_match_the_prefix_states(
    code: str, directory_code: str
) -> None:
    silvassa = _addr(city="Silvassa", province_code=code, zip="396299")
    result = check_pincode(silvassa, [], [], prefix_states=frozenset({directory_code}))
    assert result.status == "unlisted"


def test_prefix_evidence_is_ignored_when_the_pincode_is_found() -> None:
    result = check_pincode(_addr(province_code="MH"), SURAT, [], prefix_states=frozenset({"MH"}))
    assert result.status == "state_mismatch"


def test_unlisted_tag() -> None:
    assert tags_for("unlisted") == (PINCODE_UNLISTED_TAG,)
    assert PINCODE_UNLISTED_TAG == "pincode-unlisted"
    assert PINCODE_UNLISTED_TAG in PINCODE_TAGS
    assert PINCODE_UNLISTED_TAG not in PINCODE_HARD_TAGS
    assert set(PINCODE_HARD_TAGS) == {PINCODE_INVALID_TAG, PINCODE_MISMATCH_TAG}
