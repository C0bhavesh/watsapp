from app.admin.template_catalog import (
    V2_TEMPLATE_CATALOG,
    build_template_params,
    choose_fulfillment,
)
from app.channels.v2_templates import (
    V2_COD,
    V2_DELAYED,
    V2_DELIVERED,
    V2_DISPATCHED,
    V2_IN_CITY,
    V2_OUT_FOR_DELIVERY,
    V2_PREPAID,
    V2_RTO,
)
from app.shopify.models import Customer, Fulfillment, LineItem, Money, Order


def _order(**overrides: object) -> Order:
    defaults: dict[str, object] = dict(
        gid="gid://shopify/Order/1",
        name="tavas4142",
        email=None,
        phone=None,
        shipping_phone="+919664290413",
        billing_phone=None,
        financial_status="pending",
        fulfillment_status=None,
        cancelled_at=None,
        tags=(),
        payment_gateway_names=("Cash on Delivery (COD)",),
        total=Money(amount="999.00", currency="INR"),
        customer_locale="en",
        line_items=(
            LineItem(
                title="Black Premium Cotton Co-Ord Set",
                quantity=2,
                variant_title="Black / XL",
                price=Money(amount="899.00", currency="INR"),
            ),
        ),
        customer=Customer(
            gid="gid://shopify/Customer/1",
            first_name="Asha",
            last_name="Rao",
            email=None,
            phone=None,
            address_line1=None,
            address_line2=None,
            city="Pune",
            state=None,
            postal_code=None,
            country=None,
        ),
        fulfillments=(),
    )
    defaults.update(overrides)
    return Order(**defaults)  # type: ignore[arg-type]


def _fulfillment(**overrides: object) -> Fulfillment:
    defaults: dict[str, object] = dict(
        gid="gid://shopify/Fulfillment/1",
        status="success",
        tracking_company="Delhivery",
        tracking_number="AWB123",
        tracking_url="https://track.example/AWB123",
    )
    defaults.update(overrides)
    return Fulfillment(**defaults)  # type: ignore[arg-type]


def test_catalog_has_exactly_the_eight_v2_templates() -> None:
    assert set(V2_TEMPLATE_CATALOG) == {
        V2_COD,
        V2_PREPAID,
        V2_DISPATCHED,
        V2_OUT_FOR_DELIVERY,
        V2_DELIVERED,
        V2_DELAYED,
        V2_IN_CITY,
        V2_RTO,
    }


def test_no_v1_template_keys_remain() -> None:
    for old in ("cod_confirmation", "prepaid_order", "order_shipped", "order_delivered"):
        assert old not in V2_TEMPLATE_CATALOG


def test_only_v2_cod_carries_the_confirm_button() -> None:
    assert V2_TEMPLATE_CATALOG[V2_COD].has_confirm_button is True
    for key, tmpl in V2_TEMPLATE_CATALOG.items():
        if key != V2_COD:
            assert tmpl.has_confirm_button is False


def test_image_header_flags_match_the_automatic_sends() -> None:
    with_image = {V2_COD, V2_PREPAID, V2_OUT_FOR_DELIVERY, V2_DELIVERED}
    for key, tmpl in V2_TEMPLATE_CATALOG.items():
        assert tmpl.has_image_header is (key in with_image)


def test_url_button_flags_match_the_automatic_sends() -> None:
    with_url = {V2_DISPATCHED, V2_OUT_FOR_DELIVERY, V2_DELAYED, V2_IN_CITY}
    for key, tmpl in V2_TEMPLATE_CATALOG.items():
        assert tmpl.has_url_button is (key in with_url)


# The server-pinned (read-only) body params: order identity + the money fields. Every OTHER field
# is admin-editable text.
_SERVER_PINNED = {"order_id", "order_amount", "payment_line"}


def test_only_identity_and_money_fields_are_read_only() -> None:
    for tmpl in V2_TEMPLATE_CATALOG.values():
        order_id = next(f for f in tmpl.fields if f.key == "order_id")
        assert order_id.read_only is True
        for field in tmpl.fields:
            assert field.read_only is (field.key in _SERVER_PINNED)


def test_money_fields_are_read_only() -> None:
    cod = next(f for f in V2_TEMPLATE_CATALOG[V2_COD].fields if f.key == "order_amount")
    prepaid = next(f for f in V2_TEMPLATE_CATALOG[V2_PREPAID].fields if f.key == "order_amount")
    ofd_fields = V2_TEMPLATE_CATALOG[V2_OUT_FOR_DELIVERY].fields
    ofd = next(f for f in ofd_fields if f.key == "payment_line")
    assert cod.read_only is True
    assert prepaid.read_only is True
    assert ofd.read_only is True


