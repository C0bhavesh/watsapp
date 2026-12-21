from app.channels.copy import EMPTY_PARAM_PLACEHOLDER
from app.channels.v2_templates import V2_ADDRESS, address_params, build_payload
from app.shopify.models import ShippingAddress

ADDRESS = ShippingAddress(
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


def test_address_params_use_the_registered_variable_names() -> None:
    en, hi = address_params("Suman", "tavas3733", ADDRESS)
    assert en == {
        "customer_name": "Suman",
        "order_id": "tavas3733",
        "address_line": "12 Ring Road, Near Park",
        "city_name": "Surat",
        "state_name": "Gujarat",
        "pincode": "395007",
        "phone_number": "+919664290413",
    }
    assert hi == en
    assert hi is not en


def test_blank_values_become_the_placeholder_and_never_contain_newlines() -> None:
    sparse = ShippingAddress(
        None, None, "12 Ring\nRoad", None, "Surat", None, None, None, "IN", None
    )
    en, _ = address_params("", "tavas1", sparse)
    assert en["address_line"] == "12 Ring Road"
    assert en["state_name"] == EMPTY_PARAM_PLACEHOLDER
    assert en["pincode"] == EMPTY_PARAM_PLACEHOLDER
    assert en["customer_name"] == EMPTY_PARAM_PLACEHOLDER
    assert en["phone_number"] == EMPTY_PARAM_PLACEHOLDER


def test_newlines_in_every_free_text_field_are_collapsed() -> None:
    messy = ShippingAddress(
        None, None, "12\nRing", "Near\r\nPark", "Su\nrat", "Guj\narat", None, "395\n007", "IN", None
    )
    en, _ = address_params("Su\nman", "tavas1", messy)
    assert all("\n" not in value and "\r" not in value for value in en.values())


def test_payload_carries_the_address_ok_button() -> None:
    en, hi = address_params("Suman", "tavas1", ADDRESS)
    payload = build_payload(
        V2_ADDRESS, "hi", en, hi, buttons=["order:address:ok:gid://shopify/Order/1"]
    )
    assert payload["template"] == "v2_address"
    assert payload["language"] == "hi"
    assert payload["buttons"] == ["order:address:ok:gid://shopify/Order/1"]
    assert payload["body_params"] == hi
