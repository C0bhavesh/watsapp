"""Registry of the store's v2 WhatsApp templates, for the admin manual-resend dialog.

The eight v2 templates REPLACE the four v1 ones (owner decision 2026-12-20): the manual picker now
offers exactly what the automatic sends use (order confirmation + the fulfillment lifecycle), so a
manual resend is byte-identical in shape to the automatic message.

This module is PURE: it derives each template's editable body-param DEFAULTS from an ``Order`` via
the SAME builders ``app.channels.v2_templates`` uses for automatic sends (so a prefilled value is
exactly what the automatic path would have sent), and it declares each template's state filter.
Everything NON-text -- the header image, the tracking/AWB URL-button suffix, the Confirm button
payload, and the order identity -- is server-built in ``app.admin.router.send_admin_template`` from
the resolved order, never from this catalog or from admin input.
"""

from collections.abc import Callable
from dataclasses import dataclass

from app.channels.shopify_orders import customer_display_name, split_variant_options
from app.channels.v2_templates import (
    V2_COD,
    V2_DELAYED,
    V2_DELIVERED,
    V2_DISPATCHED,
    V2_IN_CITY,
    V2_OUT_FOR_DELIVERY,
    V2_PREPAID,
    V2_RTO,
    ItemFacts,
    OrderFacts,
    awb_for,
    delayed_params,
    delivered_params,
    dispatched_params,
    in_city_params,
    new_order_params,
    out_for_delivery_params,
    rto_params,
)
from app.core.rto_reason import rto_reason
from app.shopify.models import Order

ParamPair = tuple[dict[str, str], dict[str, str]]


@dataclass(frozen=True)
class TemplateField:
    key: str
    label: str
    # order_id is the server-pinned order identity (see send_admin_template); it is shown read-only
    # so the admin cannot desync the visible order text from the Confirm button / URL the server
    # builds. Every other body param is a plain editable text field.
    read_only: bool = False


@dataclass(frozen=True)
class V2TemplateDef:
    label: str
    fields: tuple[TemplateField, ...]
    has_image_header: bool
    has_url_button: bool
    has_confirm_button: bool
    build_params: Callable[[Order], ParamPair]
    applies: Callable[[Order], bool]


def _item_facts(order: Order) -> tuple[ItemFacts, ...]:
    return tuple(
        ItemFacts(
            title=item.title,
            color=split_variant_options(item.variant_title)[0],
            size=split_variant_options(item.variant_title)[1],
            quantity=item.quantity,
        )
        for item in order.line_items
    )


def _order_facts(order: Order) -> OrderFacts:
    return OrderFacts(
        customer_name=customer_display_name(order),
        order_name=order.name,
        is_cod=order.is_cod_by_gateway(),
        amount=order.total.amount if order.total else "",
        items=_item_facts(order),
    )


def first_fulfillment_awb(order: Order) -> str | None:
    """The AWB (URL-button suffix) of the order's first fulfillment, or None. Server-built from the
    mirrored order -- never from admin input -- so the tracking URL can never be tampered with."""
    f = order.fulfillments[0] if order.fulfillments else None
    if f is None:
        return None
    return awb_for(f.tracking_number, f.tracking_url)


def _confirmation_params(order: Order) -> ParamPair:
    return new_order_params(_order_facts(order))


def _delivered_params(order: Order) -> ParamPair:
    return delivered_params(_order_facts(order))


def _dispatched_params(order: Order) -> ParamPair:
    f = order.fulfillments[0] if order.fulfillments else None
    courier = (f.tracking_company if f else None) or ""
    return dispatched_params(customer_display_name(order), order.name, courier)


def _delayed_params(order: Order) -> ParamPair:
    f = order.fulfillments[0] if order.fulfillments else None
    courier = (f.tracking_company if f else None) or ""
    return delayed_params(customer_display_name(order), order.name, courier)


def _out_for_delivery_params(order: Order) -> ParamPair:
    return out_for_delivery_params(
        customer_display_name(order),
        order.name,
        order.is_cod_by_gateway(),
        order.total.amount if order.total else "",
    )


def _in_city_params(order: Order) -> ParamPair:
    f = order.fulfillments[0] if order.fulfillments else None
    city = order.customer.city if order.customer and order.customer.city else ""
    expected = f.tracking_expected_date if f else None
    return in_city_params(customer_display_name(order), order.name, city, expected)


def _rto_params(order: Order) -> ParamPair:
    f = order.fulfillments[0] if order.fulfillments else None
    scan = f.tracking_last_scan if f else None
    return rto_params(customer_display_name(order), order.name, rto_reason(scan))


def _is_rto(order: Order) -> bool:
    f = order.fulfillments[0] if order.fulfillments else None
    return f is not None and f.shipment_status == "rto"


