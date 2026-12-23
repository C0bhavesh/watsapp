import asyncio
import json
import re
from collections.abc import AsyncIterator, Sequence
from dataclasses import replace
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import urlsplit

import httpx

from app.config.settings import Settings
from app.shopify.errors import (
    ReturnReasonUnavailable,
    ShopifyAuthError,
    ShopifyError,
    ShopifyGraphQLError,
    ShopifyThrottled,
    ShopifyUnavailable,
    ShopifyUserError,
    SizeEditError,
)
from app.shopify.models import (
    AuthorizedOrder,
    CancelRequested,
    Customer,
    Fulfillment,
    FulfillmentEvent,
    FulfillmentOrderInfo,
    LineAdd,
    LineEdit,
    LineItem,
    Money,
    Order,
    Product,
    ProductVariantInfo,
    ReturnableLineItem,
    ReturnContext,
    ReturnInfo,
    ReturnLineItemInput,
    ShippingAddress,
    normalize_order_name,
)
from app.shopify.token_manager import TokenManager

BACKFILL_THROTTLE_SLEEP_SECONDS = 2

# The product-image URL is the ONE field pulled from a Shopify response that becomes a WhatsApp
# template header, so Meta's servers fetch whatever URL lands there -- an SSRF-adjacent sink -- and
# the value is persisted to the outbox payload_json and can be replayed up to 24h later (reminder
# job). Hold it to the same "cap/validate everything untrusted" posture as every other Shopify
# field (the MAX_FIELD_LEN clip pattern): require https, a Shopify CDN host, and a bounded length.
_MAX_IMAGE_URL_LEN = 2048
_SHOPIFY_IMAGE_HOST_SUFFIX = ".shopify.com"


def _is_shopify_image_url(url: str) -> bool:
    """True only for a bounded https URL on a ``*.shopify.com`` host (Shopify's product-image CDN).

    Dot-anchored suffix so a lookalike host (``cdn.shopify.com.evil.com``, ``evil-shopify.com``)
    is rejected, not just a substring match. Any failure returns False so the caller degrades to no
    header (Q19a graceful degrade) -- never an exception.
    """
    if len(url) > _MAX_IMAGE_URL_LEN:
        return False
    parts = urlsplit(url)
    if parts.scheme != "https":
        return False
    host = parts.hostname
    return host is not None and host.endswith(_SHOPIFY_IMAGE_HOST_SUFFIX)


ORDER_FIELDS = (
    "id name email phone tags paymentGatewayNames displayFinancialStatus "
    # updatedAt (order AND customer) is not display data -- it is the mirror's out-of-order
    # write guard. Without selecting it, every row this path writes lands with
    # `updated_at = NULL`, which the guard treats as "always overwritable", so a later stale
    # webhook replay could revert it.
    "displayFulfillmentStatus cancelledAt customerLocale createdAt updatedAt "
    # note: a free-text staff note; the admin Cancel action stores a delimited customer-facing
    # cancellation reason here and the bot relays it (core/cancel_source). cancelReason: Shopify's
    # own OrderCancelReason enum, set by orderCancel. Both are standard read_orders scalars (no
    # scope); additive to every ORDER_FIELDS caller, defaulting None on webhook/mirror parses.
    "note cancelReason "
    "totalPriceSet { shopMoney { amount currencyCode } } "
    # The balance still unpaid -- below totalPriceSet on a partial-COD order (an advance paid
    # online, the rest due on delivery). Read so the out-for-delivery cash-ready line can show it.
    "totalOutstandingSet { shopMoney { amount currencyCode } } "
    "shippingAddress { firstName lastName company phone address1 address2 city province "
    "provinceCode zip country countryCodeV2 } "
    "billingAddress { phone } "
    "customer { id firstName lastName email updatedAt } "
    # first: 50 is a query-time ceiling far above any realistic order size -- the display side
    # (order_tracking) shows every item with no further cap, by design (owner's explicit
    # choice: show all, don't summarize/truncate a customer's own order).
    # currentQuantity is the live amount still on the line after any committed order edit
    # (quantity stays the ORIGINAL ordered amount); the size-change flow gates on it so a line
    # already zeroed by a prior edit is never re-offered or re-edited.
    "lineItems(first: 50) { edges { node { id title quantity currentQuantity "
    "variant { id title product { id } } sku "
    "originalUnitPriceSet { shopMoney { amount currencyCode } } } } }"
)

# Courier/tracking for the order-tracking Q&A (Q10), fetched by a SEPARATE, isolated query
# (get_order_fulfillments) rather than inline in ORDER_FIELDS. This decoupling is a hard safety
# requirement: reading fulfillments needs the read_fulfillments scope, and if that scope is
# missing/revoked Shopify returns ACCESS_DENIED for the WHOLE query it appears in -- inlining it
# would take down get_order/find_order_by_name (and every Confirm/Cancel tap + reconcile).
# Order.fulfillments is a plain LIST (not an edges/node connection); an order can have several
# (split shipments); trackingInfo is itself a list (rarely >1 number) -- keep the first, matching
# the one-tracking-per-row mirror schema. `id` is selected so the live-path Fulfillment carries
# its real gid; `updatedAt` drives the mirror's out-of-order-delivery guard.
# `deliveredAt` is the actual delivery timestamp (capture-and-store only -- the REST webhook
# payload carries no equivalent field, so this GraphQL read is the ONLY path that can populate
# Fulfillment.delivered_at).
# `displayStatus` + the `events` timeline (both GraphQL-only, no webhook equivalent) drive the
# RTO-aware "genuinely delivered?" rule: displayStatus distinguishes DELIVERED from
# ATTEMPTED_DELIVERY, and events (oldest-first by HAPPENED_AT) reveals a delivered-then-returned
# shipment. `first: 250` covers a courier's full scan history in one page (no timeline paginates
# that far in practice).
FULFILLMENT_FIELDS = (
    "fulfillments(first: 5) { id status displayStatus "
    "trackingInfo(first: 3) { company number url } createdAt updatedAt deliveredAt "
    "events(first: 250, sortKey: HAPPENED_AT) { nodes { status happenedAt } } }"
)


# Pre-dispatch size change: swap one variant for another on an unfulfilled order via the Admin API
# 2026-07 order-edit flow (begin -> add -> set old quantity to 0 -> commit). Shapes verified
# read-only on 2026-12-12 (docs/phase0-verification-results.md). The commit binds the notify flag as
# `$notify` so a caller can prove notifyCustomer is false; `restock: true` returns the removed
# line's stock. NOT exercised on a live order yet (Task 18 owner drill).
_EDIT_BEGIN = (
    "mutation($id: ID!) { orderEditBegin(id: $id) { calculatedOrder { id "
    "lineItems(first: 50) { nodes { id quantity variant { id } } } } "
    "userErrors { message } } }"
)
_EDIT_ADD = (
    "mutation($id: ID!, $variantId: ID!, $quantity: Int!) { orderEditAddVariant("
    "id: $id, variantId: $variantId, quantity: $quantity, allowDuplicates: true) "
    "{ userErrors { message } } }"
)
_EDIT_SET_QTY = (
    "mutation($id: ID!, $lineItemId: ID!, $quantity: Int!, $restock: Boolean!) { "
    "orderEditSetQuantity(id: $id, lineItemId: $lineItemId, quantity: $quantity, "
    "restock: $restock) { calculatedOrder { totalPriceSet { shopMoney { amount currencyCode } } } "
    "userErrors { message } } }"
)
_EDIT_COMMIT = (
    "mutation($id: ID!, $notify: Boolean!, $note: String) { orderEditCommit(id: $id, "
    "notifyCustomer: $notify, staffNote: $note) { order { id } userErrors { message } } }"
)
_ORDER_UPDATE_ADDRESS = (
    "mutation($input: OrderInput!) { orderUpdate(input: $input) { "
    "order { id } userErrors { message } } }"
)
# Admin Order Details actions (admin-only, deterministic, no LLM). notifyCustomer is pinned false
# everywhere (owner decision: Shopify's own customer emails stay OFF). All take an AuthorizedOrder.
_FULFILLMENT_ORDERS = (
    "query($id: ID!) { order(id: $id) { fulfillmentOrders(first: 25) { "
    "nodes { id status } } } }"
)
# fulfillmentCreate fulfills by fulfillment-order id; omitting fulfillmentOrderLineItems fulfills
# every remaining line in that fulfillment order.
_FULFILLMENT_CREATE = (
    "mutation($fulfillment: FulfillmentInput!) { fulfillmentCreate(fulfillment: $fulfillment) { "
    "fulfillment { id } userErrors { message } } }"
)
_FULFILLMENT_TRACKING_UPDATE = (
    "mutation($fulfillmentId: ID!, $trackingInfoInput: FulfillmentTrackingInput!, "
    "$notifyCustomer: Boolean!) { fulfillmentTrackingInfoUpdate(fulfillmentId: $fulfillmentId, "
    "trackingInfoInput: $trackingInfoInput, notifyCustomer: $notifyCustomer) { "
    "fulfillment { id } userErrors { message } } }"
)
_ORDER_MARK_AS_PAID = (
    "mutation($input: OrderMarkAsPaidInput!) { orderMarkAsPaid(input: $input) { "
    "order { id displayFinancialStatus } userErrors { message } } }"
)
_ORDER_UPDATE_NOTE = (
    "mutation($input: OrderInput!) { orderUpdate(input: $input) { "
    "order { id } userErrors { message } } }"
)
# orderCancel's refund is NOT a `refund: Boolean` argument (that name does not exist on the schema);
# it is `refundMethod: OrderCancelRefundMethodInput`. We refund to the original payment method when
# the caller asks (paid/prepaid orders only); omitting refundMethod entirely still voids an
# authorized payment and is correct for a COD order (nothing captured to refund). notifyCustomer is
# pinned false (owner: Shopify's own customer emails stay OFF). Built as a function so the exact arg
# set is unit-testable and schema drift is caught.
def _order_cancel_mutation(refund: bool) -> str:
    args = [
        "orderId: $orderId",
        "reason: $reason",
        "restock: $restock",
        "notifyCustomer: false",
    ]
    if refund:
        args.append("refundMethod: {originalPaymentMethodsRefund: true}")
    return (
        "mutation($orderId: ID!, $reason: OrderCancelReason!, $restock: Boolean!) { orderCancel("
        + ", ".join(args)
        + ") { job { id } orderCancelUserErrors { message } } }"
    )


