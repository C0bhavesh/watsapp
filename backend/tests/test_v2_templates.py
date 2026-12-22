import pytest

from app.channels.v2_templates import (
    V2_COD,
    ItemFacts,
    OrderFacts,
    awb_for,
    build_payload,
    format_amount,
    new_order_params,
    out_for_delivery_params,
    payment_line,
    product_label,
)

ITEM = ItemFacts(title="Cherry Peplum Set", color="Red", size="XL", quantity=1)


def test_product_label_single_and_multi() -> None:
    two_more = (ITEM, ItemFacts("Dupatta", None, None, 2), ItemFacts("Kurta", "Blue", "M", 1))
    assert product_label((ITEM,), "en") == "Cherry Peplum Set"
    assert product_label(two_more, "en") == "Cherry Peplum Set (+2 more items)"
    assert product_label(two_more, "hi") == "Cherry Peplum Set (+2 और आइटम)"


def test_payment_line_cod_and_prepaid() -> None:
    assert payment_line(True, "1790.00", "en") == "Please keep ₹1,790 cash ready (Cash on Delivery)"
    assert payment_line(True, "1790.00", "hi") == "कृपया ₹1,790 कैश तैयार रखें (कैश ऑन डिलीवरी)"
    assert payment_line(False, "1790.00", "en") == "Already paid, nothing to pay at delivery"
    assert payment_line(False, "1790.00", "hi") == "पेमेंट हो चुका है, डिलीवरी पर कुछ नहीं देना है"


def test_payment_line_cod_zero_outstanding_reads_as_already_paid() -> None:
    # A COD order fully paid in advance (₹0 still due) must not say "keep ₹0 cash ready" -- it gets
    # the same already-paid line a prepaid order shows (owner decision 2026-12-22).
    assert payment_line(True, "0", "en") == "Already paid, nothing to pay at delivery"
    assert payment_line(True, "0.00", "en") == "Already paid, nothing to pay at delivery"
    assert payment_line(True, "0.00", "hi") == "पेमेंट हो चुका है, डिलीवरी पर कुछ नहीं देना है"


def test_out_for_delivery_params_cod_zero_outstanding_is_already_paid() -> None:
    en, hi = out_for_delivery_params("Priya", "tavas1", True, "0.00")
    assert en["payment_line"] == "Already paid, nothing to pay at delivery"
    assert hi["payment_line"] == "पेमेंट हो चुका है, डिलीवरी पर कुछ नहीं देना है"


def test_out_for_delivery_params_cod_non_zero_outstanding_unchanged() -> None:
    en, _ = out_for_delivery_params("Priya", "tavas1", True, "950.00")
    assert en["payment_line"] == "Please keep ₹950 cash ready (Cash on Delivery)"


def test_new_order_params_quantity_is_total_and_missing_fields_are_dash() -> None:
    facts = OrderFacts(
        "Priya", "#TAVAS4012", True, "1790.00", (ITEM, ItemFacts("Dupatta", None, None, 2))
    )
    en, hi = new_order_params(facts)
    assert en == {
        "customer_name": "Priya",
        "order_id": "#TAVAS4012",
        "product_name": "Cherry Peplum Set (+1 more items)",
        "product_color": "Red",
        "product_size": "XL",
        "total_quantity": "3",
        "order_amount": "1,790",
    }
    assert hi["product_name"] == "Cherry Peplum Set (+1 और आइटम)"


def test_amount_indian_grouping_keeps_paise() -> None:
    facts = OrderFacts("P", "#1", False, "125000.50", (ITEM,))
    en, _ = new_order_params(facts)
    assert en["order_amount"] == "1,25,000.50"


def test_missing_color_size_become_dash() -> None:
    facts = OrderFacts("P", "#1", False, "10", (ItemFacts("Kurta", None, None, 1),))
    en, _ = new_order_params(facts)
    assert en["product_color"] == "-" and en["product_size"] == "-"


def test_build_payload_shapes_cod() -> None:
    en, hi = new_order_params(OrderFacts("Priya", "#1", True, "999", (ITEM,)))
    payload = build_payload(
        V2_COD,
        "hi",
        en,
        hi,
        image_url="https://cdn/x.jpg",
        fallback_image_url="https://cdn/logo.png",
        buttons=("order:confirm:gid://shopify/Order/1",),
    )
    assert payload["template"] == "v2_cod" and payload["language"] == "hi"
    assert payload["body_params"] == hi and payload["body_params_hi"] == hi
    assert payload["buttons"] == ["order:confirm:gid://shopify/Order/1"]
    assert payload["image_url"] == "https://cdn/x.jpg"
    assert payload["fallback_image_url"] == "https://cdn/logo.png"


def test_build_payload_fallback_becomes_image_and_optionals_omitted() -> None:
    en, hi = new_order_params(OrderFacts("Priya", "#1", True, "999", (ITEM,)))
    payload = build_payload(V2_COD, "en", en, hi, fallback_image_url="https://cdn/logo.png")
    assert payload["image_url"] == "https://cdn/logo.png"
    assert payload["fallback_image_url"] == "https://cdn/logo.png"
    assert payload["body_params"] == en
    bare = build_payload(V2_COD, "en", en, hi, url_suffix="AWB1")
    assert bare["url_suffix"] == "AWB1"
    assert "image_url" not in bare and "buttons" not in bare
    assert "fallback_image_url" not in bare


def test_values_are_single_line_and_never_empty() -> None:
    en, _ = out_for_delivery_params("  Priya \n Shah ", "", True, "500")
    assert en["customer_name"] == "Priya Shah" and en["order_id"] == "-"


def test_awb_for() -> None:
    assert awb_for("ABC123", None) == "ABC123"
    assert awb_for(None, "https://track.example.com/t/XYZ789/") == "XYZ789"
    assert awb_for(None, None) is None


def test_awb_for_malformed_url_is_none() -> None:
    assert awb_for(None, "https://[x") is None


@pytest.mark.parametrize(
    ("number", "url"),
    [
        ("AB C123", None),  # whitespace inside
        ("AWB/../x", None),
        ("A" * 65, None),
        ("AWB?x=1", None),
        (None, "https://track.example.com/t/AWB%20X/"),
        (None, "https://track.example.com/t/AWB+1"),
        (None, "https://track.example.com/t/" + "B" * 65),
    ],
)
def test_awb_for_rejects_a_suffix_that_is_not_a_plain_awb(
    number: str | None, url: str | None
) -> None:
    assert awb_for(number, url) is None


def test_awb_for_accepts_letters_digits_and_dashes_up_to_64() -> None:
    assert awb_for("AWB-0099-xy", None) == "AWB-0099-xy"
    assert awb_for("A" * 64, None) == "A" * 64
    assert awb_for(None, "https://track.example.com/t/XY-789") == "XY-789"


@pytest.mark.parametrize(
    "amount", ["10000000.01", "-10000000.01", "99999999999", "1e999999999", "NaN", "Infinity"]
)
def test_format_amount_rejects_absurd_amounts(amount: str) -> None:
    with pytest.raises(ValueError):
        format_amount(amount)


def test_format_amount_keeps_the_ceiling_and_unparseable_text() -> None:
    assert format_amount("10000000") == "1,00,00,000"
    assert format_amount("") == "-"
