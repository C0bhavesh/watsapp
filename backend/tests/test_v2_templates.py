from app.channels.v2_templates import (
    V2_COD,
    ItemFacts,
    OrderFacts,
    awb_for,
    build_payload,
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
