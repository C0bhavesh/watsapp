import pytest

from app.core.address_rules import (
    AddressChanges,
    address_line,
    format_address,
    merge_address,
    province_code_for,
    validate_address,
)
from app.shopify.models import ShippingAddress

CURRENT = ShippingAddress(
    first_name="Suman",
    last_name="Shah",
    address1="12 Ring Road",
    address2="Near Park",
    city="Surat",
    province="Gujarat",
    province_code="GJ",
    zip="395007",
    country_code="IN",
    phone="+919664290413",
)


def test_merge_replaces_only_changed_fields() -> None:
    merged = merge_address(CURRENT, AddressChanges(address1="45 Station Road"))
    assert merged.address1 == "45 Station Road"
    assert merged.address2 == "Near Park"
    assert merged.city == "Surat"
    assert merged.zip == "395007"
    assert merged.first_name == "Suman"
    assert merged.phone == "+919664290413"


def test_merge_strips_spaces_from_pincode() -> None:
    assert merge_address(CURRENT, AddressChanges(pincode="395 003")).zip == "395003"


def test_merge_state_updates_province_and_code() -> None:
    merged = merge_address(CURRENT, AddressChanges(state="Maharashtra"))
    assert merged.province == "Maharashtra"
    assert merged.province_code == "MH"


def test_merge_unknown_state_clears_the_code() -> None:
    merged = merge_address(CURRENT, AddressChanges(state="Atlantis"))
    assert merged.province == "Atlantis"
    assert merged.province_code is None
    assert "state" in validate_address(merged)


def test_merge_fills_missing_phone_from_default() -> None:
    bare = ShippingAddress(**{**CURRENT.__dict__, "phone": None})
    assert merge_address(bare, AddressChanges(), "+919664290413").phone == "+919664290413"


def test_merge_phone_change_wins_over_default() -> None:
    merged = merge_address(CURRENT, AddressChanges(phone="98765 43210"), "+919664290413")
    assert merged.phone == "98765 43210"


def test_valid_address_has_no_problems() -> None:
    assert validate_address(CURRENT) == ()


@pytest.mark.parametrize(
    ("changes", "problem"),
    [
        (AddressChanges(pincode="39500"), "pincode"),
        (AddressChanges(pincode="0395007"), "pincode"),
        (AddressChanges(pincode="ABCDEF"), "pincode"),
        (AddressChanges(pincode="039500"), "pincode"),
        (AddressChanges(pincode="3\u096f\u096b\u0966\u0966\u096d"), "pincode"),
        (AddressChanges(phone="91966429041"), "phone"),
        (AddressChanges(phone="+14155552671"), "phone"),
        (AddressChanges(phone="919" + "\u0966" * 9), "phone"),
        (AddressChanges(phone="12345"), "phone"),
        (AddressChanges(phone="5664290413"), "phone"),
    ],
)
def test_bad_values_are_flagged(changes: AddressChanges, problem: str) -> None:
    assert problem in validate_address(merge_address(CURRENT, changes))


def test_blank_required_fields_are_flagged_in_order() -> None:
    blank = ShippingAddress(**{**CURRENT.__dict__, "address1": " ", "city": None})
    assert validate_address(blank) == ("address1", "city")


def test_phone_without_country_code_is_accepted_when_it_is_a_valid_mobile() -> None:
    merged = merge_address(CURRENT, AddressChanges(phone="9876543210"))
    assert validate_address(merged) == ()


def test_province_code_lookup_is_case_and_space_insensitive() -> None:
    assert province_code_for("  gujarat ") == "GJ"
    assert province_code_for("Delhi") == "DL"
    assert province_code_for("") is None


def test_format_address_and_address_line() -> None:
    text = format_address(CURRENT)
    assert "12 Ring Road" in text
    assert "Surat, Gujarat - 395007" in text
    assert "Suman" not in text
    assert address_line(CURRENT) == "12 Ring Road, Near Park"
    assert address_line(ShippingAddress(**{**CURRENT.__dict__, "address2": None})) == (
        "12 Ring Road"
    )


def test_changes_is_empty() -> None:
    assert AddressChanges().is_empty()
    assert not AddressChanges(city="Surat").is_empty()


@pytest.mark.parametrize("phone", ["919664290413", "09664290413"])
def test_phone_variants_that_normalise_to_a_valid_mobile_are_accepted(phone: str) -> None:
    assert validate_address(merge_address(CURRENT, AddressChanges(phone=phone))) == ()


@pytest.mark.parametrize(
    ("state", "code"),
    [("गुजरात", "GJ"), ("महाराष्ट्र", "MH"), ("ગુજરાત", "GJ"), ("ઉત્તર પ્રદેશ", "UP")],
)
def test_devanagari_and_gujarati_state_names_map_to_a_province_code(state: str, code: str) -> None:
    merged = merge_address(CURRENT, AddressChanges(state=state))
    assert merged.province_code == code
    assert "state" not in validate_address(merged)
