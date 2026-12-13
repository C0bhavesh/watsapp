import pytest

from app.core.size_change import (
    SIZE_CHANGE_ACTION,
    SIZE_CHANGED_TAG,
    decide_size_change,
    decode_keep_payload,
    decode_size_payload,
    disposition_for,
    encode_keep_payload,
    encode_size_payload,
    live_lines,
    normalize_size,
    size_of_variant,
    variant_in_stock,
)
from app.shopify.models import LineItem, Money, Order, ProductVariantInfo

OLD = "gid://shopify/ProductVariant/1"


def _variant(
    vid: str, size: str, *, price: str = "1099.00", available: bool = True, option: str = "Size"
) -> ProductVariantInfo:
    return ProductVariantInfo(vid, size, price, ((option, size),), available)


def _line(**kw: object) -> LineItem:
    base = dict(
        title="Kurta",
        quantity=1,
        variant_title="M",
        price=Money("1099.00", "INR"),
        gid="gid://shopify/LineItem/10",
        variant_gid=OLD,
        product_gid="gid://shopify/Product/5",
    )
    base.update(kw)
    return LineItem(**base)  # type: ignore[arg-type]


def _order(**kw: object) -> Order:
    base = dict(
        gid="gid://shopify/Order/1",
        name="tavas6220",
        email=None,
        phone="+919999999999",
        shipping_phone=None,
        billing_phone=None,
        financial_status="PENDING",
        fulfillment_status="UNFULFILLED",
        cancelled_at=None,
        tags=(),
        payment_gateway_names=("Cash on Delivery",),
        total=Money("1099.00", "INR"),
        customer_locale=None,
        line_items=(_line(),),
    )
    base.update(kw)
    return Order(**base)  # type: ignore[arg-type]


VARIANTS = [
    _variant(OLD, "M"),
    _variant("gid://shopify/ProductVariant/2", "L"),
    _variant("gid://shopify/ProductVariant/3", "XL", available=False),
]


def _decide(
    order: Order | None = None,
    line: LineItem | None = None,
    size: str = "L",
    variants: list[ProductVariantInfo] | None = None,
    prior: bool = False,
):
    o = order or _order()
    return decide_size_change(o, line or o.line_items[0], size, variants or VARIANTS, prior)


def test_eligible_change_returns_the_target_variant() -> None:
    d = _decide()
    assert d.ok and d.reason == "ok" and d.old_size == "M"
    assert d.target is not None and d.target.gid == "gid://shopify/ProductVariant/2"


@pytest.mark.parametrize(
    "kwargs,reason",
    [
        ({"order": _order(cancelled_at="2026-12-10T00:00:00Z")}, "cancelled"),
        ({"order": _order(fulfillment_status="FULFILLED")}, "dispatched"),
        ({"order": _order(fulfillment_status="PARTIALLY_FULFILLED")}, "dispatched"),
        ({"order": _order(fulfillment_status="ON_HOLD")}, "dispatched"),
        ({"prior": True}, "already_changed"),
        ({"order": _order(tags=("Size-Changed",))}, "already_changed"),
        ({"line": _line(quantity=0)}, "line_unknown"),
        ({"line": _line(variant_gid=None)}, "line_unknown"),
        ({"size": "XXL"}, "size_unavailable"),
        ({"size": "m"}, "same_size"),
        ({"size": "xl"}, "size_unavailable"),  # the XL variant exists but is not availableForSale
        (
            {
                "variants": [
                    _variant(OLD, "M"),
                    _variant("gid://shopify/ProductVariant/2", "L", price="1199.00"),
                ]
            },
            "price_differs",
        ),
        ({"line": _line(price=None)}, "price_differs"),
        ({"variants": [_variant("gid://shopify/ProductVariant/9", "L")]}, "no_size_option"),
    ],
)
def test_decide_reasons(kwargs: dict, reason: str) -> None:
    assert _decide(**kwargs).reason == reason


def test_requested_size_is_matched_case_insensitively() -> None:
    assert _decide(size=" l ").ok


