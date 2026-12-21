"""The address-change offer and commit steps (Plan 3, spec section 5).

The LLM never reaches here: the exchange-style agent reports FACTS (AddressChangeFacts) and this
module re-fetches the order LIVE, ownership-checks it (``resolve_by_gid``), decides everything
deterministically and either asks for the missing part or builds the read-back with one button.
Nothing is mutated here; the only mutation is ``commit_pending_address`` on the deterministic
"Yes, update address" tap. Core imports no concrete adapter (no store.memory/postgres, no
Shopify client): the Shopify and ingest objects arrive as Protocols; only value types and the
pure rule modules are imported.
"""

import json
import logging
from collections.abc import Sequence
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Final, Protocol

from app.channels.copy import copy_for
from app.channels.shopify_orders import choose_language
from app.core.address_gate import pincode_gate
from app.core.address_payloads import encode_update_payload
from app.core.address_rules import (
    ADDRESS_UPDATE_ACTION,
    ADDRESS_UPDATED_TAG,
    AddressChanges,
    AddressProblem,
    format_address,
    merge_address,
    validate_address,
)
from app.core.order_resolver import resolve_by_gid
from app.core.phone import normalize_phone
from app.core.pincode_sync import sync_pincode_state
from app.shopify.errors import ShopifyError
from app.shopify.models import AuthorizedOrder, Order, ShippingAddress

if TYPE_CHECKING:
    from app.store.base import IngestStore

logger = logging.getLogger("app.core.address_flow")

PENDING_TTL: Final = timedelta(minutes=30)


@dataclass(frozen=True)
class AddressChangeFacts:
    order_gid: str
    changes: AddressChanges


@dataclass(frozen=True)
class AddressOutcome:
    text: str
    handoff: bool = False
    buttons: tuple[tuple[str, str], ...] | None = None


class _Shopify(Protocol):
    async def get_order(self, gid: str) -> Order | None: ...
    async def find_order_by_name(self, raw_name: str) -> Order | None: ...
    async def find_customer_orders_by_phone(self, phone_e164: str) -> list[Order]: ...


class _ShopifyWrite(Protocol):
    async def update_shipping_address(
        self, auth: AuthorizedOrder, address: ShippingAddress
    ) -> None: ...
    async def add_tags(self, auth: AuthorizedOrder, tags: Sequence[str]) -> None: ...
    async def remove_tags(self, auth: AuthorizedOrder, tags: Sequence[str]) -> None: ...


async def _problems(ingest: "IngestStore", address: ShippingAddress) -> tuple[AddressProblem, ...]:
    """Validator first; the pincode gate only runs on an otherwise clean address."""
    problems = validate_address(address)
    return problems if problems else await pincode_gate(ingest, address)


def _problem_outcome(problem: AddressProblem, language: str) -> AddressOutcome:
    return AddressOutcome(copy_for(f"address_problem_{problem}", language))


def _too_late(order: Order, language: str) -> AddressOutcome:
    # The copy tells the customer the team has been told, so every refusal here opens a case.
    return AddressOutcome(
        copy_for("address_too_late", language).format(order_name=order.name), handoff=True
    )


