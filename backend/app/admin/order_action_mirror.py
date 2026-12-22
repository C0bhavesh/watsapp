"""Shared post-write mirror refresh for the admin Order Details write actions (Dispatch, Cancel,
Mark as paid).

After a Shopify mutation commits, re-read the order LIVE and refresh the local mirror so the panel
re-renders Shopify's truth. A failure in the read-back is NOT an error -- the write already stands,
so it degrades to ``confirmed=False`` and the caller tells the admin to reload. This mirrors the
tail of ``order_edit.apply_order_details`` and is factored here so all three new actions share it.
"""

import logging
from dataclasses import dataclass

from app.deps import Container
from app.shopify.errors import ShopifyError
from app.shopify.models import Order

logger = logging.getLogger("app.admin.order_action_mirror")


@dataclass(frozen=True)
class MirrorRefresh:
    """``order`` is Shopify's truth when ``confirmed`` is True; otherwise it is the pre-read
    snapshot the caller already held and the panel must reload to confirm."""

    order: Order
    confirmed: bool


async def refresh_order_mirror(c: Container, order: Order) -> MirrorRefresh:
    """Re-read ``order`` from Shopify and upsert the local mirror. Never raises -- any failure after
    the committed write degrades to ``confirmed=False`` on the pre-read snapshot."""
    try:
        fresh = await c.shopify.get_order(order.gid)
    except ShopifyError:
        return MirrorRefresh(order=order, confirmed=False)
    if fresh is None:
        return MirrorRefresh(order=order, confirmed=False)
    try:
        await c.ingest.upsert_order_mirror(fresh)
    except Exception as exc:  # a store blip must not turn a committed write into a 500
        logger.warning("order mirror upsert failed after admin action: type=%s", type(exc).__name__)
        return MirrorRefresh(order=fresh, confirmed=False)
    return MirrorRefresh(order=fresh, confirmed=True)