def test_requested_size_alias_matches_catalog_size() -> None:
    # The customer types "XXL"; the catalog variant is "2XL". normalize_size bridges them.
    variants = [_variant(OLD, "M"), _variant("gid://shopify/ProductVariant/2", "2XL")]
    assert _decide(variants=variants, size="XXL").ok


def test_option_name_in_other_scripts_and_single_option_fallback() -> None:
    hindi = [
        _variant(OLD, "M", option="साइज़"),
        _variant("gid://shopify/ProductVariant/2", "L", option="साइज़"),
    ]
    assert _decide(variants=hindi).ok
    odd = [
        _variant(OLD, "M", option="Fit"),
        _variant("gid://shopify/ProductVariant/2", "L", option="Fit"),
    ]
    assert _decide(variants=odd).ok  # exactly one option -> treated as the size


def test_two_unrelated_options_with_no_size_option_is_no_size_option() -> None:
    two = ProductVariantInfo(OLD, "x", "1099.00", (("Colour", "Red"), ("Fit", "Slim")), True)
    other = ProductVariantInfo(
        "gid://shopify/ProductVariant/2",
        "y",
        "1099.00",
        (("Colour", "Red"), ("Fit", "Loose")),
        True,
    )
    assert _decide(variants=[two, other], size="Loose").reason == "no_size_option"


def test_target_keeps_every_non_size_option_and_changes_only_the_size() -> None:
    # A two-colour catalog: a Black / L line asked for "M" must become Black / M, never Red / M.
    def v(vid: str, colour: str, size: str) -> ProductVariantInfo:
        return ProductVariantInfo(
            vid, f"{colour} / {size}", "1099.00", (("Color", colour), ("Size", size)), True
        )

    black_l = v(OLD, "Black", "L")
    black_m = v("gid://shopify/ProductVariant/2", "Black", "M")
    red_m = v("gid://shopify/ProductVariant/3", "Red", "M")
    red_l = v("gid://shopify/ProductVariant/4", "Red", "L")
    line = _line(variant_gid=OLD, variant_title="Black / L")
    order = _order(line_items=(line,))
    d = decide_size_change(order, line, "M", [black_l, red_m, red_l, black_m], prior_edit=False)
    assert d.ok and d.target is not None
    assert d.target.gid == black_m.gid


def test_matching_colour_missing_the_requested_size_is_unavailable() -> None:
    # Red / M exists, but the line is Black / L -> there is no Black / M, so it is unavailable.
    def v(vid: str, colour: str, size: str) -> ProductVariantInfo:
        return ProductVariantInfo(
            vid, f"{colour} / {size}", "1099.00", (("Color", colour), ("Size", size)), True
        )

    black_l = v(OLD, "Black", "L")
    red_m = v("gid://shopify/ProductVariant/3", "Red", "M")
    line = _line(variant_gid=OLD, variant_title="Black / L")
    order = _order(line_items=(line,))
    d = decide_size_change(order, line, "M", [black_l, red_m], prior_edit=False)
    assert d.reason == "size_unavailable"


@pytest.mark.parametrize(
    "variant,expected",
    [
        (_variant("v", "M", available=True), True),
        (_variant("v", "M", available=False), False),
    ],
)
def test_variant_in_stock_tracks_available_for_sale(
    variant: ProductVariantInfo, expected: bool
) -> None:
    assert variant_in_stock(variant) is expected


def test_size_of_variant_reads_the_raw_value() -> None:
    assert size_of_variant(_variant("v", "XL")) == "XL"
    two_options = ProductVariantInfo("v", "x", "1", (("A", "1"), ("B", "2")), True)
    assert size_of_variant(two_options) is None


def test_dispositions() -> None:
    assert disposition_for("ok") == "offer"
    assert disposition_for("dispatched") == "too_late"
    assert disposition_for("cancelled") == "cancelled"
    assert disposition_for("same_size") == "same_size"
    for r in (
        "already_changed",
        "line_unknown",
        "no_size_option",
        "size_unavailable",
        "price_differs",
    ):
        assert disposition_for(r) == "case"


