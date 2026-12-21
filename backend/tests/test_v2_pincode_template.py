from app.channels.copy import EMPTY_PARAM_PLACEHOLDER
from app.channels.v2_templates import V2_PINCODE_WARNING, build_payload, pincode_warning_params
from app.shopify.models import ShippingAddress

ADDRESS = ShippingAddress(
    first_name="Suman",
    last_name="Shah",
    address1="12 Ring Road",
    address2=None,
    city="Surat",
    province="Gujarat",
    province_code="GJ",
    zip="395007",
    country_code="IN",
    phone="+919664290413",
)


def test_pincode_warning_params_use_the_registered_variable_names() -> None:
    en, hi = pincode_warning_params("Suman", "tavas3733", ADDRESS)
    assert en == {
        "customer_name": "Suman",
        "order_id": "tavas3733",
        "pincode": "395007",
        "city_name": "Surat",
    }
    assert hi == en
    assert hi is not en


def test_blank_values_become_the_placeholder() -> None:
    sparse = ShippingAddress(None, None, None, None, None, None, None, None, "IN", None)
    en, _ = pincode_warning_params("", "tavas1", sparse)
    assert en["customer_name"] == EMPTY_PARAM_PLACEHOLDER
    assert en["pincode"] == EMPTY_PARAM_PLACEHOLDER
    assert en["city_name"] == EMPTY_PARAM_PLACEHOLDER


def test_payload_carries_the_review_button() -> None:
    en, hi = pincode_warning_params("Suman", "tavas1", ADDRESS)
    payload = build_payload(
        V2_PINCODE_WARNING, "hi", en, hi, buttons=["order:pincode:review:gid://shopify/Order/1"]
    )
    assert payload["template"] == "v2_pincode_warning"
    assert payload["body_params"] == hi
