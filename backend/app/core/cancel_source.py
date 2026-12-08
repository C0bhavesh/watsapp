"""Why was this order cancelled? Answered ONLY from our own records, never guessed.

The one known source today is the customer's own Cancel Order button tap, recorded in
``order_actions``. A cancelled order with no such record has an unknown reason (staff/Shopify
cancels are not mirrored with a reason), and the agent is told to say so plainly instead of
handing the customer to a human.
"""

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta, timezone

from app.shopify.models import AuthorizedOrder
from app.store.base import OrderActionEntry

# Fixed offset (no tzdata dependency): the store and its customers are in India.
_IST = timezone(timedelta(hours=5, minutes=30))


def _human_date(created_at: str | None) -> str | None:
    if not created_at:
        return None
    try:
        parsed = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(_IST).strftime("%d %b %Y")


def _customer_tap_for(gid: str, actions: Sequence[OrderActionEntry]) -> OrderActionEntry | None:
    for entry in actions:
        if (
            entry.order_gid == gid
            and entry.action == "cancel_requested"
            and entry.result == "ok"
        ):
            return entry
    return None


def cancel_notes_for(
    orders: Sequence[AuthorizedOrder], actions: Sequence[OrderActionEntry]
) -> str | None:
    """Prompt lines about the cancellation reason of each cancelled order, or None if none."""
    lines: list[str] = []
    for authorized in orders:
        order = authorized.order
        if not order.is_cancelled():
            continue
        tap = _customer_tap_for(order.gid, actions)
        if tap is None:
            lines.append(f"- {order.name}: cancelled; the reason is not recorded in our system.")
            continue
        date = _human_date(tap.created_at)
        when = f" on {date}" if date else ""
        lines.append(
            f"- {order.name}: cancelled at the customer's own request, using the Cancel Order "
            f"button in this chat{when}."
        )
    if not lines:
        return None
    return "\n".join(lines)