def test_fields_match_the_builder_param_names() -> None:
    expected = {
        V2_COD: {
            "customer_name",
            "order_id",
            "product_name",
            "product_color",
            "product_size",
            "total_quantity",
            "order_amount",
        },
        V2_PREPAID: {
            "customer_name",
            "order_id",
            "product_name",
            "product_color",
            "product_size",
            "total_quantity",
            "order_amount",
        },
        V2_DISPATCHED: {"customer_name", "order_id", "courier_name"},
        V2_DELAYED: {"customer_name", "order_id", "courier_name"},
        V2_OUT_FOR_DELIVERY: {"customer_name", "order_id", "payment_line"},
        V2_DELIVERED: {
            "customer_name",
            "order_id",
            "product_name",
            "product_color",
            "product_size",
            "total_quantity",
        },
        V2_IN_CITY: {"customer_name", "order_id", "city_name", "delivery_date"},
        V2_RTO: {"customer_name", "order_id", "rto_reason"},
    }
    for key, tmpl in V2_TEMPLATE_CATALOG.items():
        assert {f.key for f in tmpl.fields} == expected[key]


def test_build_v2_cod_params_derive_from_the_order() -> None:
    en, hi = build_template_params(V2_COD, _order())
    assert en["customer_name"] == "Asha Rao"
    assert en["order_id"] == "tavas4142"
    assert en["product_name"] == "Black Premium Cotton Co-Ord Set"
    assert en["product_color"] == "Black"
    assert en["product_size"] == "XL"
    assert en["total_quantity"] == "2"
    assert en["order_amount"] == "999"


def test_build_in_city_params_localise_the_delivery_date() -> None:
    order = _order(fulfillments=(_fulfillment(),))
    en, hi = build_template_params(V2_IN_CITY, order)
    assert en["city_name"] == "Pune"
    assert en["delivery_date"] == "very soon"
    assert hi["delivery_date"] == "जल्द ही"


def test_build_dispatched_params_carry_the_courier() -> None:
    order = _order(fulfillments=(_fulfillment(tracking_company="BlueDart"),))
    en, _ = build_template_params(V2_DISPATCHED, order)
    assert en["courier_name"] == "BlueDart"


def test_build_rto_params_map_the_last_scan_reason() -> None:
    # The reason comes from the fulfillment's cached last scan text.
    order = _order(fulfillments=(_fulfillment(),))
    en, hi = build_template_params(V2_RTO, order)
    # No scan text stored -> the generic reason, localised.
    assert en["rto_reason"] == "the courier could not complete the delivery"
    assert hi["rto_reason"] == "कूरियर डिलीवरी पूरी नहीं कर सका"


def test_applies_v2_cod_only_for_cod_non_cancelled() -> None:
    assert V2_TEMPLATE_CATALOG[V2_COD].applies(_order()) is True
    assert (
        V2_TEMPLATE_CATALOG[V2_COD].applies(
            _order(payment_gateway_names=("Razorpay",))
        )
        is False
    )
    assert (
        V2_TEMPLATE_CATALOG[V2_COD].applies(_order(cancelled_at="2026-12-01T00:00:00Z"))
        is False
    )


def test_applies_v2_prepaid_only_for_non_cod_non_cancelled() -> None:
    prepaid = _order(payment_gateway_names=("Razorpay",))
    assert V2_TEMPLATE_CATALOG[V2_PREPAID].applies(prepaid) is True
    assert V2_TEMPLATE_CATALOG[V2_PREPAID].applies(_order()) is False  # COD order
    assert (
        V2_TEMPLATE_CATALOG[V2_PREPAID].applies(
            _order(payment_gateway_names=("Razorpay",), cancelled_at="2026-12-01T00:00:00Z")
        )
        is False
    )


def test_applies_url_button_templates_need_an_awb() -> None:
    no_awb = _order(fulfillments=(_fulfillment(tracking_number=None, tracking_url=None),))
    with_awb = _order(fulfillments=(_fulfillment(),))
    for key in (V2_DISPATCHED, V2_OUT_FOR_DELIVERY, V2_DELAYED, V2_IN_CITY):
        assert V2_TEMPLATE_CATALOG[key].applies(no_awb) is False
        assert V2_TEMPLATE_CATALOG[key].applies(with_awb) is True


def test_applies_delivered_needs_a_fulfillment_but_no_awb() -> None:
    assert V2_TEMPLATE_CATALOG[V2_DELIVERED].applies(_order()) is False
    no_awb = _order(fulfillments=(_fulfillment(tracking_number=None, tracking_url=None),))
    assert V2_TEMPLATE_CATALOG[V2_DELIVERED].applies(no_awb) is True