_ORDER_ID = TemplateField("order_id", "Order ID", read_only=True)
_CUSTOMER_NAME = TemplateField("customer_name", "Customer name")

_PRODUCT_FIELDS = (
    _CUSTOMER_NAME,
    _ORDER_ID,
    TemplateField("product_name", "Product"),
    TemplateField("product_color", "Color"),
    TemplateField("product_size", "Size"),
    TemplateField("total_quantity", "Total quantity"),
)


V2_TEMPLATE_CATALOG: dict[str, V2TemplateDef] = {
    V2_COD: V2TemplateDef(
        label="COD Confirmation",
        fields=(*_PRODUCT_FIELDS, TemplateField("order_amount", "Amount")),
        has_image_header=True,
        has_url_button=False,
        has_confirm_button=True,
        build_params=_confirmation_params,
        # The ONLY template carrying a live Confirm button: gate it on the gateway-only COD check
        # (same trust boundary as the cancel mutation; an app-writable "cod" tag must not unlock it)
        # and never for a cancelled order.
        applies=lambda o: o.is_cod_by_gateway() and not o.is_cancelled(),
    ),
    V2_PREPAID: V2TemplateDef(
        label="Prepaid Order Confirmation",
        fields=(*_PRODUCT_FIELDS, TemplateField("order_amount", "Amount")),
        has_image_header=True,
        has_url_button=False,
        has_confirm_button=False,
        build_params=_confirmation_params,
        # Mutually exclusive with v2_cod (mirrors the automatic cod/prepaid routing): a prepaid
        # confirmation to a COD order would wrongly imply the order is paid.
        applies=lambda o: not o.is_cod_by_gateway() and not o.is_cancelled(),
    ),
    V2_DISPATCHED: V2TemplateDef(
        label="Dispatched",
        fields=(_CUSTOMER_NAME, _ORDER_ID, TemplateField("courier_name", "Courier")),
        has_image_header=False,
        has_url_button=True,
        has_confirm_button=False,
        build_params=_dispatched_params,
        applies=lambda o: not o.is_cancelled() and first_fulfillment_awb(o) is not None,
    ),
    V2_OUT_FOR_DELIVERY: V2TemplateDef(
        label="Out for Delivery",
        fields=(_CUSTOMER_NAME, _ORDER_ID, TemplateField("payment_line", "Payment line")),
        has_image_header=True,
        has_url_button=True,
        has_confirm_button=False,
        build_params=_out_for_delivery_params,
        applies=lambda o: not o.is_cancelled() and first_fulfillment_awb(o) is not None,
    ),
    V2_DELIVERED: V2TemplateDef(
        label="Delivered",
        fields=_PRODUCT_FIELDS,
        has_image_header=True,
        has_url_button=False,
        has_confirm_button=False,
        build_params=_delivered_params,
        applies=lambda o: not o.is_cancelled() and bool(o.fulfillments),
    ),
    V2_DELAYED: V2TemplateDef(
        label="Delayed in Transit",
        fields=(_CUSTOMER_NAME, _ORDER_ID, TemplateField("courier_name", "Courier")),
        has_image_header=False,
        has_url_button=True,
        has_confirm_button=False,
        build_params=_delayed_params,
        applies=lambda o: not o.is_cancelled() and first_fulfillment_awb(o) is not None,
    ),
    V2_IN_CITY: V2TemplateDef(
        label="In Your City",
        fields=(
            _CUSTOMER_NAME,
            _ORDER_ID,
            TemplateField("city_name", "City"),
            TemplateField("delivery_date", "Delivery date"),
        ),
        has_image_header=False,
        has_url_button=True,
        has_confirm_button=False,
        build_params=_in_city_params,
        applies=lambda o: not o.is_cancelled() and first_fulfillment_awb(o) is not None,
    ),
    V2_RTO: V2TemplateDef(
        label="Return to Origin",
        fields=(_CUSTOMER_NAME, _ORDER_ID, TemplateField("rto_reason", "Reason")),
        has_image_header=False,
        has_url_button=False,
        has_confirm_button=False,
        build_params=_rto_params,
        # Only a parcel the courier has actually marked RTO: a manual RTO message to a live parcel
        # would mislead the customer.
        applies=lambda o: not o.is_cancelled() and _is_rto(o),
    ),
}


def build_template_params(template_key: str, order: Order) -> ParamPair:
    """The (english, hindi) body-param pair for ``template_key`` from ``order``, via the same v2
    builders the automatic sends use. Raises KeyError for an unknown key; the builders may raise
    ValueError/ArithmeticError for corrupt order data (e.g. an out-of-range amount)."""
    return V2_TEMPLATE_CATALOG[template_key].build_params(order)
