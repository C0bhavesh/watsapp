"""Shared seeding helpers for the tracking-status tests."""

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

from app.deps import get_container
from app.shopify.ad2ship import Ad2shipTracking
from app.shopify.models import Customer, Fulfillment, Order

PHONE = "+919664290413"
NOW = datetime.now(UTC)


async def seed_fulfillment(
    n: int, *, days_ago: float = 5, city: str | None = "Surat"
) -> tuple[str, str]:
    store = get_container().ingest
    order_gid, fgid = f"gid://shopify/Order/{n}", f"gid://shopify/Fulfillment/{n}"
    await store.upsert_order_mirror(
        Order(
            gid=order_gid,
            name=f"tavas{n}",
            email=None,
            phone=PHONE,
            shipping_phone=None,
            billing_phone=None,
            financial_status="PENDING",
            fulfillment_status="FULFILLED",
            cancelled_at=None,
            tags=(),
            payment_gateway_names=(),
            total=None,
            customer_locale=None,
        )
    )
    customer = Customer(
        gid=f"gid://shopify/Customer/{n}",
        first_name="Suman",
        last_name="B",
        email=None,
        phone=None,
        address_line1=None,
        address_line2=None,
        city=city,
        state=None,
        postal_code=None,
        country=None,
    )
    store.orders[order_gid] = replace(store.orders[order_gid], customer=customer)  # type: ignore[attr-defined]
    await store.upsert_fulfillment(
        order_gid,
        Fulfillment(
            gid=fgid,
            status="success",
            tracking_company="Delhivery",
            tracking_number=f"AWB{n}",
            tracking_url=None,
            created_at=(NOW - timedelta(days=days_ago)).isoformat(),
        ),
    )
    return order_gid, fgid


def tracking(
    status: str,
    *,
    scan_on: date | None = None,
    city: str | None = None,
    remark: str | None = None,
    expected: str | None = None,
) -> Ad2shipTracking:
    return Ad2shipTracking(
        status=status,
        status_label=status,
        current_city=city,
        current_hub=None,
        last_scan=None,
        last_scan_remark=remark,
        last_scan_at=None,
        expected_date=expected,
        last_scan_on=scan_on,
    )