def test_applies_rto_only_when_shipment_status_is_rto() -> None:
    not_rto = _order(fulfillments=(_fulfillment(),))
    rto = _order(fulfillments=(_fulfillment(shipment_status="rto"),))
    assert V2_TEMPLATE_CATALOG[V2_RTO].applies(not_rto) is False
    assert V2_TEMPLATE_CATALOG[V2_RTO].applies(rto) is True


def test_applies_cancelled_order_offers_no_fulfillment_templates() -> None:
    cancelled = _order(
        cancelled_at="2026-12-01T00:00:00Z",
        fulfillments=(_fulfillment(shipment_status="rto"),),
    )
    for key in (
        V2_DISPATCHED,
        V2_OUT_FOR_DELIVERY,
        V2_DELIVERED,
        V2_DELAYED,
        V2_IN_CITY,
        V2_RTO,
    ):
        assert V2_TEMPLATE_CATALOG[key].applies(cancelled) is False


# --- Item 4: do not offer templates the automatic stale rules would never send ---


def test_url_button_templates_not_offered_for_a_terminal_parcel() -> None:
    for status in ("delivered", "rto", "failure", "cancelled", "undelivered"):
        order = _order(fulfillments=(_fulfillment(shipment_status=status),))
        for key in (V2_DISPATCHED, V2_OUT_FOR_DELIVERY, V2_DELAYED, V2_IN_CITY):
            assert V2_TEMPLATE_CATALOG[key].applies(order) is False, (key, status)


def test_delivered_not_offered_for_a_returned_or_failed_parcel() -> None:
    for status in ("rto", "failure", "cancelled", "undelivered"):
        order = _order(fulfillments=(_fulfillment(shipment_status=status),))
        assert V2_TEMPLATE_CATALOG[V2_DELIVERED].applies(order) is False, status
    # A genuinely delivered parcel (or a not-yet-terminal one) still offers v2_delivered.
    assert V2_TEMPLATE_CATALOG[V2_DELIVERED].applies(
        _order(fulfillments=(_fulfillment(shipment_status="delivered"),))
    ) is True


# --- Item 3: deterministic fulfillment choice on a split-shipment order ---


def test_choose_fulfillment_picks_newest_matching_url_parcel() -> None:
    old = _fulfillment(gid="gid://shopify/Fulfillment/1", tracking_number="AWBOLD")
    new = _fulfillment(gid="gid://shopify/Fulfillment/2", tracking_number="AWBNEW")
    # Fulfillments arrive created_at ASC (store-ordered); [-1] is the newest.
    order = _order(fulfillments=(old, new))
    chosen = choose_fulfillment(V2_DISPATCHED, order)
    assert chosen is not None and chosen.tracking_number == "AWBNEW"
    en, _ = build_template_params(V2_DISPATCHED, order)
    # body params and AWB come from the SAME chosen parcel (here both carry Delhivery).
    assert en["courier_name"] == "Delhivery"


def test_choose_fulfillment_skips_a_parcel_without_an_awb() -> None:
    delivered_no_awb = _fulfillment(
        gid="gid://shopify/Fulfillment/1", tracking_number=None, tracking_url=None
    )
    in_transit_awb = _fulfillment(gid="gid://shopify/Fulfillment/2", tracking_number="AWBLIVE")
    order = _order(fulfillments=(delivered_no_awb, in_transit_awb))
    chosen = choose_fulfillment(V2_IN_CITY, order)
    assert chosen is not None and chosen.tracking_number == "AWBLIVE"


def test_choose_fulfillment_rto_picks_the_rto_parcel() -> None:
    live = _fulfillment(gid="gid://shopify/Fulfillment/1", tracking_number="AWBLIVE")
    returned = _fulfillment(
        gid="gid://shopify/Fulfillment/2", tracking_number="AWBRTO", shipment_status="rto"
    )
    order = _order(fulfillments=(live, returned))
    assert V2_TEMPLATE_CATALOG[V2_RTO].applies(order) is True
    chosen = choose_fulfillment(V2_RTO, order)
    assert chosen is not None and chosen.tracking_number == "AWBRTO"


def test_choose_fulfillment_none_when_no_parcel_matches() -> None:
    # Only a terminal (delivered) parcel with an AWB: no non-terminal URL-button parcel to pick.
    order = _order(fulfillments=(_fulfillment(shipment_status="delivered"),))
    assert choose_fulfillment(V2_DISPATCHED, order) is None
    # Confirmation templates never pick a fulfillment.
    assert choose_fulfillment(V2_COD, order) is None
