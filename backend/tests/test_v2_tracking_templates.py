from app.channels.v2_templates import V2_IN_CITY, V2_RTO, build_payload, in_city_params, rto_params
from app.core.rto_reason import rto_reason


def test_template_names() -> None:
    assert (V2_IN_CITY, V2_RTO) == ("v2_in_city", "v2_rto")


def test_in_city_params_with_a_date() -> None:
    en, hi = in_city_params("Suman B", "tavas1", "Surat", "Dec 20, 2026")
    assert en == {
        "customer_name": "Suman B",
        "order_id": "tavas1",
        "city_name": "Surat",
        "delivery_date": "Dec 20, 2026",
    }
    assert hi == en


def test_in_city_params_fall_back_to_very_soon() -> None:
    en, hi = in_city_params("Suman B", "tavas1", "Surat", None)
    assert en["delivery_date"] == "very soon"
    assert hi["delivery_date"] == "जल्द ही"
    en, hi = in_city_params("Suman B", "tavas1", "Surat", "  ")
    assert en["delivery_date"] == "very soon"


def test_rto_params_carry_both_languages() -> None:
    en, hi = rto_params("Suman B", "tavas1", rto_reason("customer refused"))
    assert en == {
        "customer_name": "Suman B",
        "order_id": "tavas1",
        "rto_reason": "the delivery was refused",
    }
    assert hi["rto_reason"] == "डिलीवरी लेने से मना कर दिया गया"


def test_rto_payload_has_no_button_and_picks_the_customer_language() -> None:
    en, hi = rto_params("Suman B", "tavas1", rto_reason(None))
    payload = build_payload(V2_RTO, "hi", en, hi)
    assert payload["body_params"]["rto_reason"] == "कूरियर डिलीवरी पूरी नहीं कर सका"  # type: ignore[index]
    assert "url_suffix" not in payload and "buttons" not in payload


def test_in_city_payload_carries_the_awb_suffix() -> None:
    en, hi = in_city_params("Suman B", "tavas1", "Surat", None)
    payload = build_payload(V2_IN_CITY, "en", en, hi, url_suffix="AWB123")
    assert payload["url_suffix"] == "AWB123"
    assert payload["template"] == "v2_in_city"