# Admin items-edit session (NEW feature): a multi-op order edit applied as ONE atomic
# orderEditBegin -> apply ops -> orderEditCommit transaction. Nothing is committed unless every
# pre-commit step succeeds (a failure simply abandons the uncommitted session). These constants are
# SEPARATE from the size-change _EDIT_* ones above so that path is untouched; the begin query here
# additionally selects the running calculated total and each line's unit price (needed to compute
# the "set target total" delta and to pick a line to host a lowering discount). The two
# total-change mutations (orderEditAddLineItemDiscount, orderEditAddCustomItem) have NOT been
# exercised on a live order -- their shapes are fake-validated only; confirm via the schema.
_SHOP_MONEY = "shopMoney { amount currencyCode }"
_ITEMS_EDIT_BEGIN = (
    "mutation($id: ID!) { orderEditBegin(id: $id) { calculatedOrder { id "
    f"totalPriceSet {{ {_SHOP_MONEY} }} "
    "lineItems(first: 100) { nodes { id quantity variant { id } "
    f"originalUnitPriceSet {{ {_SHOP_MONEY} }} }} }} "
    "userErrors { message } } }"
)
_ITEMS_EDIT_ADD_VARIANT = (
    "mutation($id: ID!, $variantId: ID!, $quantity: Int!) { orderEditAddVariant("
    "id: $id, variantId: $variantId, quantity: $quantity, allowDuplicates: true) "
    f"{{ calculatedLineItem {{ id }} calculatedOrder {{ totalPriceSet {{ {_SHOP_MONEY} }} }} "
    "userErrors { message } } }"
)
_ITEMS_EDIT_SET_QTY = (
    "mutation($id: ID!, $lineItemId: ID!, $quantity: Int!, $restock: Boolean!) { "
    "orderEditSetQuantity(id: $id, lineItemId: $lineItemId, quantity: $quantity, "
    f"restock: $restock) {{ calculatedOrder {{ totalPriceSet {{ {_SHOP_MONEY} }} }} "
    "userErrors { message } } }"
)
_ITEMS_EDIT_ADD_DISCOUNT = (
    "mutation($id: ID!, $lineItemId: ID!, $discount: OrderEditAppliedDiscountInput!) { "
    "orderEditAddLineItemDiscount(id: $id, lineItemId: $lineItemId, discount: $discount) "
    f"{{ calculatedOrder {{ totalPriceSet {{ {_SHOP_MONEY} }} }} userErrors {{ message }} }} }}"
)
_ITEMS_EDIT_ADD_CUSTOM = (
    "mutation($id: ID!, $title: String!, $quantity: Int!, $price: MoneyInput!, "
    "$taxable: Boolean!, $requiresShipping: Boolean!) { "
    "orderEditAddCustomItem(id: $id, title: $title, quantity: $quantity, price: $price, "
    "taxable: $taxable, requiresShipping: $requiresShipping) "
    f"{{ calculatedOrder {{ totalPriceSet {{ {_SHOP_MONEY} }} }} userErrors {{ message }} }} }}"
)

# Title of the synthetic line added to RAISE an order total to the admin's target (no stock, no
# shipping); also the description on a lowering line-item discount. No customer notice (owner).
_PRICE_ADJUSTMENT_TITLE = "Price adjustment"

# ------------------------------------------------------------------------- returns (sub-project C)
# UNVERIFIED-AGAINST-LIVE-SCHEMA: the Shopify MCP schema tool is not available, so the
# field/arg/enum names in THIS block (the returnable-fulfillments + returns read and the
# returnCreate mutation) are taken from Shopify's public Admin API docs and have NOT been
# introspected on this store. Every
# guessed name is isolated here so a go-live verification touches one place; see the GO-LIVE
# checklist in docs. Reading returns needs the ``read_returns`` scope and ``returnCreate`` needs
# ``write_returns`` -- a missing scope surfaces as a generic ACCESS_DENIED / "Shopify rejected the
# change", NOT as an empty result.
#
# One read gives both the order's existing returns (to refuse a second return/exchange on top of an
# open one) and its still-returnable lines with their REMAINING returnable quantity (Shopify nets
# out anything already returned/requested). ``returnableFulfillmentLineItems.quantity`` is that
# remaining amount -- the authoritative upper bound for a new return of the line.
# Connection page sizes are kept small to bound the GraphQL query cost (the EXCHANGE dialog runs
# this query too): ``returns(first: 10, reverse: true)`` fetches the NEWEST returns first so an open
# return on a heavily-returned order is never paged out and missed. VERIFY the real
# ``extensions.cost`` live on go-live (page sizes may need tuning). The first:10 cap is safe
# because a live (OPEN/REQUESTED) return is always among the newest and an order never accumulates
# many returns, so "has an open return" is decided correctly without a larger page.
_RETURN_CONTEXT_QUERY = (
    "query($id: ID!) { order(id: $id) { "
    "returns(first: 10, reverse: true) { nodes { id status } } "
    "returnableFulfillments(first: 5) { nodes { "
    "returnableFulfillmentLineItems(first: 20) { nodes { "
    "quantity fulfillmentLineItem { id lineItem { title variant { title } } } } } } } } }"
)
# Admin ReturnReason enum value -> Shopify ReturnReasonDefinition HANDLE. The id is resolved from
# the handle LIVE at request time (``_resolve_reason_definition_ids``), never hardcoded, because
# definition ids are store-scoped records that can be edited/deleted. Keys MUST stay in sync with
# ``app.admin.return_start.RETURN_REASONS`` (pinned by a test). Handles verified live 2026-12-23.
REASON_HANDLES: dict[str, str] = {
    "SIZE_TOO_SMALL": "too-small",
    "SIZE_TOO_LARGE": "too-big",
    "UNWANTED": "changed-my-mind",
    "NOT_AS_DESCRIBED": "item-not-as-described",
    "WRONG_ITEM": "received-the-wrong-item",
    "DEFECTIVE": "damaged-or-defective",
    "STYLE": "style",
    "COLOR": "color",
    "OTHER": "other-reason",
    "UNKNOWN": "unknown",
}

# Resolve the DISTINCT handles used on a request to their live ReturnReasonDefinition ids. A deleted
# (``deleted: true``) or missing definition is dropped, so a handle with no live id fails closed.
_RETURN_REASON_DEFINITIONS = (
    "query($handles: [String!]!, $first: Int!) { "
    "returnReasonDefinitions(handles: $handles, first: $first) { "
    "nodes { id handle deleted } } }"
)
# returnCreate records a return against fulfillment line items. Verified live 2026-12-23: the input
# is ``ReturnInput { orderId, returnLineItems: [ReturnLineItemInput] }`` and ``ReturnLineItemInput``
# carries ``returnReasonDefinitionId`` (an id, not an enum) + optional ``returnReasonNote`` -- there
# is NO ``returnReason`` enum field on the input and NO ``notifyCustomer`` field on ReturnInput, so
# neither is sent. No customer email is triggered by the mutation itself; whether Shopify emails the
# customer on a return depends on the store's notification settings (watch for this on the go-live
# test return). Records the return ONLY -- no refund, no restock.
_RETURN_CREATE = (
    "mutation($returnInput: ReturnInput!) { returnCreate(returnInput: $returnInput) { "
    "return { id status } userErrors { field message } } }"
)