def test_keep_payload_round_trips_and_rejects_foreign_ids() -> None:
    gid = "gid://shopify/Order/42"
    payload = encode_keep_payload(gid)
    assert payload == "order:size:keep:gid://shopify/Order/42"
    assert decode_keep_payload(payload) == gid
    # Not a Keep payload / malformed gid -> None.
    assert decode_keep_payload("order:size:confirm:x") is None
    assert decode_keep_payload("order:size:keep:not-a-gid") is None


def test_live_lines_skips_zero_quantity_lines_and_keeps_order() -> None:
    lines = (_line(title="A"), _line(title="B", quantity=0), _line(title="C"))
    assert [ln.title for ln in live_lines(_order(line_items=lines))] == ["A", "C"]


def test_live_lines_gates_on_current_quantity_not_original() -> None:
    # A line removed by a committed edit keeps quantity 1 but drops to currentQuantity 0: it must
    # not be offered/numbered again, so live_lines must exclude it.
    lines = (_line(title="kept"), _line(title="removed", quantity=1, current_quantity=0))
    assert [ln.title for ln in live_lines(_order(line_items=lines))] == ["kept"]


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("S", "S"),
        ("s", "S"),
        ("M", "M"),
        ("L", "L"),
        ("XL", "XL"),
        ("xl", "XL"),
        ("XS", "XS"),
        ("XXL", "2XL"),
        ("xxl", "2XL"),
        ("XXXL", "3XL"),
        ("XXXXL", "4XL"),
        ("XXS", "2XS"),
        ("XXXS", "3XS"),
        ("2XL", "2XL"),
        ("2xl", "2XL"),
        ("3XL", "3XL"),
        ("2XS", "2XS"),
        ("small", "S"),
        ("Medium", "M"),
        ("large", "L"),
        ("extra large", "XL"),
        ("extra small", "XS"),
        ("double extra large", "2XL"),
        ("triple extra large", "3XL"),
        ("X-L", "XL"),
        ("X L", "XL"),
        ("  M  ", "M"),
        ("32", "32"),
        ("free size", "free size"),
        ("Free Size", "free size"),
    ],
)
def test_normalize_size_table(raw: str, expected: str) -> None:
    assert normalize_size(raw) == expected


def test_payload_round_trip_and_rejections() -> None:
    p = encode_size_payload(
        "gid://shopify/Order/1",
        "gid://shopify/LineItem/10",
        "gid://shopify/ProductVariant/1",
        "gid://shopify/ProductVariant/2",
    )
    assert p == (
        "order:size:confirm:gid://shopify/Order/1|gid://shopify/LineItem/10|"
        "gid://shopify/ProductVariant/1|gid://shopify/ProductVariant/2"
    )
    assert len(p) <= 256
    got = decode_size_payload(p)
    assert got is not None
    assert (got.order_gid, got.line_gid, got.old_variant_gid, got.new_variant_gid) == (
        "gid://shopify/Order/1",
        "gid://shopify/LineItem/10",
        "gid://shopify/ProductVariant/1",
        "gid://shopify/ProductVariant/2",
    )
    assert decode_size_payload("order:size:confirm:gid://x|gid://y|gid://z") is None  # 3 parts
    assert decode_size_payload("order:size:confirm:nope|gid://y|gid://z|gid://w") is None  # not gid
    assert decode_size_payload("order:confirm:gid://x") is None  # wrong prefix
    with pytest.raises(ValueError):
        encode_size_payload("gid://o", "gid://l", "gid://v1", "gid://v2|x")
    with pytest.raises(ValueError):
        encode_size_payload("gid://" + "o" * 300, "gid://l", "gid://v1", "gid://v2")


def test_the_constants() -> None:
    assert SIZE_CHANGED_TAG == "size-changed"
    assert SIZE_CHANGE_ACTION == "size_change_requested"


def test_other_option_values_returns_non_size_options_in_original_case() -> None:
    from app.core.size_change import other_option_values

    v = ProductVariantInfo("v", "x", "1099.00", (("Color", "Black"), ("Size", "L")), True)
    assert other_option_values(v) == ("Black",)
    single = ProductVariantInfo("v", "L", "1099.00", (("Size", "L"),), True)
    assert other_option_values(single) == ()