async def evaluate_address_change(
    shopify: _Shopify,
    ingest: "IngestStore",
    wa_id: str,
    facts: AddressChangeFacts,
    language: str,
    *,
    preferred: str | None = None,
    now: datetime | None = None,
) -> AddressOutcome:
    """Re-fetch the order live, validate the merged address and build the one-button read-back
    (or the ask-for-the-missing-part / too-late / cancelled / same reply). Mutates nothing.

    ``preferred`` is the customer's stored Hindi/English choice; it wins over the order locale."""
    try:
        auth = await resolve_by_gid(shopify, wa_id, facts.order_gid)
    except ShopifyError as exc:
        # Defensive: resolve_by_gid currently folds a read failure into None (-> not_found below),
        # so this is unreachable today; it keeps the offer safe if that ever starts raising.
        logger.warning("address-change order read failed type=%s", type(exc).__name__)
        return AddressOutcome(copy_for("address_failed", language), handoff=True)
    if auth is None:
        # Not owned or missing: reveal nothing, open nothing (same non-enumerable refusal as a tap).
        return AddressOutcome(copy_for("not_found", language))
    order = auth.order
    # Same rule as the size flow so the offer and the tap reply never land in two languages.
    language = preferred or choose_language(order.customer_locale, language)

    if order.is_cancelled():
        return AddressOutcome(copy_for("already_cancelled", language))
    if order.is_dispatched():
        return _too_late(order, language)
    current = order.shipping_address
    if current is None:
        return AddressOutcome(copy_for("address_failed", language), handoff=True)

    if facts.changes.is_empty():
        # Nothing stated yet (the agent reports the order alone): the cancelled / dispatched
        # checks above already ran, so just ask for the new address with fixed copy.
        return AddressOutcome(copy_for("address_send_new", language))
    merged = merge_address(current, facts.changes, auth.verified_phone)
    problems = await _problems(ingest, merged)
    if problems:
        return _problem_outcome(problems[0], language)
    if merged == current:
        return AddressOutcome(copy_for("address_same", language).format(order_name=order.name))

    when = now or datetime.now(UTC)
    pending_id = await ingest.create_pending_address(
        order.gid, auth.verified_phone, json.dumps(asdict(merged)), when, when + PENDING_TTL
    )
    text = copy_for("address_readback", language).format(
        order_name=order.name, address=format_address(merged)
    )
    # encode_update_payload raises ValueError if the payload exceeds 256 chars. It is NOT caught
    # here: it propagates to core/conversation.py's agent-dispatch wrapper, which degrades the
    # turn to the generic error_fallback reply (exactly as the size-change offer documents).
    button = (
        encode_update_payload(pending_id, order.gid),
        copy_for("address_update_title", language),
    )
    return AddressOutcome(text=text, buttons=(button,))


async def commit_pending_address(
    shopify: _ShopifyWrite,
    ingest: "IngestStore",
    auth: AuthorizedOrder,
    pending_id: int,
    wa_id: str,
    message_id: str | None,
    language: str,
    *,
    now: datetime | None = None,
) -> AddressOutcome:
    """The deterministic "Yes, update address" tap. ``auth`` comes from a LIVE re-fetch by the
    dispatcher. Cancelled / dispatched are refused BEFORE the pending row is consumed, so a refused
    tap leaves it untouched. A ``ShopifyError`` from the update propagates to the dispatcher (which
    records the audit error row); the row is already consumed, so the customer sends it again."""
    order = auth.order
    if order.is_cancelled():
        return AddressOutcome(copy_for("already_cancelled", language))
    if order.is_dispatched():
        return _too_late(order, language)

    when = now or datetime.now(UTC)
    pending = await ingest.consume_pending_address(pending_id, order.gid, auth.verified_phone, when)
    if pending is None:
        return AddressOutcome(copy_for("address_expired", language))
    try:
        address = ShippingAddress(**json.loads(pending.address_json))
    except (TypeError, ValueError) as exc:
        logger.warning("pending address unreadable type=%s", type(exc).__name__)
        return AddressOutcome(copy_for("address_failed", language), handoff=True)

    problems = await _problems(ingest, address)
    if problems:
        return _problem_outcome(problems[0], language)

    # A stated phone is stored raw by merge_address; Shopify gets E.164 (validation has already
    # proven it normalises to a valid Indian mobile).
    address = replace(address, phone=normalize_phone(address.phone))
    await shopify.update_shipping_address(auth, address)
    try:
        await shopify.add_tags(auth, [ADDRESS_UPDATED_TAG])
    except ShopifyError as exc:
        logger.warning("address-updated tag failed type=%s", type(exc).__name__)
    await ingest.record_order_action(
        order.gid, ADDRESS_UPDATE_ACTION, wa_id, message_id, "ok", None
    )
    try:
        await sync_pincode_state(shopify, ingest, auth, address, when)
    except Exception as exc:
        # The address update already succeeded and is audited; the tag re-sync is best effort,
        # so neither a Shopify nor a store error may reach the customer after it.
        logger.warning("pincode re-sync failed type=%s", type(exc).__name__)
    return AddressOutcome(copy_for("address_updated", language).format(order_name=order.name))