def _raise_on_user_errors(node: dict[str, Any]) -> None:
    errors = node.get("userErrors") or []
    if errors:
        raise ShopifyUserError([str(e.get("message", "")) for e in errors])


def _money_from_total(total_node: Any) -> Money | None:
    """A ``Money`` from a ``{ shopMoney { amount currencyCode } }`` node, or ``None`` if absent."""
    if not isinstance(total_node, dict):
        return None
    shop = total_node.get("shopMoney")
    if not isinstance(shop, dict):
        return None
    amount = shop.get("amount")
    currency = shop.get("currencyCode")
    if amount is None or currency is None:
        return None
    return Money(amount=str(amount), currency=str(currency))


def _fmt_amount(value: Decimal) -> str:
    """Format a Decimal as a 2-dp Money string (Shopify's Money/Decimal scalar shape)."""
    return str(value.quantize(Decimal("0.01")))


def _match_calc_line(nodes: list[dict[str, Any]], variant_gid: str) -> str:
    """The single calculated line id whose variant matches ``variant_gid`` with quantity >= 1.

    Mirrors ``edit_order_variant``'s matching: no match -> ``line_not_found``; more than one ->
    ``ambiguous_line`` (two order lines share the variant, so the edit cannot target one); a match
    with no id -> ``missing_ids``. All are ``SizeEditError`` -- a self-check, distinct from a
    Shopify ``userErrors`` rejection -- raised before any mutation, so nothing is committed."""
    matches = [
        n
        for n in nodes
        if (n.get("variant") or {}).get("id") == variant_gid and int(n.get("quantity") or 0) >= 1
    ]
    if not matches:
        raise SizeEditError("line_not_found")
    if len(matches) > 1:
        raise SizeEditError("ambiguous_line")
    calc_line_id = matches[0].get("id")
    if not calc_line_id:
        raise SizeEditError("missing_ids")
    return str(calc_line_id)


def _discount_host(resulting: dict[str, int], unit_price: dict[str, Decimal]) -> str | None:
    """The calculated line id best able to host a lowering discount: the still-active line (final
    quantity > 0) with the largest subtotal (unit price x quantity), so a reasonable reduction
    fits within one line. ``None`` when no original line remains active (nothing to discount)."""
    best: str | None = None
    best_subtotal = Decimal(-1)
    for cid, qty in resulting.items():
        if qty <= 0:
            continue
        subtotal = unit_price.get(cid, Decimal(0)) * qty
        if subtotal > best_subtotal:
            best_subtotal = subtotal
            best = cid
    return best


def _totals_match(money: dict[str, Any], expected: Money) -> bool:
    if str(money.get("currencyCode", "")) != expected.currency:
        return False
    try:
        return Decimal(str(money.get("amount", ""))) == Decimal(expected.amount)
    except InvalidOperation:
        return False


def _line_items_from_node(node: dict[str, Any]) -> tuple[LineItem, ...]:
    edges = (node.get("lineItems") or {}).get("edges") or []
    items: list[LineItem] = []
    for edge in edges:
        item_node = edge.get("node") or {}
        price_node = (item_node.get("originalUnitPriceSet") or {}).get("shopMoney")
        variant = item_node.get("variant") or {}
        items.append(
            LineItem(
                title=str(item_node.get("title", "")),
                quantity=int(item_node.get("quantity") or 0),
                current_quantity=(
                    int(cq) if isinstance(cq := item_node.get("currentQuantity"), int) else None
                ),
                variant_title=variant.get("title"),
                price=(
                    Money(amount=price_node["amount"], currency=price_node["currencyCode"])
                    if price_node
                    else None
                ),
                sku=item_node.get("sku"),
                gid=item_node.get("id"),
                variant_gid=variant.get("id"),
                product_gid=(variant.get("product") or {}).get("id"),
            )
        )
    return tuple(items)


def _customer_from_node(node: dict[str, Any]) -> Customer | None:
    customer = node.get("customer")
    if not isinstance(customer, dict):
        return None
    gid = customer.get("id")
    if not isinstance(gid, str) or not gid:
        return None
    shipping = node.get("shippingAddress") or {}
    return Customer(
        gid=gid,
        first_name=customer.get("firstName"),
        last_name=customer.get("lastName"),
        email=customer.get("email"),
        phone=None,
        address_line1=shipping.get("address1"),
        address_line2=shipping.get("address2"),
        city=shipping.get("city"),
        state=shipping.get("province"),
        postal_code=shipping.get("zip"),
        country=shipping.get("country"),
        updated_at=customer.get("updatedAt"),
    )


def _fulfillments_from_node(node: dict[str, Any]) -> tuple[Fulfillment, ...]:
    # Order.fulfillments is a plain list ([Fulfillment!]!), not an edges/node connection.
    raw = node.get("fulfillments") or []
    result: list[Fulfillment] = []
    for f in raw:
        if not isinstance(f, dict):
            continue
        info_list = f.get("trackingInfo") or []
        # Keep the first tracking entry (a fulfillment rarely has more than one), matching the
        # single-tracking-per-row mirror schema.
        info = info_list[0] if info_list and isinstance(info_list[0], dict) else {}
        # events is a connection ({ nodes: [...] }); guard every level so a missing/short payload
        # (or a webhook-parsed node, which never carries it) degrades to an empty tuple.
        event_nodes = (f.get("events") or {}).get("nodes") or []
        events = tuple(
            FulfillmentEvent(
                status=str(e.get("status") or ""),
                happened_at=str(e.get("happenedAt") or ""),
            )
            for e in event_nodes
            if isinstance(e, dict)
        )
        result.append(
            Fulfillment(
                gid=str(f.get("id") or ""),
                status=f.get("status"),
                tracking_company=info.get("company"),
                tracking_number=info.get("number"),
                tracking_url=info.get("url"),
                created_at=f.get("createdAt"),
                updated_at=f.get("updatedAt"),
                delivered_at=f.get("deliveredAt"),
                display_status=f.get("displayStatus"),
                events=events,
            )
        )
    return tuple(result)


def _return_context_from_node(node: dict[str, Any]) -> ReturnContext:
    """Parse the order node of ``_RETURN_CONTEXT_QUERY`` into a ``ReturnContext``.

    Every level is guarded so a short/odd payload degrades to empty tuples rather than raising. A
    returnable line with no fulfillment-line-item id is skipped (it cannot be returned against)."""
    return_nodes = (node.get("returns") or {}).get("nodes") or []
    open_returns = tuple(
        ReturnInfo(gid=str(r.get("id") or ""), status=r.get("status"))
        for r in return_nodes
        if isinstance(r, dict) and r.get("id")
    )
    lines: list[ReturnableLineItem] = []
    fulfillment_nodes = (node.get("returnableFulfillments") or {}).get("nodes") or []
    for rf in fulfillment_nodes:
        if not isinstance(rf, dict):
            continue
        line_nodes = (rf.get("returnableFulfillmentLineItems") or {}).get("nodes") or []
        for rl in line_nodes:
            if not isinstance(rl, dict):
                continue
            fli = rl.get("fulfillmentLineItem")
            if not isinstance(fli, dict) or not fli.get("id"):
                continue
            raw_line_item = fli.get("lineItem")
            line_item: dict[str, Any] = raw_line_item if isinstance(raw_line_item, dict) else {}
            raw_variant = line_item.get("variant")
            variant: dict[str, Any] = raw_variant if isinstance(raw_variant, dict) else {}
            try:
                quantity = int(rl.get("quantity") or 0)
            except (TypeError, ValueError):
                quantity = 0
            lines.append(
                ReturnableLineItem(
                    fulfillment_line_item_gid=str(fli["id"]),
                    quantity=quantity,
                    title=str(line_item.get("title") or ""),
                    variant_title=variant.get("title"),
                )
            )
    return ReturnContext(open_returns=open_returns, returnable_line_items=tuple(lines))


def _shipping_address_from_node(node: dict[str, Any]) -> ShippingAddress | None:
    raw = node.get("shippingAddress")
    if not isinstance(raw, dict):
        return None
    return ShippingAddress(
        first_name=raw.get("firstName"),
        last_name=raw.get("lastName"),
        address1=raw.get("address1"),
        address2=raw.get("address2"),
        city=raw.get("city"),
        province=raw.get("province"),
        province_code=raw.get("provinceCode"),
        zip=raw.get("zip"),
        country_code=raw.get("countryCodeV2"),
        phone=raw.get("phone"),
        company=raw.get("company"),
    )


