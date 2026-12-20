import pytest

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


@pytest.mark.parametrize(
    "bad_date",
    [
        "20-12-2026",  # wrong format
        "tomorrow",  # free text
        "December 20th in the year 2026 for certain",  # oversize (> 32 chars)
        "{{1}}",  # injection attempt
    ],
)
def test_in_city_date_falls_back_unless_it_matches_the_scan_format(bad_date: str) -> None:
    en, hi = in_city_params("Suman B", "tavas1", "Surat", bad_date)
    assert en["delivery_date"] == "very soon"
    assert hi["delivery_date"] == "जल्द ही"


def test_in_city_date_entities_and_newlines_are_normalised_then_validated() -> None:
    en, _ = in_city_params("Suman B", "tavas1", "Surat", "Dec&nbsp;20, 2026")
    assert en["delivery_date"] == "Dec 20, 2026"
    en, _ = in_city_params("Suman B", "tavas1", "Surat", "Dec 20,\n2026")
    assert en["delivery_date"] == "Dec 20, 2026"


def test_in_city_city_is_capped_at_64_chars() -> None:
    en, _ = in_city_params("Suman B", "tavas1", "A" * 100, "Dec 20, 2026")
    assert len(en["city_name"]) == 64


def test_in_city_city_entity_and_newline_collapse_to_spaces() -> None:
    en, _ = in_city_params("Suman B", "tavas1", "Surat&nbsp;City", "Dec 20, 2026")
    assert en["city_name"] == "Surat City"
    en, _ = in_city_params("Suman B", "tavas1", "Surat\nGujarat", "Dec 20, 2026")
    assert en["city_name"] == "Surat Gujarat"


def test_in_city_odd_punctuation_is_normalised_to_title_cased_words() -> None:
    en, _ = in_city_params("Suman B", "tavas1", "pune <script>alert(1)</script>", None)
    assert en["city_name"] == "Pune Script Alert 1 Script"
    en, _ = in_city_params("Suman B", "tavas1", "Pune!!!", None)
    assert en["city_name"] == "Pune"


def test_in_city_clean_multiword_city_is_left_as_is() -> None:
    en, _ = in_city_params("Suman B", "tavas1", "New Delhi", None)
    assert en["city_name"] == "New Delhi"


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
