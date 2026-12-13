"""Shared run_turn test harness: fake clock and the recording Harness (the `h` fixture that wires
the fake LLM/agent/sender lives in tests/core/conftest.py)."""

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from app.agents.base import AgentContext, AgentReply
from app.agents.intake_facts import RawIntakeFacts
from app.channels.whatsapp_inbound import InboundText, MediaRef
from app.core import conversation as conv
from app.core.media_markers import PHOTO_MARKER, VIDEO_MARKER
from app.deps import Container
from app.shopify.models import AuthorizedOrder, Order

PHONE = "+919999999999"
SENT_TS = str(int(time.time()) - 60)


def event(text: str, message_id: str) -> InboundText:
    return InboundText(message_id=message_id, wa_id="919999999999", text=text, timestamp=SENT_TS)


def owned_order(name: str, gid: str) -> AuthorizedOrder:
    order = Order(
        gid=gid,
        name=name,
        email=None,
        phone=PHONE,
        shipping_phone=None,
        billing_phone=None,
        financial_status="PENDING",
        fulfillment_status=None,
        cancelled_at=None,
        tags=(),
        payment_gateway_names=("cash_on_delivery",),
        total=None,
        customer_locale=None,
    )
    return AuthorizedOrder(order=order, verified_phone=PHONE)


def media_event(kind: str, message_id: str, caption: str | None = None) -> InboundText:
    marker = VIDEO_MARKER if kind == "video" else PHOTO_MARKER
    mime = "video/mp4" if kind == "video" else "image/jpeg"
    return InboundText(
        message_id=message_id,
        wa_id="919999999999",
        text=f"{caption}\n\n{marker}" if caption else marker,
        timestamp=SENT_TS,
        media=MediaRef("video" if kind == "video" else "photo", f"MEDIA.{message_id}", mime),
    )


class _YieldingTime:
    """Fake debounce clock: advances instantly but yields, so concurrent turns interleave."""

    def __init__(self) -> None:
        self.now = 0.0

    def clock(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now += seconds
        await asyncio.sleep(0)


@dataclass
class Harness:
    c: Container
    sent: list[str] = field(default_factory=list)
    # (to, text) of every owner ops alert; conftest stubs conv.send_ops_alert into this list.
    ops_alerts: list[tuple[str, str]] = field(default_factory=list)
    typing: list[str] = field(default_factory=list)
    contexts: list[AgentContext] = field(default_factory=list)
    replies: list[AgentReply] = field(default_factory=list)
    on_agent: Callable[[int], Awaitable[None]] | None = None
    late: list[asyncio.Task[None]] = field(default_factory=list)
    time: _YieldingTime = field(default_factory=_YieldingTime)
    # Queued facts-extractor results (conftest stubs conv.extract_intake_facts); empty -> no facts.
    facts: list[RawIntakeFacts] = field(default_factory=list)
    # Orders the sender owns (conftest stubs conv._intake_orders).
    owned_orders: list[AuthorizedOrder] = field(default_factory=list)

    async def conversation_id(self) -> int:
        return await self.c.conversations.get_or_create(PHONE)

    async def unanswered(self) -> list[str]:
        cid = await self.conversation_id()
        return [m.content for m in await self.c.conversations.unanswered_user_messages(cid)]

    def arrive_later(self, text: str, message_id: str) -> None:
        self.late.append(asyncio.create_task(conv.run_turn(self.c, event(text, message_id))))