def _order_from_node(node: dict[str, Any]) -> Order:
    total_node = (node.get("totalPriceSet") or {}).get("shopMoney")
    outstanding_node = (node.get("totalOutstandingSet") or {}).get("shopMoney")
    outstanding = None
    if outstanding_node is not None and outstanding_node.get("amount") is not None:
        outstanding = str(outstanding_node["amount"])
    return Order(
        gid=str(node["id"]),
        name=str(node["name"]),
        email=node.get("email"),
        phone=node.get("phone"),
        shipping_phone=(node.get("shippingAddress") or {}).get("phone"),
        billing_phone=(node.get("billingAddress") or {}).get("phone"),
        financial_status=node.get("displayFinancialStatus"),
        fulfillment_status=node.get("displayFulfillmentStatus"),
        cancelled_at=node.get("cancelledAt"),
        tags=tuple(node.get("tags") or ()),
        payment_gateway_names=tuple(node.get("paymentGatewayNames") or ()),
        total=Money(str(total_node["amount"]), str(total_node["currencyCode"]))
        if total_node
        else None,
        total_outstanding=outstanding,
        customer_locale=node.get("customerLocale"),
        line_items=_line_items_from_node(node),
        customer=_customer_from_node(node),
        updated_at=node.get("updatedAt"),  # selected by ORDER_FIELDS; see the note there
        created_at=node.get("createdAt"),  # selected by ORDER_FIELDS; see the note there
        shipping_address=_shipping_address_from_node(node),
        note=node.get("note"),
        cancel_reason=node.get("cancelReason"),
        # fulfillments are fetched separately (get_order_fulfillments) and attached by the caller,
        # so a missing read_fulfillments scope can never fail the core order query.
    )


PRODUCT_FIELDS = (
    "id title handle productType tags totalInventory "
    "priceRangeV2 { minVariantPrice { amount currencyCode } }"
)


# Shopify search-syntax metacharacters, split by how they should be removed. Quotes bind
# INSIDE a word, so dropping them keeps the word whole ("women's" -> "womens"); parens, `:`
# (field prefixes like status:/title:), `*` (wildcard) and `\` (escape -- it could otherwise
# escape the closing paren of the wrapper `search_products` builds) separate terms, so they
# become a space rather than fusing two words into a nonsense token.
_QUOTE_CHARS_RE = re.compile(r"[\"']")
_UNSAFE_CHARS_RE = re.compile(r"[*:()\\]")
# Standalone boolean operators only -- "andaman" and "order" keep their letters.
_BOOLEAN_TOKEN_RE = re.compile(r"\b(?:and|or|not)\b", re.IGNORECASE)
_WHITESPACE_RE = re.compile(r"\s+")


def sanitize_product_query(query: str) -> str | None:
    """Strip Shopify search-operator syntax from a customer message, keeping the rest.

    Rejecting a whole query on the first metacharacter told customers the store had nothing
    for ordinary phrasing ("black and white saree", "women's kurti", "size: M") -- a fabricated
    negative, since a rejected query and a genuinely empty catalog search were indistinguishable
    to the caller. Sanitizing searches the safe remainder instead.

    Returns None when nothing searchable survives, so a caller can tell "your message had no
    searchable product term" apart from "searched and found nothing" (an empty list).
    """
    cleaned = _QUOTE_CHARS_RE.sub("", query)
    cleaned = _UNSAFE_CHARS_RE.sub(" ", cleaned)
    cleaned = _BOOLEAN_TOKEN_RE.sub(" ", cleaned)
    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip()
    return cleaned or None


def _product_from_node(node: dict[str, Any]) -> Product:
    price_node = (node.get("priceRangeV2") or {}).get("minVariantPrice")
    total_inventory = node.get("totalInventory")
    # None (untracked inventory) defaults to available; a real 0 means out of stock.
    available = total_inventory is None or total_inventory > 0
    return Product(
        gid=str(node["id"]),
        title=str(node["title"]),
        handle=str(node.get("handle") or ""),
        price=Money(str(price_node["amount"]), str(price_node["currencyCode"]))
        if price_node
        else None,
        available=available,
        product_type=node.get("productType"),
        tags=tuple(node.get("tags") or ()),
    )


def _variant_from_node(node: dict[str, Any]) -> ProductVariantInfo:
    return ProductVariantInfo(
        gid=str(node["id"]),
        title=str(node.get("title", "")),
        price=str(node.get("price", "")),
        selected_options=tuple(
            (str(o.get("name", "")), str(o.get("value", "")))
            for o in node.get("selectedOptions") or []
        ),
        available_for_sale=bool(node.get("availableForSale")),
    )


