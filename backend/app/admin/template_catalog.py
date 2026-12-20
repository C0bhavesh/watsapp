"""Registry of the store's v2 WhatsApp templates, for the admin manual-resend dialog.

The eight v2 templates REPLACE the four v1 ones (owner decision 2026-12-20): the manual picker now
offers exactly what the automatic sends use (order confirmation + the fulfillment lifecycle), so a
manual resend is byte-identical in shape to the automatic message.

This module is PURE: it derives each template's editable body-param DEFAULTS from an ``Order`` via
the SAME builders ``app.channels.v2_templates`` uses for automatic sends (so a prefilled value is
exactly what the automatic path would have sent), and it declares each template's state filter.
Everything NON-text -- the header image, the tracking/AWB URL-button suffix, the Confirm button
payload, the order identity, AND the money fields (order_amount / payment_line) -- is server-built
in ``app.admin.router.send_admin_template`` from the resolved order, never from admin input.

Multiple fulfillments: a split-shipment order can have several parcels. Per-parcel picking is out of
scope, so ``choose_fulfillment`` deterministically picks ONE -- the NEWEST parcel matching the
template's need -- and the SAME chosen parcel feeds the body params, courier, AWB and ``applies``.
This relies on the stores returning fulfillments ordered created_at ASC, gid ASC (so ``[-1]`` is the
newest); see ``store/postgres.py`` + ``store/memory.py``.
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
from app.shopify.models import LADDER_TERMINAL_STATES, Fulfillment, Order

ParamPair = tuple[dict[str, str], dict[str, str]]

# v2_delivered must not congratulate a customer whose parcel came back: a returned/failed/cancelled/
# undelivered parcel is never "delivered". (A genuine 'delivered' status, or a not-yet-terminal one,
# is fine -- the admin is manually confirming a delivery.)
_DELIVERED_BLOCKED = frozenset({"rto", "failure", "cancelled", "undelivered"})


@dataclass(frozen=True)
class TemplateField:
    key: str
    label: str
    # read_only fields are shown disabled in the dialog and are NEVER overlaid with admin input:
    # the server pins order_id to the order identity, and the money fields (order_amount /
    # payment_line) to the order's own figures, so neither the displayed order nor the amount a
    # customer is asked to pay can be tampered with from the request body.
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


def _url_fulfillment_ok(f: Fulfillment) -> bool:
    # A URL-button template (dispatched/out_for_delivery/delayed/in_city) needs an AWB, a
    # non-cancelled parcel, and a status the automatic stale rules would still send on (not
    # terminal -- a delivered/rto/failed/cancelled/undelivered parcel is past these updates).
    return (
        f.status != "cancelled"
        and awb_for(f.tracking_number, f.tracking_url) is not None
        and f.shipment_status not in LADDER_TERMINAL_STATES
    )


def _delivered_fulfillment_ok(f: Fulfillment) -> bool:
    return f.status != "cancelled" and f.shipment_status not in _DELIVERED_BLOCKED


def _rto_fulfillment_ok(f: Fulfillment) -> bool:
    return f.shipment_status == "rto"


_FULFILLMENT_PREDICATE: dict[str, Callable[[Fulfillment], bool]] = {
    V2_DISPATCHED: _url_fulfillment_ok,
    V2_OUT_FOR_DELIVERY: _url_fulfillment_ok,
    V2_DELAYED: _url_fulfillment_ok,
    V2_IN_CITY: _url_fulfillment_ok,
    V2_DELIVERED: _delivered_fulfillment_ok,
    V2_RTO: _rto_fulfillment_ok,
}


def choose_fulfillment(template_key: str, order: Order) -> Fulfillment | None:
    """The ONE fulfillment a fulfillment-status template acts on: the NEWEST parcel matching the
    template's need (AWB + non-terminal for URL-button templates, non-returned for delivered, RTO
    for v2_rto). Returns None for the confirmation templates (they act on the order, not a parcel)
    and whenever no parcel matches. Fulfillments arrive created_at ASC, so the last match is newest.
    """
    predicate = _FULFILLMENT_PREDICATE.get(template_key)
    if predicate is None:
        return None
    chosen: Fulfillment | None = None
    for f in order.fulfillments:
        if predicate(f):
            chosen = f
    return chosen


def _dispatched_params(order: Order) -> ParamPair:
    f = choose_fulfillment(V2_DISPATCHED, order)
    courier = (f.tracking_company if f else None) or ""
    return dispatched_params(customer_display_name(order), order.name, courier)


def _delayed_params(order: Order) -> ParamPair:
    f = choose_fulfillment(V2_DELAYED, order)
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
    f = choose_fulfillment(V2_IN_CITY, order)
    city = order.customer.city if order.customer and order.customer.city else ""
    expected = f.tracking_expected_date if f else None
    return in_city_params(customer_display_name(order), order.name, city, expected)


def _rto_params(order: Order) -> ParamPair:
    f = choose_fulfillment(V2_RTO, order)
    scan = f.tracking_last_scan if f else None
    return rto_params(customer_display_name(order), order.name, rto_reason(scan))


def _confirmation_params(order: Order) -> ParamPair:
    return new_order_params(_order_facts(order))


def _delivered_params(order: Order) -> ParamPair:
    return delivered_params(_order_facts(order))


def _fulfillment_template_applies(template_key: str, order: Order) -> bool:
    return not order.is_cancelled() and choose_fulfillment(template_key, order) is not None


_ORDER_ID = TemplateField("order_id", "Order ID", read_only=True)
_CUSTOMER_NAME = TemplateField("customer_name", "Customer name")

# order_amount is server-pinned (read-only): the admin must never be able to change the figure a COD
# customer is asked to pay / sees as their order total.
_CONFIRMATION_FIELDS = (
    _CUSTOMER_NAME,
    _ORDER_ID,
    TemplateField("product_name", "Product"),
    TemplateField("product_color", "Color"),
    TemplateField("product_size", "Size"),
    TemplateField("total_quantity", "Total quantity"),
    TemplateField("order_amount", "Amount", read_only=True),
)

_DELIVERED_FIELDS = (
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
        fields=_CONFIRMATION_FIELDS,
        has_image_header=True,
        has_url_button=False,
        has_confirm_button=True,
        build_params=_confirmation_params,
        # The ONLY template carrying a live Confirm button: gate it on the gateway-only COD check
        # (same trust boundary as the cancel mutation; an app-writable "cod" tag must not unlock it)
        # and never for a cancelled order. The router ALSO requires the order to still be awaiting
        # an answer (order_mappings status) -- an async check it adds on top of this sync one.
        applies=lambda o: o.is_cod_by_gateway() and not o.is_cancelled(),
    ),
    V2_PREPAID: V2TemplateDef(
        label="Prepaid Order Confirmation",
        fields=_CONFIRMATION_FIELDS,
        has_image_header=True,
        has_url_button=False,
        has_confirm_button=False,
        build_params=_confirmation_params,
        # Mutually exclusive with v2_cod (mirrors the automatic cod/prepaid routing): a prepaid
        # confirmation to a COD order would wrongly imply the order is paid. NOTE: like the
        # automatic path, this does NOT check a pending/partial payment state -- gateway only.
        applies=lambda o: not o.is_cod_by_gateway() and not o.is_cancelled(),
    ),
    V2_DISPATCHED: V2TemplateDef(
        label="Dispatched",
        fields=(_CUSTOMER_NAME, _ORDER_ID, TemplateField("courier_name", "Courier")),
        has_image_header=False,
        has_url_button=True,
        has_confirm_button=False,
        build_params=_dispatched_params,
        applies=lambda o: _fulfillment_template_applies(V2_DISPATCHED, o),
    ),
    V2_OUT_FOR_DELIVERY: V2TemplateDef(
        label="Out for Delivery",
        # payment_line is server-pinned (read-only): it states the COD amount to keep ready.
        fields=(
            _CUSTOMER_NAME,
            _ORDER_ID,
            TemplateField("payment_line", "Payment line", read_only=True),
        ),
        has_image_header=True,
        has_url_button=True,
        has_confirm_button=False,
        build_params=_out_for_delivery_params,
        applies=lambda o: _fulfillment_template_applies(V2_OUT_FOR_DELIVERY, o),
    ),
    V2_DELIVERED: V2TemplateDef(
        label="Delivered",
        fields=_DELIVERED_FIELDS,
        has_image_header=True,
        has_url_button=False,
        has_confirm_button=False,
        build_params=_delivered_params,
        applies=lambda o: _fulfillment_template_applies(V2_DELIVERED, o),
    ),
    V2_DELAYED: V2TemplateDef(
        label="Delayed in Transit",
        fields=(_CUSTOMER_NAME, _ORDER_ID, TemplateField("courier_name", "Courier")),
        has_image_header=False,
        has_url_button=True,
        has_confirm_button=False,
        build_params=_delayed_params,
        applies=lambda o: _fulfillment_template_applies(V2_DELAYED, o),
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
        applies=lambda o: _fulfillment_template_applies(V2_IN_CITY, o),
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
        applies=lambda o: _fulfillment_template_applies(V2_RTO, o),
    ),
}


def build_template_params(template_key: str, order: Order) -> ParamPair:
    """The (english, hindi) body-param pair for ``template_key`` from ``order``, via the same v2
    builders the automatic sends use. Raises KeyError for an unknown key; the builders may raise
    ValueError/ArithmeticError for corrupt order data (e.g. an out-of-range amount)."""
    return V2_TEMPLATE_CATALOG[template_key].build_params(order)
