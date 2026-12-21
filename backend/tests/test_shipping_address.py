from dataclasses import replace

from app.shopify.client import ORDER_FIELDS, _order_from_node
from app.shopify.models import Order, ShippingAddress


def _node(shipping: dict | None) -> dict:
    return {
        "id": "gid://shopify/Order/1",
        "name": "tavas1",
        "shippingAddress": shipping,
    }


def test_order_fields_select_the_address_parts_orderupdate_needs() -> None:
    for field in (
        "firstName",
        "lastName",
        "company",
        "provinceCode",
        "countryCodeV2",
        "zip",
        "address1",
    ):
        assert field in ORDER_FIELDS


def test_shipping_address_parsed_from_node() -> None:
    order = _order_from_node(
        _node(
            {
                "firstName": "Suman",
                "lastName": "Shah",
                "phone": "+919664290413",
                "address1": "12 Ring Road",
                "address2": "Near Park",
                "city": "Surat",
                "province": "Gujarat",
                "provinceCode": "GJ",
                "zip": "395007",
                "country": "India",
                "countryCodeV2": "IN",
            }
        )
    )
    assert order.shipping_address == ShippingAddress(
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


def test_missing_shipping_address_is_none() -> None:
    assert _order_from_node(_node(None)).shipping_address is None


def _order(status: str | None) -> Order:
    return Order(
        gid="g",
        name="n",
        email=None,
        phone=None,
        shipping_phone=None,
        billing_phone=None,
        financial_status=None,
        fulfillment_status=status,
        cancelled_at=None,
        tags=(),
        payment_gateway_names=(),
        total=None,
        customer_locale=None,
    )


def test_is_dispatched_only_for_fulfilled_states() -> None:
    assert not _order(None).is_dispatched()
    assert not _order("UNFULFILLED").is_dispatched()
    assert not _order("unfulfilled").is_dispatched()
    assert _order("FULFILLED").is_dispatched()
    assert _order("PARTIALLY_FULFILLED").is_dispatched()
    assert replace(_order("IN_PROGRESS")).is_dispatched()


def test_company_is_read_so_orderupdate_does_not_blank_it() -> None:
    order = _order_from_node(_node({"address1": "1 Road", "company": "Acme Traders"}))
    assert order.shipping_address is not None
    assert order.shipping_address.company == "Acme Traders"