class ShopifyClient:
    def __init__(self, http: httpx.AsyncClient, tokens: TokenManager, settings: Settings) -> None:
        self._http = http
        self._tokens = tokens
        self._settings = settings

    @property
    def api_version(self) -> str:
        return self._settings.shopify_api_version

    @property
    def _url(self) -> str:
        s = self._settings
        return f"https://{s.shop_domain}/admin/api/{s.shopify_api_version}/graphql.json"

    async def _graphql_data_and_errors(
        self, query: str, variables: dict[str, Any] | None = None
    ) -> tuple[dict[str, Any], tuple[str, ...]]:
        """The full GraphQL round trip, returning ``(data, partial_error_codes)``.

        ``partial_error_codes`` are the ``extensions.code`` values of any top-level ``errors``
        returned ALONGSIDE a non-null ``data`` (a PARTIAL response -- e.g. a field-level
        ``ACCESS_DENIED`` that nulls just one field, which GraphQL's partial-data contract allows).
        Most callers want ``_graphql`` (which discards them, behaviour unchanged);
        ``get_return_context`` needs them so it can tell a DENIED field from one that is genuinely
        empty. A throttle, or any error returned WITHOUT data, still raises exactly as before."""
        for attempt in (1, 2):
            token = await self._tokens.get_token()
            try:
                resp = await self._http.post(
                    self._url,
                    json={"query": query, "variables": variables or {}},
                    headers={"X-Shopify-Access-Token": token},
                    timeout=self._settings.request_timeout_seconds,
                )
            except httpx.HTTPError as exc:
                raise ShopifyUnavailable("network failure talking to Shopify") from exc
            if resp.status_code == 401:
                if attempt == 1:
                    await self._tokens.force_refresh()
                    continue
                raise ShopifyAuthError("Shopify rejected the token after refresh")
            if resp.status_code >= 500:
                raise ShopifyUnavailable(f"Shopify returned HTTP {resp.status_code}")
            if resp.status_code == 429:
                raise ShopifyThrottled("Shopify throttled the request (HTTP 429)")
            if resp.status_code != 200:
                raise ShopifyUnavailable(f"Shopify returned HTTP {resp.status_code}")
            try:
                payload = resp.json()
            except (ValueError, json.JSONDecodeError) as exc:
                raise ShopifyUnavailable("non-JSON response") from exc
            errors = payload.get("errors")
            data = payload.get("data")
            codes: set[str] = set()
            if errors:
                messages = [str(e.get("message", "")) for e in errors]
                # A malformed error entry may carry ``extensions: null`` (or a non-dict), so guard
                # with ``or {}`` + an isinstance(dict) check before ``.get`` (never AttributeError).
                codes = {
                    str(ext.get("code", ""))
                    for e in errors
                    if isinstance((ext := e.get("extensions") or {}), dict)
                }
                if "THROTTLED" in codes:
                    raise ShopifyThrottled("; ".join(messages))
                if data is None:
                    raise ShopifyGraphQLError(messages, tuple(c for c in codes if c))
            if data is None:
                raise ShopifyGraphQLError(["empty response data"])
            return dict(data), tuple(c for c in codes if c)
        raise ShopifyAuthError("unreachable")  # pragma: no cover

    async def _graphql(self, query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        data, _ = await self._graphql_data_and_errors(query, variables)
        return data

    async def get_order_fulfillments(self, gid: str) -> tuple[Fulfillment, ...]:
        """Fetch ONLY an order's fulfillments (courier/tracking), fully isolated from the core
        order query.

        Reading fulfillments requires the ``read_fulfillments`` scope; when it is missing/revoked
        Shopify returns ACCESS_DENIED for the whole query. This method queries the fulfillments
        sub-tree on its own and swallows any ``ShopifyError`` (ACCESS_DENIED, throttle, outage)
        into an empty tuple, so a missing scope can NEVER take down order lookups -- it only
        silently withholds tracking. Deliberately best-effort: callers attach the result to an
        already-fetched Order.
        """
        query = f"query($id: ID!) {{ order(id: $id) {{ {FULFILLMENT_FIELDS} }} }}"
        try:
            data = await self._graphql(query, {"id": gid})
        except ShopifyError:
            return ()
        node = data.get("order")
        if not isinstance(node, dict):
            return ()
        return _fulfillments_from_node(node)

    async def get_return_context(self, gid: str) -> ReturnContext:
        """An order's existing returns + still-returnable lines, in one live read.

        AUTHORITATIVE (unlike ``get_order_fulfillments``, which swallows errors): the admin return
        gate must refuse on a failed read, never silently allow, so any ``ShopifyError`` (including
        the ACCESS_DENIED a missing ``read_returns`` scope produces) propagates to the caller. See
        ``_RETURN_CONTEXT_QUERY`` for the unverified-schema caveat. ``quantity`` on each returnable
        line is the REMAINING returnable amount (Shopify nets out already-returned/requested).

        A null ``order`` (the id does not resolve / is not visible right now) is a genuine read
        failure, NOT "no returns" -- it is raised as a ``ShopifyGraphQLError`` so a gate reading it
        is never tricked into treating an unreadable order as having no open return. The same holds
        for a null/missing ``returns`` connection on an otherwise-present order: that is a PARTIAL
        response (a field-level error, e.g. ACCESS_DENIED for ``read_returns``), never an empty
        "no returns". Both carry any partial ``errors`` codes so the caller can classify a
        missing-scope denial as ``scope_denied`` -- reported distinctly, but still FAILING CLOSED
        (never trusted as an empty "no returns")."""
        data, error_codes = await self._graphql_data_and_errors(_RETURN_CONTEXT_QUERY, {"id": gid})
        node = data.get("order")
        if not isinstance(node, dict):
            raise ShopifyGraphQLError(["return context: order not found"], error_codes)
        if not isinstance(node.get("returns"), dict):
            # The order resolved but the `returns` connection is missing/null -- a field-level
            # failure (e.g. a partial response with ACCESS_DENIED), NOT an empty result. A real
            # order with no returns is a `{nodes: []}` object, which passes this check.
            raise ShopifyGraphQLError(["return context: returns unavailable"], error_codes)
        return _return_context_from_node(node)

    async def get_product_image_url(
        self, product_gid: str, variant_gid: str | None = None
    ) -> str | None:
        """Fetch the ordered VARIANT's own image for the cod_confirmation template header,
        falling back to the product's shared featured image when the variant has no dedicated
        photo of its own -- Shopify returns a null variant image for a colour that shares the
        product's one photo (normal, not an error). Bug fix (2026-08-20): the header previously
        always came from the product's featuredImage, so every colour of a multi-colour product
        showed the same (default) photo regardless of which colour was actually ordered.

        When ``variant_gid`` is available both gids are resolved in ONE GraphQL query, so the
        existing <5s webhook-ack timeout budget is not doubled by a second round trip. When it is
        unavailable (e.g. a legacy/malformed payload with no variant_id), this falls back to the
        exact product-only query used before this fix -- a genuine regression guard, not just a
        subset of the combined query.

        Best-effort and fully isolated (same posture as ``get_order_fulfillments``): any
        ``ShopifyError`` (product/variant missing, ACCESS_DENIED, throttle, outage) or an
        image-less product/variant degrades to ``None`` so the confirmation still sends without a
        header — a Shopify hiccup must never block the customer's message (Q19a). The URL is
        validated at THIS source (``_is_shopify_image_url``: https + ``*.shopify.com`` host +
        length cap) regardless of which field it came from — the real check, since the value is
        then persisted and fetched by Meta; the downstream https-prefix checks are only
        defense-in-depth.
        """
        if variant_gid:
            query = (
                "query($vid: ID!, $pid: ID!) { "
                "productVariant(id: $vid) { image { url } } "
                "product(id: $pid) { featuredImage { url } } }"
            )
            variables: dict[str, Any] = {"vid": variant_gid, "pid": product_gid}
        else:
            query = "query($id: ID!) { product(id: $id) { featuredImage { url } } }"
            variables = {"id": product_gid}
        try:
            data = await self._graphql(query, variables)
        except ShopifyError:
            return None
        if variant_gid:
            variant_node = data.get("productVariant")
            if isinstance(variant_node, dict):
                variant_image = variant_node.get("image")
                if isinstance(variant_image, dict):
                    variant_url = variant_image.get("url")
                    if isinstance(variant_url, str) and _is_shopify_image_url(variant_url):
                        return variant_url
        node = data.get("product")
        if not isinstance(node, dict):
            return None
        image = node.get("featuredImage")
        if not isinstance(image, dict):
            return None
        url = image.get("url")
        if isinstance(url, str) and _is_shopify_image_url(url):
            return url
        return None

    async def _with_fulfillments(self, order: Order) -> Order:
        """Best-effort attach live tracking AFTER the core order fetch already succeeded.

        Skip the sub-fetch entirely for an order that cannot have fulfillments yet
        (displayFulfillmentStatus None/UNFULFILLED) -- there is nothing to fetch, so issuing
        get_order_fulfillments would be a pure-latency round trip (and, while read_fulfillments
        is not granted, a guaranteed ACCESS_DENIED). Most COD order-status questions are about
        pending/unfulfilled orders, so this removes nearly all the extra calls; only a
        (partially) fulfilled order actually queries for tracking.
        """
        if order.fulfillment_status in (None, "UNFULFILLED"):
            return order
        return replace(order, fulfillments=await self.get_order_fulfillments(order.gid))

    async def get_order(self, gid: str) -> Order | None:
        query = f"query($id: ID!) {{ node(id: $id) {{ ... on Order {{ {ORDER_FIELDS} }} }} }}"
        data = await self._graphql(query, {"id": gid})
        node = data.get("node")
        if not node:
            return None
        return await self._with_fulfillments(_order_from_node(node))

    async def find_order_by_name(self, raw_name: str) -> Order | None:
        name = normalize_order_name(raw_name)
        if re.fullmatch(r"[a-z0-9]+", name) is None:
            return None
        query = (
            f"query($q: String!) {{ orders(first: 1, query: $q) "
            f"{{ edges {{ node {{ {ORDER_FIELDS} }} }} }} }}"
        )
        data = await self._graphql(query, {"q": f"name:{name}"})
        edges = (data.get("orders") or {}).get("edges") or []
        if not edges:
            return None
        return await self._with_fulfillments(_order_from_node(edges[0]["node"]))

    async def _page_with_backoff(self, query: str, variables: dict[str, Any]) -> dict[str, Any]:
        """One backfill page, retried once after a throttle.

        Paging a year of orders spends a lot of the leaky bucket; the backfill is a one-time
        manual script, so a fixed short sleep and a single retry is enough (no jitter/backoff
        curve needed). A second throttle propagates -- the operator re-runs the script.
        """
        try:
            return await self._graphql(query, variables)
        except ShopifyThrottled:
            await asyncio.sleep(BACKFILL_THROTTLE_SLEEP_SECONDS)
            return await self._graphql(query, variables)

    async def list_orders_created_since(self, since_iso: str) -> AsyncIterator[Order]:
        """Page through every order created on or after ``since_iso`` (a date string like
        "2025-08-10"), yielding each as an ``Order``. Used only by the one-time backfill
        script -- not part of any live customer-facing read path.

        ``first: 10`` (not 50) because ORDER_FIELDS selects ``lineItems(first: 50)``: the two
        multiply, and Shopify rejects any single query over 1000 cost points with
        MAX_COST_EXCEEDED (50 x 51 = ~2550 could never run; 10 x 51 = ~510 is safe). Fulfillments
        are NOT part of ORDER_FIELDS (they are fetched by a separate isolated query), so they add
        nothing to this page's cost -- the backfill script attaches them per order afterwards.
        Every other ORDER_FIELDS caller uses first: 1/10, so this pager is the only one at risk.
        """
        query = (
            "query($q: String!, $cursor: String) { orders(first: 10, after: $cursor, "
            f"query: $q) {{ edges {{ cursor node {{ {ORDER_FIELDS} }} }} "
            "pageInfo { hasNextPage } } }"
        )
        cursor: str | None = None
        search = f"created_at:>={since_iso}"
        while True:
            data = await self._page_with_backoff(query, {"q": search, "cursor": cursor})
            connection = data.get("orders") or {}
            edges = connection.get("edges") or []
            for edge in edges:
                yield _order_from_node(edge["node"])
            if not edges or not (connection.get("pageInfo") or {}).get("hasNextPage"):
                return
            cursor = edges[-1]["cursor"]

    async def find_customer_orders_by_phone(self, phone_e164: str) -> list[Order]:
        if re.fullmatch(r"\+[1-9]\d{7,14}", phone_e164) is None:
            return []
        try:
            cust = await self._graphql(
                "query($q: String!) { customers(first: 1, query: $q) { edges { node { id } } } }",
                {"q": f"phone:{phone_e164}"},
            )
        except ShopifyGraphQLError as exc:
            if "ACCESS_DENIED" in exc.codes or any(
                "access denied" in m.lower() for m in exc.messages
            ):
                return []
            raise
        edges = (cust.get("customers") or {}).get("edges") or []
        if not edges:
            return []
        customer_id = str(edges[0]["node"]["id"]).rsplit("/", 1)[-1]
        if re.fullmatch(r"\d+", customer_id) is None:
            return []
        data = await self._graphql(
            f"query($q: String!) {{ orders(first: 10, query: $q, sortKey: CREATED_AT, "
            f"reverse: true) {{ edges {{ node {{ {ORDER_FIELDS} }} }} }} }}",
            {"q": f"customer_id:{customer_id}"},
        )
        orders = [
            _order_from_node(e["node"]) for e in (data.get("orders") or {}).get("edges") or []
        ]
        # Attach tracking best-effort AFTER the core orders resolved -- get_order_fulfillments
        # swallows a missing-scope ACCESS_DENIED, so this never fails the phone lookup.
        # Fan the (up to 10) per-order fulfillment fetches out CONCURRENTLY rather than awaiting
        # them one at a time -- a customer-facing Q&A path must not serialize 10 round trips.
        # _with_fulfillments itself skips the fetch for None/UNFULFILLED orders, so in the common
        # case (pending COD orders) most of these resolve without any extra call at all.
        return list(await asyncio.gather(*(self._with_fulfillments(o) for o in orders)))

    async def search_products(self, query: str, limit: int = 5) -> list[Product] | None:
        """Search the live catalog. ``None`` = the query had no searchable term (never
        searched); ``[]`` = searched and the catalog genuinely had no match."""
        sanitized = sanitize_product_query(query)
        if sanitized is None:
            return None
        # status:active only -- never surface a draft/archived product to a customer.
        gql_query = f"({sanitized}) AND status:active"
        data = await self._graphql(
            f"query($q: String!, $first: Int!) {{ products(first: $first, query: $q) "
            f"{{ edges {{ node {{ {PRODUCT_FIELDS} }} }} }} }}",
            {"q": gql_query, "first": limit},
        )
        edges = (data.get("products") or {}).get("edges") or []
        return [_product_from_node(e["node"]) for e in edges]

    async def get_product_variants(self, product_gid: str) -> list[ProductVariantInfo]:
        """Live variants of one product for the pre-dispatch size change.

        No stock fields are read (the catalog does not track stock in Shopify); the size-change
        decision gates only on `availableForSale`. A missing product returns `[]`. A product with
        more than 100 variants raises `ShopifyGraphQLError` -- a partial list could wrongly report a
        size as missing, so the caller must fail closed rather than offer a guess.
        """
        data = await self._graphql(
            "query($id: ID!) { product(id: $id) { id variants(first: 100) { "
            "pageInfo { hasNextPage } nodes { id title price availableForSale "
            "selectedOptions { name value } } } } }",
            {"id": product_gid},
        )
        product = data.get("product")
        if not product:
            return []
        variants = product.get("variants") or {}
        if (variants.get("pageInfo") or {}).get("hasNextPage"):
            raise ShopifyGraphQLError(["variants truncated"])
        return [_variant_from_node(n) for n in variants.get("nodes") or []]

    async def get_product_status(self, product_gid: str) -> str | None:
        """The product's publication ``status`` (ACTIVE / DRAFT / ARCHIVED), or None when the
        product is missing. Used by the admin items-edit "Add product" path to refuse adding a
        draft/archived product even if a stale/forged request references it (the search picker
        already filters to active, but the commit must re-check)."""
        data = await self._graphql(
            "query($id: ID!) { product(id: $id) { status } }", {"id": product_gid}
        )
        product = data.get("product")
        if not product:
            return None
        status = product.get("status")
        return str(status) if status is not None else None

    async def add_tags(self, auth: AuthorizedOrder, tags: Sequence[str]) -> None:
        data = await self._graphql(
            "mutation($id: ID!, $tags: [String!]!) { tagsAdd(id: $id, tags: $tags) "
            "{ userErrors { message } } }",
            {"id": auth.order.gid, "tags": list(tags)},
        )
        errors = (data.get("tagsAdd") or {}).get("userErrors") or []
        if errors:
            raise ShopifyUserError([str(e.get("message", "")) for e in errors])

    async def remove_tags(self, auth: AuthorizedOrder, tags: Sequence[str]) -> None:
        data = await self._graphql(
            "mutation($id: ID!, $tags: [String!]!) { tagsRemove(id: $id, tags: $tags) "
            "{ userErrors { message } } }",
            {"id": auth.order.gid, "tags": list(tags)},
        )
        errors = (data.get("tagsRemove") or {}).get("userErrors") or []
        if errors:
            raise ShopifyUserError([str(e.get("message", "")) for e in errors])

    async def update_shipping_address(
        self, auth: AuthorizedOrder, address: ShippingAddress
    ) -> None:
        """Overwrite the order's shipping address with ``address`` (the FULL merged address:
        ``orderUpdate`` replaces the object, so every field is sent). Takes an ``AuthorizedOrder``
        (ADR-004 mutation gate). Shopify ``userErrors`` surface as ``ShopifyGraphQLError``."""
        data = await self._graphql(
            _ORDER_UPDATE_ADDRESS,
            {
                "input": {
                    "id": auth.order.gid,
                    "shippingAddress": {
                        "address1": address.address1,
                        "address2": address.address2,
                        "city": address.city,
                        "provinceCode": address.province_code,
                        "zip": address.zip,
                        "countryCode": address.country_code,
                        "firstName": address.first_name,
                        "lastName": address.last_name,
                        "phone": address.phone,
                        "company": address.company,
                    },
                }
            },
        )
        _raise_on_user_errors(data.get("orderUpdate") or {})

    async def cancel_order(
        self,
        auth: AuthorizedOrder,
        *,
        reason: str = "CUSTOMER",
        restock: bool = True,
        refund: bool = False,
    ) -> CancelRequested:
        """Cancel ``auth.order`` via ``orderCancel``. ``notifyCustomer`` is pinned false (owner
        decision: Shopify's own customer emails stay OFF everywhere); ``refund=True`` sends
        ``refundMethod: {originalPaymentMethodsRefund: true}`` (only meaningful for a prepaid/paid
        order -- the caller gates it; omitting it still voids an authorized payment and is correct
        for COD). ``reason`` is a Shopify ``OrderCancelReason``. Returns the async job handle."""
        data = await self._graphql(
            _order_cancel_mutation(refund),
            {"orderId": auth.order.gid, "reason": reason, "restock": restock},
        )
        node = data.get("orderCancel") or {}
        errors = node.get("orderCancelUserErrors") or []
        if errors:
            raise ShopifyUserError([str(e.get("message", "")) for e in errors])
        job = node.get("job") or {}
        return CancelRequested(job_id=job.get("id"))

    async def edit_order_variant(
        self,
        auth: AuthorizedOrder,
        *,
        old_variant_gid: str,
        new_variant_gid: str,
        quantity: int,
        expected_total: Money,
    ) -> None:
        """Swap ``old_variant_gid`` for ``new_variant_gid`` on an unfulfilled order (same price,
        same quantity). Takes an ``AuthorizedOrder`` (never a bare gid) per the ADR-004 mutation
        gate. The calculated total is compared against ``expected_total`` BEFORE committing: any
        drift raises ``SizeEditError('total_changed')`` with nothing committed. A missing or
        ambiguous old line also aborts before any variant is added. Shopify ``userErrors`` surface
        as ``ShopifyGraphQLError``; the uncommitted edit session is simply abandoned.
        """
        begin = await self._graphql(_EDIT_BEGIN, {"id": auth.order.gid})
        begin_node = begin.get("orderEditBegin") or {}
        _raise_on_user_errors(begin_node)
        calc = begin_node.get("calculatedOrder") or {}
        calc_id = calc.get("id")
        if not calc_id:
            raise SizeEditError("missing_ids")
        nodes = (calc.get("lineItems") or {}).get("nodes") or []
        matches = [
            n
            for n in nodes
            if (n.get("variant") or {}).get("id") == old_variant_gid
            and int(n.get("quantity") or 0) >= 1
        ]
        if not matches:
            raise SizeEditError("line_not_found")
        if len(matches) > 1:
            raise SizeEditError("ambiguous_line")
        calc_line_id = matches[0].get("id")
        if not calc_line_id:
            raise SizeEditError("missing_ids")

        add = await self._graphql(
            _EDIT_ADD,
            {"id": calc_id, "variantId": new_variant_gid, "quantity": quantity},
        )
        _raise_on_user_errors(add.get("orderEditAddVariant") or {})

        set_qty = await self._graphql(
            _EDIT_SET_QTY,
            {"id": calc_id, "lineItemId": calc_line_id, "quantity": 0, "restock": True},
        )
        set_node = set_qty.get("orderEditSetQuantity") or {}
        _raise_on_user_errors(set_node)
        money = ((set_node.get("calculatedOrder") or {}).get("totalPriceSet") or {}).get(
            "shopMoney"
        ) or {}
        if not _totals_match(money, expected_total):
            raise SizeEditError("total_changed")

        commit = await self._graphql(
            _EDIT_COMMIT,
            {
                "id": calc_id,
                "notify": False,
                "note": "Size change confirmed by the customer on WhatsApp",
            },
        )
        _raise_on_user_errors(commit.get("orderEditCommit") or {})

    async def get_fulfillment_orders(self, gid: str) -> list[FulfillmentOrderInfo]:
        """Every fulfillment order of ``gid`` with its status (the admin Dispatch flow filters to
        the fulfillable ones). A top-level/transport error propagates typed -- a failed read must
        NOT be mistaken for "no fulfillment orders" (which would wrongly refuse a create)."""
        data = await self._graphql(_FULFILLMENT_ORDERS, {"id": gid})
        nodes = ((data.get("order") or {}).get("fulfillmentOrders") or {}).get("nodes") or []
        return [
            FulfillmentOrderInfo(gid=str(n.get("id") or ""), status=n.get("status"))
            for n in nodes
            if isinstance(n, dict) and n.get("id")
        ]

    async def create_fulfillment(
        self,
        auth: AuthorizedOrder,
        *,
        fulfillment_order_ids: Sequence[str],
        company: str,
        number: str,
        url: str | None,
    ) -> None:
        """Create a Shopify fulfillment for the given fulfillment orders with tracking, never
        notifying the customer (owner decision). ``userErrors`` surface as ``ShopifyUserError``.

        Takes an ``AuthorizedOrder`` (ADR-004 mutation gate). The ``fulfillment_order_ids`` are the
        caller-validated fulfillable fulfillment orders of ``auth.order``; omitting per-line detail
        fulfills every remaining line. A blank URL is omitted rather than sent as null."""
        tracking: dict[str, str] = {"company": company, "number": number}
        if url:
            tracking["url"] = url
        fulfillment = {
            "lineItemsByFulfillmentOrder": [
                {"fulfillmentOrderId": fo_id} for fo_id in fulfillment_order_ids
            ],
            "trackingInfo": tracking,
            "notifyCustomer": False,
        }
        data = await self._graphql(_FULFILLMENT_CREATE, {"fulfillment": fulfillment})
        _raise_on_user_errors(data.get("fulfillmentCreate") or {})

    async def update_fulfillment_tracking(
        self,
        auth: AuthorizedOrder,
        *,
        fulfillment_id: str,
        company: str,
        number: str,
        url: str | None,
    ) -> None:
        """Replace an existing fulfillment's tracking info, never notifying the customer. Takes an
        ``AuthorizedOrder`` (ADR-004). ``userErrors`` surface as ``ShopifyUserError``."""
        tracking: dict[str, str] = {"company": company, "number": number}
        if url:
            tracking["url"] = url
        data = await self._graphql(
            _FULFILLMENT_TRACKING_UPDATE,
            {
                "fulfillmentId": fulfillment_id,
                "trackingInfoInput": tracking,
                "notifyCustomer": False,
            },
        )
        _raise_on_user_errors(data.get("fulfillmentTrackingInfoUpdate") or {})

    async def mark_order_paid(self, auth: AuthorizedOrder) -> None:
        """Mark a COD / payment-pending order as paid (irreversible). Takes an ``AuthorizedOrder``
        (ADR-004). ``userErrors`` surface as ``ShopifyUserError``."""
        data = await self._graphql(_ORDER_MARK_AS_PAID, {"input": {"id": auth.order.gid}})
        _raise_on_user_errors(data.get("orderMarkAsPaid") or {})

    async def set_order_note(self, auth: AuthorizedOrder, note: str) -> None:
        """Overwrite the order's staff note with ``note`` (orderUpdate replaces it, so the caller
        passes the FULL merged note). Takes an ``AuthorizedOrder`` (ADR-004). ``userErrors`` surface
        as ``ShopifyUserError``; a top-level GraphQL error stays a ``ShopifyGraphQLError``."""
        data = await self._graphql(
            _ORDER_UPDATE_NOTE, {"input": {"id": auth.order.gid, "note": note}}
        )
        _raise_on_user_errors(data.get("orderUpdate") or {})

    async def _resolve_reason_definition_ids(self, reasons: set[str]) -> dict[str, str]:
        """Map each admin ``ReturnReason`` value to its live ``ReturnReasonDefinition`` id.

        Queries ``returnReasonDefinitions`` ONCE for the distinct handles the reasons map to
        (cost-minimal). A reason with no handle mapping, or a handle whose definition is missing or
        ``deleted: true`` in the store, FAILS CLOSED with ``ReturnReasonUnavailable`` so the caller
        never records a return against an unresolved reason. A transport/GraphQL failure of the
        lookup propagates unchanged (``ShopifyError``) -- also before any ``returnCreate``."""
        handle_by_reason: dict[str, str] = {}
        unmapped: list[str] = []
        for reason in reasons:
            handle = REASON_HANDLES.get(reason)
            if handle is None:
                unmapped.append(reason)
            else:
                handle_by_reason[reason] = handle
        if unmapped:
            raise ReturnReasonUnavailable(sorted(unmapped))

        distinct_handles = sorted(set(handle_by_reason.values()))
        data = await self._graphql(
            _RETURN_REASON_DEFINITIONS,
            {"handles": distinct_handles, "first": len(distinct_handles)},
        )
        conn = data.get("returnReasonDefinitions")
        nodes = conn.get("nodes") if isinstance(conn, dict) else None
        id_by_handle: dict[str, str] = {}
        for node in nodes or []:
            if not isinstance(node, dict) or node.get("deleted"):
                continue
            handle, node_id = node.get("handle"), node.get("id")
            if handle and node_id:
                id_by_handle[str(handle)] = str(node_id)
        missing = [h for h in distinct_handles if h not in id_by_handle]
        if missing:
            raise ReturnReasonUnavailable(sorted(missing))
        return {reason: id_by_handle[handle] for reason, handle in handle_by_reason.items()}

    async def create_return(
        self, auth: AuthorizedOrder, items: Sequence[ReturnLineItemInput]
    ) -> ReturnInfo:
        """Record a Shopify return for ``auth.order`` against the given fulfillment line items.

        Records the return ONLY -- no refund, no restock, no customer message (owner decision; the
        mutation sends no notifyCustomer -- there is no such field on ReturnInput). Takes an
        ``AuthorizedOrder`` (ADR-004 mutation gate). Each line's admin ``reason`` is resolved LIVE
        to a ``ReturnReasonDefinition`` id (``_resolve_reason_definition_ids``) BEFORE the mutation;
        an unresolvable reason raises ``ReturnReasonUnavailable`` and NO ``returnCreate`` is sent.
        ``userErrors`` surface as ``ShopifyUserError`` (safe to show); a top-level GraphQL error
        stays a ``ShopifyGraphQLError`` (never leaked). The returned ``ReturnInfo`` is Shopify's
        committed return id + status."""
        reason_ids = await self._resolve_reason_definition_ids({item.reason for item in items})
        return_line_items: list[dict[str, Any]] = []
        for item in items:
            line: dict[str, Any] = {
                "fulfillmentLineItemId": item.fulfillment_line_item_gid,
                "quantity": item.quantity,
                "returnReasonDefinitionId": reason_ids[item.reason],
            }
            if item.note:
                line["returnReasonNote"] = item.note
            return_line_items.append(line)
        data = await self._graphql(
            _RETURN_CREATE,
            {"returnInput": {"orderId": auth.order.gid, "returnLineItems": return_line_items}},
        )
        node = data.get("returnCreate") or {}
        _raise_on_user_errors(node)
        created = node.get("return") or {}
        return_id = created.get("id")
        if not return_id:
            # No userErrors AND no return id: Shopify neither rejected nor created the return (an
            # unexpected shape / silent failure). Never report success with an empty id -- raise a
            # top-level error (generic 502 upstream, text not leaked) so nothing is claimed done.
            raise ShopifyGraphQLError(["returnCreate returned no return"])
        return ReturnInfo(gid=str(return_id), status=created.get("status"))

    async def edit_order_items(
        self,
        auth: AuthorizedOrder,
        *,
        line_edits: Sequence[LineEdit],
        additions: Sequence[LineAdd],
        target_total: Money | None,
        note: str = "Order items edited by admin",
    ) -> Money | None:
        """Apply a whole admin items-edit session ATOMICALLY and return the committed total.

        Takes an ``AuthorizedOrder`` (ADR-004 mutation gate). The sequence is
        ``orderEditBegin`` -> every requested op (variant swap / quantity change / line removal /
        product addition / the single "set target total" discount or custom item) -> a FINAL
        ``orderEditCommit(notifyCustomer: false)`` (owner decision: never notify). Shopify's
        order-editing model stages every change and applies them together ONLY on commit, so a
        failure at any step before commit leaves the real order untouched: the uncommitted session
        is simply abandoned (nothing is half-written). A ``SizeEditError`` (a self-check: missing/
        ambiguous line, no line to discount) or a Shopify ``userErrors`` (``ShopifyUserError``) at
        any step propagates with nothing committed.

        Set-target-total: after the item ops, the server-computed running total is compared to
        ``target_total``. A lower target becomes a fixed-amount ``orderEditAddLineItemDiscount`` on
        the largest still-active line; a higher target becomes an ``orderEditAddCustomItem``
        "Price adjustment" line for the difference; an equal target changes nothing. No stock check
        is done at any point (owner decision 2026-12-12: the catalog is not stock-tracked).
        """
        begin = await self._graphql(_ITEMS_EDIT_BEGIN, {"id": auth.order.gid})
        begin_node = begin.get("orderEditBegin") or {}
        _raise_on_user_errors(begin_node)
        calc = begin_node.get("calculatedOrder") or {}
        calc_id = calc.get("id")
        if not calc_id:
            raise SizeEditError("missing_ids")
        nodes: list[dict[str, Any]] = (calc.get("lineItems") or {}).get("nodes") or []
        current_total = _money_from_total(calc.get("totalPriceSet"))

        # Resulting quantity + unit price per begin line, so a lowering discount can be hosted on
        # the largest still-active line after the item edits are staged.
        resulting: dict[str, int] = {}
        unit_price: dict[str, Decimal] = {}
        for n in nodes:
            cid = n.get("id")
            if not cid:
                continue
            resulting[str(cid)] = int(n.get("quantity") or 0)
            price_node = (n.get("originalUnitPriceSet") or {}).get("shopMoney") or {}
            try:
                unit_price[str(cid)] = Decimal(str(price_node.get("amount", "0")))
            except InvalidOperation:
                unit_price[str(cid)] = Decimal(0)

        for edit in line_edits:
            calc_line_id = _match_calc_line(nodes, edit.variant_gid)
            swap = edit.new_variant_gid is not None and edit.new_variant_gid != edit.variant_gid
            if swap:
                current_total = await self._items_add_variant(
                    calc_id, str(edit.new_variant_gid), edit.quantity
                )
                current_total = await self._items_set_quantity(calc_id, calc_line_id, 0)
                resulting[calc_line_id] = 0
            else:
                current_total = await self._items_set_quantity(
                    calc_id, calc_line_id, edit.quantity
                )
                resulting[calc_line_id] = edit.quantity

        for add_op in additions:
            current_total = await self._items_add_variant(
                calc_id, add_op.variant_gid, add_op.quantity
            )

        if target_total is not None:
            # A target needs a KNOWN running total to compute the delta from AND to verify against.
            # ``current_total is None`` means Shopify's latest step returned no total -- the figure
            # is unknown, so the target can neither be applied nor verified. Abort before commit
            # rather than apply/verify a target against a stale or absent total (item 1).
            if current_total is None:
                raise SizeEditError("total_unknown")
            # The target must be stated in the SAME currency as the calculated order -- a mismatch
            # would silently compare/raise across currencies. Abort before any adjustment.
            if target_total.currency != current_total.currency:
                raise SizeEditError("currency_mismatch")
            # A malformed amount (bad decimal string) is a total we cannot reason about -> a clean
            # total_unknown (router -> 422), never an uncaught InvalidOperation 500 (item 2).
            try:
                wanted = Decimal(target_total.amount)
                delta = (wanted - Decimal(current_total.amount)).quantize(Decimal("0.01"))
            except InvalidOperation as exc:
                raise SizeEditError("total_unknown") from exc
            if delta < 0:
                host = _discount_host(resulting, unit_price)
                if host is None:
                    raise SizeEditError("no_discount_target")
                # A fixed-amount line-item discount cannot exceed the host line's own subtotal;
                # Shopify would reject or clamp it, silently missing the target. Pre-check and abort
                # with a clear, user-correctable reason (router -> 422) before any mutation.
                host_subtotal = (
                    unit_price.get(host, Decimal(0)) * resulting.get(host, 0)
                ).quantize(Decimal("0.01"))
                if -delta > host_subtotal:
                    raise SizeEditError("discount_exceeds_line")
                current_total = await self._items_add_discount(
                    calc_id, host, -delta, target_total.currency
                )
            elif delta > 0:
                current_total = await self._items_add_custom(
                    calc_id, delta, target_total.currency
                )
            # Verify the staged total now lands on the target BEFORE committing. Tax/shipping
            # recomputed on top of a discount or custom line can shift the total off target; only
            # a sub-paisa rounding drift (<= 0.01) is tolerated. If the adjustment step returned no
            # total the staged figure is unknown -> total_unknown (never commit unverified). A
            # mismatch aborts nothing-committed (the session is abandoned) and names the staged vs
            # target amounts so the admin sees WHY, rather than committing a total they did not ask.
            if current_total is None:
                raise SizeEditError("total_unknown")
            try:
                staged = Decimal(current_total.amount)
            except InvalidOperation as exc:
                raise SizeEditError("total_unknown") from exc
            if current_total.currency != target_total.currency or abs(staged - wanted) > Decimal(
                "0.01"
            ):
                raise SizeEditError(
                    "total_mismatch",
                    f"(the order would total {current_total.amount} "
                    f"{current_total.currency}, not {target_total.amount} "
                    f"{target_total.currency})",
                )

        commit = await self._graphql(
            _EDIT_COMMIT, {"id": calc_id, "notify": False, "note": note}
        )
        _raise_on_user_errors(commit.get("orderEditCommit") or {})
        return current_total

    # Each step returns the calculated order's running total AFTER its mutation, or None when
    # Shopify's response carried no totalPriceSet. It is deliberately NOT falling back to the prior
    # total: a missing total means the latest figure is UNKNOWN, and the caller must treat it as
    # such (abort a targeted edit with total_unknown) rather than verify a target against a stale
    # figure and commit the wrong amount.
    async def _items_add_variant(
        self, calc_id: str, variant_gid: str, quantity: int
    ) -> Money | None:
        data = await self._graphql(
            _ITEMS_EDIT_ADD_VARIANT,
            {"id": calc_id, "variantId": variant_gid, "quantity": quantity},
        )
        node = data.get("orderEditAddVariant") or {}
        _raise_on_user_errors(node)
        return _money_from_total((node.get("calculatedOrder") or {}).get("totalPriceSet"))

    async def _items_set_quantity(
        self, calc_id: str, line_item_id: str, quantity: int
    ) -> Money | None:
        data = await self._graphql(
            _ITEMS_EDIT_SET_QTY,
            {"id": calc_id, "lineItemId": line_item_id, "quantity": quantity, "restock": True},
        )
        node = data.get("orderEditSetQuantity") or {}
        _raise_on_user_errors(node)
        return _money_from_total((node.get("calculatedOrder") or {}).get("totalPriceSet"))

    async def _items_add_discount(
        self, calc_id: str, line_item_id: str, amount: Decimal, currency: str
    ) -> Money | None:
        data = await self._graphql(
            _ITEMS_EDIT_ADD_DISCOUNT,
            {
                "id": calc_id,
                "lineItemId": line_item_id,
                "discount": {
                    "description": _PRICE_ADJUSTMENT_TITLE,
                    "fixedValue": {"amount": _fmt_amount(amount), "currencyCode": currency},
                },
            },
        )
        node = data.get("orderEditAddLineItemDiscount") or {}
        _raise_on_user_errors(node)
        return _money_from_total((node.get("calculatedOrder") or {}).get("totalPriceSet"))

    async def _items_add_custom(
        self, calc_id: str, amount: Decimal, currency: str
    ) -> Money | None:
        data = await self._graphql(
            _ITEMS_EDIT_ADD_CUSTOM,
            {
                "id": calc_id,
                "title": _PRICE_ADJUSTMENT_TITLE,
                "quantity": 1,
                "price": {"amount": _fmt_amount(amount), "currencyCode": currency},
                # A "Price adjustment" line is a pure total-delta, not a real good: no tax, no
                # shipping. Pinning both false keeps the staged total EXACTLY the delta so the
                # pre-commit total check holds (fix B).
                "taxable": False,
                "requiresShipping": False,
            },
        )
        node = data.get("orderEditAddCustomItem") or {}
        _raise_on_user_errors(node)
        return _money_from_total((node.get("calculatedOrder") or {}).get("totalPriceSet"))
