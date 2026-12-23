"""Task 15: the Confirm / Keep tap handler -- THE mutation point.

Only the deterministic Confirm tap mutates, after a fresh live re-fetch and re-check. Any failure
opens a case and says it could not be done automatically; it never claims the edit happened. The
owner size_change switch gates it a second time at tap time.
"""

import asyncio
import json
import logging

import pytest

from app.channels.copy import copy_for
from app.channels.whatsapp_sender import SendResult
from app.core import order_actions
from app.core.order_actions import dispatch_button
from app.core.size_change import encode_size_payload
from app.shopify.errors import ShopifyGraphQLError, ShopifyUnavailable, SizeEditError
from app.shopify.models import (
    LineItem,
    Money,
    Order,
    ProductVariantInfo,
    ReturnContext,
    ReturnInfo,
)
from tests.core.test_button_dispatch import (
    GID,
    OWNER,
    FakeShopify,
    Sends,
    _button,
    _container,
    _order,
)

OLD = "gid://shopify/ProductVariant/1"
NEW = "gid://shopify/ProductVariant/2"
LINE_GID = "gid://shopify/LineItem/10"
PRODUCT = "gid://shopify/Product/5"
CONFIRM = encode_size_payload(GID, LINE_GID, OLD, NEW)
KEEP = f"order:size:keep:{GID}"


def _variant(
    vid: str, size: str, *, price: str = "1099.00", available: bool = True
) -> ProductVariantInfo:
    return ProductVariantInfo(vid, size, price, (("Color", "Black"), ("Size", size)), available)


@pytest.fixture
def sends(monkeypatch: pytest.MonkeyPatch) -> Sends:
    captured = Sends()

    async def _send_text(http, cfg, to, body, timeout=20.0) -> SendResult:  # type: ignore[no-untyped-def]
        captured.texts.append((to, body))
        return SendResult(ok=True, status_code=200, wamid="w", error=None)

    async def _send_buttons(http, cfg, to, body_text, buttons, timeout=20.0) -> SendResult:  # type: ignore[no-untyped-def]
        captured.buttons.append((to, body_text, list(buttons)))
        return SendResult(ok=True, status_code=200, wamid="w", error=None)

    monkeypatch.setattr(order_actions, "send_text", _send_text)
    monkeypatch.setattr(order_actions, "send_buttons", _send_buttons)
    return captured


_VARIANTS = [_variant(OLD, "M"), _variant(NEW, "L")]


def _size_order(**kw: object) -> Order:
    line = LineItem(
        title="Kurta",
        quantity=1,
        variant_title="Black / M",
        price=Money("1099.00", "INR"),
        gid=LINE_GID,
        variant_gid=OLD,
        product_gid=PRODUCT,
    )
    from dataclasses import replace

    base = replace(
        _order(payment_gateway_names=("Cash on Delivery",), fulfillment_status="UNFULFILLED"),
        line_items=(line,),
        total=Money("1099.00", "INR"),
    )
    return replace(base, **kw)  # type: ignore[arg-type]


_CLEAR_RETURNS = ReturnContext(open_returns=(), returnable_line_items=())
_OPEN_RETURNS = ReturnContext(
    open_returns=(ReturnInfo("gid://shopify/Return/1", "OPEN"),), returnable_line_items=()
)


class SizeShopify(FakeShopify):
    def __init__(  # type: ignore[no-untyped-def]
        self,
        order,
        variants=_VARIANTS,
        *,
        edit_raises=None,
        return_ctx=_CLEAR_RETURNS,
        return_raises=None,
        **kw,
    ):
        super().__init__(order, **kw)
        self.variants = variants
        self.edit_raises = edit_raises
        self.return_ctx = return_ctx
        self.return_raises = return_raises
        self.edit_calls: list[dict] = []
        self.variant_reads: list[str] = []
        self.return_reads: list[str] = []

    async def get_product_variants(self, product_gid: str) -> list[ProductVariantInfo]:
        self.variant_reads.append(product_gid)
        return list(self.variants)

    async def get_return_context(self, gid: str) -> ReturnContext:
        self.return_reads.append(gid)
        if self.return_raises:
            raise self.return_raises
        return self.return_ctx

    async def edit_order_variant(
        self,
        auth,
        *,
        old_variant_gid,
        new_variant_gid,
        quantity,  # type: ignore[no-untyped-def]
        expected_total,
    ) -> None:
        self.edit_calls.append(
            dict(
                order=auth.order.gid,
                old=old_variant_gid,
                new=new_variant_gid,
                quantity=quantity,
                total=expected_total,
            )
        )
        if self.edit_raises:
            raise self.edit_raises


@pytest.fixture
def handovers(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    recorded: list[str] = []

    async def _hand_over(c, cfg, controls, wa_id, language, *, owner_alert_text=None) -> bool:  # type: ignore[no-untyped-def]
        recorded.append(wa_id)
        return True

    monkeypatch.setattr(order_actions, "hand_over_to_team", _hand_over)
    return recorded


async def _container_on(
    master_key: str,
    shopify: SizeShopify,
    *,
    send_mode: str = "live",
    size_change: str = "on",
    allowlist=None,
):
    c = await _container(master_key, shopify, send_mode=send_mode, allowlist=allowlist)
    await c.config.set_plain("size_change", size_change)
    return c


def _rows(c) -> list[tuple[str, str, str | None]]:  # type: ignore[no-untyped-def]
    return [(r["action"], r["result"], r["user_errors_json"]) for r in c.ingest.order_actions]


async def test_confirm_eligible_edits_tags_audits_and_confirms(
    master_key: str, sends, handovers
) -> None:
    shopify = SizeShopify(_size_order())
    c = await _container_on(master_key, shopify)
    await dispatch_button(c, _button(CONFIRM))
    assert shopify.edit_calls == [
        dict(order=GID, old=OLD, new=NEW, quantity=1, total=Money("1099.00", "INR"))
    ]
    assert shopify.add_tags_calls == [(GID, ["size-changed"])]
    assert _rows(c) == [
        ("size_change_requested", "started", None),
        ("size_change_requested", "ok", None),
    ]
    assert sends.last_text == copy_for("size_change_done", "en").format(
        order="tavas1", product="Kurta", new="L"
    )
    assert handovers == []
    assert shopify.get_calls == [GID]  # live re-fetch


async def test_non_owner_refused_no_variant_read(master_key: str, sends, handovers) -> None:
    shopify = SizeShopify(_size_order(phone="+911111111111"))
    c = await _container_on(master_key, shopify)
    await dispatch_button(c, _button(CONFIRM))
    assert sends.last_text == copy_for("not_found", "en")
    assert shopify.edit_calls == [] and shopify.variant_reads == []


async def test_tag_present_is_idempotent(master_key: str, sends, handovers) -> None:
    shopify = SizeShopify(_size_order(tags=("size-changed",)))
    c = await _container_on(master_key, shopify)
    await dispatch_button(c, _button(CONFIRM))
    assert sends.last_text == copy_for("size_change_already", "en")
    assert shopify.edit_calls == [] and c.ingest.order_actions == []


async def test_double_tap_edits_exactly_once(master_key: str, sends, handovers) -> None:
    # Sequential double tap (deterministic): the first tap edits and writes the size-changed tag
    # (the fake reflects it onto the order), so the second tap's live re-fetch hits the tag
    # idempotency guard and never edits again. EXACTLY one edit call and one `started` row.
    shopify = SizeShopify(_size_order())
    c = await _container_on(master_key, shopify)
    await dispatch_button(c, _button(CONFIRM))
    await dispatch_button(c, _button(CONFIRM, mid="m2"))
    assert len(shopify.edit_calls) == 1
    assert len([r for r in _rows(c) if r[1] == "started"]) == 1
    assert sends.last_text == copy_for("size_change_already", "en")


async def test_concurrent_double_tap_claims_and_edits_exactly_once(
    master_key: str, sends, handovers
) -> None:
    # Two CONCURRENT Confirm taps race on the atomic claim (security Medium #1). Exactly one wins
    # and edits; the loser must NOT edit, open a case, or send a failure message -- only the
    # existing already-changed outcome. Exactly one `started` row exists.
    shopify = SizeShopify(_size_order())
    c = await _container_on(master_key, shopify)
    await asyncio.gather(
        dispatch_button(c, _button(CONFIRM)),
        dispatch_button(c, _button(CONFIRM, mid="m2")),
    )
    assert len(shopify.edit_calls) == 1
    assert len([r for r in _rows(c) if r[1] == "started"]) == 1
    bodies = [b for _, b in sends.texts]
    assert copy_for("size_change_failed", "en") not in bodies
    assert (
        copy_for("size_change_done", "en").format(order="tavas1", product="Kurta", new="L")
        in bodies
    )
    assert copy_for("size_change_already", "en") in bodies
    assert handovers == []


async def test_claim_failure_fails_closed_to_a_case(
    master_key: str, sends, handovers, monkeypatch: pytest.MonkeyPatch
) -> None:
    # If the atomic claim cannot be made (e.g. the partial index is absent on an older DB), the tap
    # must fail closed: no edit, open a case -- never a silent double-edit.
    shopify = SizeShopify(_size_order())
    c = await _container_on(master_key, shopify)

    async def _boom(order_gid, actor_wa_id, source_wamid):  # type: ignore[no-untyped-def]
        raise RuntimeError("relation/index missing")

    monkeypatch.setattr(c.ingest, "claim_size_edit", _boom)
    await dispatch_button(c, _button(CONFIRM))
    assert sends.last_text == copy_for("size_change_failed", "en")
    assert handovers == [OWNER] and shopify.edit_calls == []
    action, result, detail = _rows(c)[-1]
    assert (action, result) == ("size_change_requested", "error")
    assert detail is not None and "claim_failed" in detail


async def test_committed_line_zeroed_without_tag_refuses(master_key: str, sends, handovers) -> None:
    # The edit committed but the size-changed tag write failed, so the tag idempotency guard can
    # NOT catch the re-tap. The old line now reads currentQuantity 0 -> live_lines excludes it ->
    # the "line still holds the old variant" guard refuses instead of re-editing a dead line.
    from dataclasses import replace

    zeroed = LineItem(
        title="Kurta",
        quantity=1,
        current_quantity=0,
        variant_title="Black / M",
        price=Money("1099.00", "INR"),
        gid=LINE_GID,
        variant_gid=OLD,
        product_gid=PRODUCT,
    )
    shopify = SizeShopify(replace(_size_order(), line_items=(zeroed,)))
    c = await _container_on(master_key, shopify)
    await dispatch_button(c, _button(CONFIRM))
    assert sends.last_text == copy_for("size_change_already", "en")
    assert shopify.edit_calls == [] and c.ingest.order_actions == []


async def test_fulfilled_between_offer_and_tap_is_too_late(
    master_key: str, sends, handovers
) -> None:
    shopify = SizeShopify(_size_order(fulfillment_status="FULFILLED"))
    c = await _container_on(master_key, shopify)
    await dispatch_button(c, _button(CONFIRM))
    assert sends.last_text == copy_for("size_change_too_late", "en")
    assert shopify.edit_calls == [] and handovers == [] and c.ingest.order_actions == []


async def test_cancelled_between_offer_and_tap(master_key: str, sends, handovers) -> None:
    shopify = SizeShopify(_size_order(cancelled_at="2026-12-10T00:00:00Z"))
    c = await _container_on(master_key, shopify)
    await dispatch_button(c, _button(CONFIRM))
    assert sends.last_text == copy_for("already_cancelled", "en")
    assert shopify.edit_calls == []


async def test_open_return_between_offer_and_tap_refuses_no_mutation(
    master_key: str, sends, handovers
) -> None:
    # A return was opened on the order between the size offer and the Confirm tap. The reverse rule
    # (shared classify_open_return) must refuse and perform NO edit and NO tag -- a return and a
    # size change are mutually exclusive on one order. On refusal a case is OPENED / handed off
    # (finding 2) with the OPEN-variant copy (which may say a return is already open), and an error
    # audit row (reason open_return) is written BEFORE any claim -- no claim leaked, no edit.
    shopify = SizeShopify(_size_order(), return_ctx=_OPEN_RETURNS)
    c = await _container_on(master_key, shopify)
    await dispatch_button(c, _button(CONFIRM))
    assert sends.last_text == copy_for("size_change_blocked_open_return", "en")
    assert shopify.return_reads == [GID]
    assert shopify.edit_calls == [] and shopify.add_tags_calls == []
    assert handovers == [OWNER]
    action, result, detail = _rows(c)[-1]
    assert (action, result) == ("size_change_requested", "error")
    assert detail is not None and "open_return" in detail


async def test_unavailable_return_read_refuses_no_mutation(
    master_key: str, sends, handovers
) -> None:
    # The returns read fails on a throttle/transport error (UNKNOWN state) -> fail closed: refuse
    # the size change rather than silently mutate an order that may have an open return. A case is
    # opened / handed off (finding 2) with the NEUTRAL copy -- it must NOT claim a return is open,
    # only that the size cannot be changed now. Error audit row reason return_check_unavailable.
    shopify = SizeShopify(_size_order(), return_raises=ShopifyUnavailable("returns down"))
    c = await _container_on(master_key, shopify)
    await dispatch_button(c, _button(CONFIRM))
    assert sends.last_text == copy_for("size_change_blocked_unavailable", "en")
    assert shopify.edit_calls == [] and shopify.add_tags_calls == []
    assert handovers == [OWNER]
    action, result, detail = _rows(c)[-1]
    assert (action, result) == ("size_change_requested", "error")
    assert detail is not None and "return_check_unavailable" in detail


async def test_scope_denied_return_read_refuses_no_mutation_and_records_scope_event(
    master_key: str, sends, handovers, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A missing-scope ACCESS_DENIED returns read now FAILS CLOSED (same as an unavailable read):
    # the size change is refused, NO mutation happens, and a case is opened / handed off with the
    # NEUTRAL copy (state unreadable -- it must not claim a return is open). A single durable,
    # owner-visible scope-loss event is recorded under the non-turn KIND_RETURN_SCOPE_DENIED so it
    # is traceable without polluting the turn_degraded alert.
    from app.core.health import KIND_RETURN_SCOPE_DENIED
    from app.core.health_rules import TURN_KINDS

    events: list[tuple[str, str]] = []

    async def _fake_record(c, kind, detail="", severity="error") -> None:  # type: ignore[no-untyped-def]
        events.append((kind, detail))

    monkeypatch.setattr(order_actions, "record_event", _fake_record)
    shopify = SizeShopify(
        _size_order(),
        return_raises=ShopifyGraphQLError(["returns: access denied"], ("ACCESS_DENIED",)),
    )
    c = await _container_on(master_key, shopify)
    await dispatch_button(c, _button(CONFIRM))
    assert shopify.edit_calls == [] and shopify.add_tags_calls == []
    assert sends.last_text == copy_for("size_change_blocked_unavailable", "en")
    assert handovers == [OWNER]
    action, result, detail = _rows(c)[-1]
    assert (action, result) == ("size_change_requested", "error")
    assert detail is not None and "return_check_unavailable" in detail
    assert events == [(KIND_RETURN_SCOPE_DENIED, "size_change_return_scope_denied")]
    assert KIND_RETURN_SCOPE_DENIED not in TURN_KINDS


async def test_line_gone_refuses_as_already_changed(master_key: str, sends, handovers) -> None:
    # The payload's line gid is no longer among the live lines (a different line gid) -> nothing to
    # change; no variant read, no edit, no case.
    from dataclasses import replace

    other_line = LineItem(
        title="Kurta",
        quantity=1,
        variant_title="Black / M",
        price=Money("1099.00", "INR"),
        gid="gid://shopify/LineItem/99",
        variant_gid=OLD,
        product_gid=PRODUCT,
    )
    shopify = SizeShopify(replace(_size_order(), line_items=(other_line,)))
    c = await _container_on(master_key, shopify)
    await dispatch_button(c, _button(CONFIRM))
    assert sends.last_text == copy_for("size_change_already", "en")
    assert shopify.edit_calls == [] and shopify.variant_reads == []
    assert c.ingest.order_actions == [] and handovers == []


async def test_line_variant_changed_refuses_as_already_changed(
    master_key: str, sends, handovers
) -> None:
    # The line still exists but no longer holds the OLD variant (already swapped) -> refuse.
    from dataclasses import replace

    swapped = LineItem(
        title="Kurta",
        quantity=1,
        variant_title="Black / L",
        price=Money("1099.00", "INR"),
        gid=LINE_GID,
        variant_gid=NEW,
        product_gid=PRODUCT,
    )
    shopify = SizeShopify(replace(_size_order(), line_items=(swapped,)))
    c = await _container_on(master_key, shopify)
    await dispatch_button(c, _button(CONFIRM))
    assert sends.last_text == copy_for("size_change_already", "en")
    assert shopify.edit_calls == [] and shopify.variant_reads == []


async def test_line_without_product_gid_opens_a_case(master_key: str, sends, handovers) -> None:
    from dataclasses import replace

    no_product = LineItem(
        title="Kurta",
        quantity=1,
        variant_title="Black / M",
        price=Money("1099.00", "INR"),
        gid=LINE_GID,
        variant_gid=OLD,
        product_gid=None,
    )
    shopify = SizeShopify(replace(_size_order(), line_items=(no_product,)))
    c = await _container_on(master_key, shopify)
    await dispatch_button(c, _button(CONFIRM))
    assert sends.last_text == copy_for("size_change_failed", "en")
    assert handovers == [OWNER] and shopify.edit_calls == [] and shopify.variant_reads == []
    action, result, detail = _rows(c)[-1]
    assert (action, result) == ("size_change_requested", "error")
    assert detail is not None and "no_size_option" in detail


async def test_variants_read_failure_at_the_tap_opens_a_case(
    master_key: str, sends, handovers
) -> None:
    class _VariantsBoom(SizeShopify):
        async def get_product_variants(self, product_gid: str) -> list[ProductVariantInfo]:
            self.variant_reads.append(product_gid)
            raise ShopifyUnavailable("variants down")

    shopify = _VariantsBoom(_size_order())
    c = await _container_on(master_key, shopify)
    await dispatch_button(c, _button(CONFIRM))
    assert sends.last_text == copy_for("size_change_failed", "en")
    assert handovers == [OWNER] and shopify.edit_calls == []
    action, result, detail = _rows(c)[-1]
    assert (action, result) == ("size_change_requested", "error")
    assert detail is not None and "read_failed" in detail


async def test_new_variant_missing_from_variants_opens_a_case(
    master_key: str, sends, handovers
) -> None:
    # The target (NEW) variant gid is gone from the live variants -> size_unavailable, case opened.
    shopify = SizeShopify(_size_order(), variants=[_variant(OLD, "M")])
    c = await _container_on(master_key, shopify)
    await dispatch_button(c, _button(CONFIRM))
    assert sends.last_text == copy_for("size_change_failed", "en")
    assert handovers == [OWNER] and shopify.edit_calls == []
    action, result, detail = _rows(c)[-1]
    assert (action, result) == ("size_change_requested", "error")
    assert detail is not None and "size_unavailable" in detail


async def test_prior_started_row_without_tag_says_already_changed(
    master_key: str, sends, handovers
) -> None:
    # A started/ok audit row exists for this order (a prior/concurrent edit owns the one allowed
    # attempt) but the size-changed tag is not yet on the live order. The prior-edit check must say
    # already-changed and NOT open a new case or edit -- the first attempt already owns/handled it.
    shopify = SizeShopify(_size_order())
    c = await _container_on(master_key, shopify)
    await c.ingest.record_order_action(
        GID, "size_change_requested", "+919888888888", "earlier", "started", None
    )
    await dispatch_button(c, _button(CONFIRM))
    assert sends.last_text == copy_for("size_change_already", "en")
    assert handovers == [] and shopify.edit_calls == []
    # No new row written: only the pre-seeded started row remains.
    assert _rows(c) == [("size_change_requested", "started", None)]


async def test_same_size_is_idempotent(master_key: str, sends, handovers) -> None:
    # The target variant resolves to the SAME size the line already has -> nothing to change.
    shopify = SizeShopify(_size_order(), variants=[_variant(OLD, "M"), _variant(NEW, "M")])
    c = await _container_on(master_key, shopify)
    await dispatch_button(c, _button(CONFIRM))
    assert sends.last_text == copy_for("size_change_already", "en")
    assert shopify.edit_calls == [] and c.ingest.order_actions == [] and handovers == []


async def test_decision_target_differs_from_payload_variant_opens_a_case(
    master_key: str, sends, handovers
) -> None:
    # A second in-stock variant of the requested size, same options, sorts ahead of the payload's
    # NEW variant, so the deterministic rule's chosen target gid != payload.new_variant_gid. The
    # tap must refuse to edit a variant the customer was never offered.
    other_l = "gid://shopify/ProductVariant/9"
    shopify = SizeShopify(
        _size_order(), variants=[_variant(OLD, "M"), _variant(other_l, "L"), _variant(NEW, "L")]
    )
    c = await _container_on(master_key, shopify)
    await dispatch_button(c, _button(CONFIRM))
    assert sends.last_text == copy_for("size_change_failed", "en")
    assert handovers == [OWNER] and shopify.edit_calls == []
    assert _rows(c)[-1][:2] == ("size_change_requested", "error")


async def test_stock_gone_opens_a_case(master_key: str, sends, handovers) -> None:
    shopify = SizeShopify(
        _size_order(), variants=[_variant(OLD, "M"), _variant(NEW, "L", available=False)]
    )
    c = await _container_on(master_key, shopify)
    await dispatch_button(c, _button(CONFIRM))
    assert sends.last_text == copy_for("size_change_unavailable", "en").format(new="L")
    assert handovers == [OWNER]
    assert shopify.edit_calls == []
    action, result, detail = _rows(c)[-1]
    assert (action, result) == ("size_change_requested", "error")
    assert detail is not None and "size_unavailable" in detail


async def test_price_changed_opens_a_case(master_key: str, sends, handovers) -> None:
    shopify = SizeShopify(
        _size_order(), variants=[_variant(OLD, "M"), _variant(NEW, "L", price="1299.00")]
    )
    c = await _container_on(master_key, shopify)
    await dispatch_button(c, _button(CONFIRM))
    assert sends.last_text == copy_for("size_change_failed", "en")
    assert handovers == [OWNER] and shopify.edit_calls == []
    assert _rows(c)[-1][:2] == ("size_change_requested", "error")


async def test_total_changed_aborts_and_hands_over_without_tagging(
    master_key: str, sends, handovers
) -> None:
    shopify = SizeShopify(_size_order(), edit_raises=SizeEditError("total_changed"))
    c = await _container_on(master_key, shopify)
    await dispatch_button(c, _button(CONFIRM))
    assert sends.last_text == copy_for("size_change_failed", "en")
    assert handovers == [OWNER]
    assert shopify.add_tags_calls == []
    assert _rows(c) == [
        ("size_change_requested", "started", None),
        ("size_change_requested", "error", json.dumps({"reason": "total_changed"})),
    ]


async def test_graphql_error_records_structured_detail(master_key: str, sends, handovers) -> None:
    shopify = SizeShopify(_size_order(), edit_raises=ShopifyGraphQLError(["Cannot edit"], ("X",)))
    c = await _container_on(master_key, shopify)
    await dispatch_button(c, _button(CONFIRM))
    assert sends.last_text == copy_for("size_change_failed", "en")
    assert handovers == [OWNER]
    detail = _rows(c)[-1][2]
    assert detail is not None and "Cannot edit" in detail and "X" in detail


async def test_transport_error_records_none_detail(master_key: str, sends, handovers) -> None:
    shopify = SizeShopify(_size_order(), edit_raises=ShopifyUnavailable("boom"))
    c = await _container_on(master_key, shopify)
    await dispatch_button(c, _button(CONFIRM))
    assert sends.last_text == copy_for("size_change_failed", "en")
    assert handovers == [OWNER]
    assert _rows(c)[-1] == ("size_change_requested", "error", None)


async def test_tag_failure_after_a_successful_edit_still_confirms(
    master_key: str, sends, handovers
) -> None:
    shopify = SizeShopify(_size_order(), add_tags_raises=ShopifyUnavailable("tag down"))
    c = await _container_on(master_key, shopify)
    await dispatch_button(c, _button(CONFIRM))
    assert sends.last_text == copy_for("size_change_done", "en").format(
        order="tavas1", product="Kurta", new="L"
    )
    assert _rows(c)[-1][:2] == ("size_change_requested", "ok")
    assert handovers == []


async def test_transport_error_during_commit_alerts_owner_to_verify(
    master_key: str, sends, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A transport error (timeout) has an UNKNOWN outcome -- the owner must be told to verify the
    # order in Shopify admin rather than assume it did or did not apply.
    owner_texts: list[str | None] = []

    async def _hand_over(c, cfg, controls, wa_id, language, *, owner_alert_text=None) -> bool:  # type: ignore[no-untyped-def]
        owner_texts.append(owner_alert_text)
        return True

    monkeypatch.setattr(order_actions, "hand_over_to_team", _hand_over)
    shopify = SizeShopify(_size_order(), edit_raises=ShopifyUnavailable("timeout"))
    c = await _container_on(master_key, shopify)
    await dispatch_button(c, _button(CONFIRM))
    assert len(owner_texts) == 1 and owner_texts[0] is not None
    assert "Shopify admin" in owner_texts[0] and "UNKNOWN" in owner_texts[0]
    assert "tavas1" in owner_texts[0]
    assert sends.last_text == copy_for("size_change_failed", "en")
    # Fail closed: the started row stays so a retry is blocked; nothing re-fetches/retries.
    assert _rows(c) == [
        ("size_change_requested", "started", None),
        ("size_change_requested", "error", None),
    ]
    assert shopify.get_calls == [GID]


async def test_graphql_error_during_commit_uses_standard_owner_alert(
    master_key: str, sends, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A GraphQL userError means the edit definitely did NOT commit -> standard owner alert (None
    # override), not the unknown-outcome text.
    owner_texts: list[str | None] = []

    async def _hand_over(c, cfg, controls, wa_id, language, *, owner_alert_text=None) -> bool:  # type: ignore[no-untyped-def]
        owner_texts.append(owner_alert_text)
        return True

    monkeypatch.setattr(order_actions, "hand_over_to_team", _hand_over)
    shopify = SizeShopify(_size_order(), edit_raises=ShopifyGraphQLError(["Cannot edit"], ("X",)))
    c = await _container_on(master_key, shopify)
    await dispatch_button(c, _button(CONFIRM))
    assert owner_texts == [None]
    assert sends.last_text == copy_for("size_change_failed", "en")


async def test_unexpected_error_after_started_opens_a_case(
    master_key: str, sends, handovers
) -> None:
    # A non-Shopify exception from the edit (a bug, not a known failure) must be audited and open a
    # case -- not fall through to dispatch_button's silent catch-all. The started row remains.
    shopify = SizeShopify(_size_order(), edit_raises=RuntimeError("unexpected boom"))
    c = await _container_on(master_key, shopify)
    await dispatch_button(c, _button(CONFIRM))
    assert sends.last_text == copy_for("size_change_failed", "en")
    assert handovers == [OWNER]
    rows = _rows(c)
    assert rows[0] == ("size_change_requested", "started", None)
    assert rows[-1][:2] == ("size_change_requested", "error")
    assert rows[-1][2] is not None and "unexpected_error" in rows[-1][2]


async def test_ok_audit_failure_after_commit_still_confirms(
    master_key: str, sends, handovers, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Post-commit bookkeeping is best-effort: if the `ok` audit write fails AFTER a committed edit,
    # the customer still gets size_change_done (never a failure message after a committed edit).
    shopify = SizeShopify(_size_order())
    c = await _container_on(master_key, shopify)
    original = c.ingest.record_order_action

    async def _raise_on_ok(order_gid, action, actor, src, result, errs):  # type: ignore[no-untyped-def]
        if result == "ok":
            raise RuntimeError("audit db down")
        await original(order_gid, action, actor, src, result, errs)

    monkeypatch.setattr(c.ingest, "record_order_action", _raise_on_ok)
    await dispatch_button(c, _button(CONFIRM))
    assert sends.last_text == copy_for("size_change_done", "en").format(
        order="tavas1", product="Kurta", new="L"
    )
    assert shopify.edit_calls and shopify.add_tags_calls == [(GID, ["size-changed"])]
    assert handovers == []


async def test_missing_total_hands_over(master_key: str, sends, handovers) -> None:
    shopify = SizeShopify(_size_order(total=None))
    c = await _container_on(master_key, shopify)
    await dispatch_button(c, _button(CONFIRM))
    assert sends.last_text == copy_for("size_change_failed", "en")
    assert handovers == [OWNER] and shopify.edit_calls == []


async def test_keep_tap(master_key: str, sends, handovers) -> None:
    shopify = SizeShopify(_size_order())
    c = await _container_on(master_key, shopify)
    await dispatch_button(c, _button(KEEP))
    assert sends.last_text == copy_for("size_change_kept", "en")
    assert shopify.edit_calls == [] and c.ingest.order_actions == [] and handovers == []


async def test_keep_tap_after_tag_present_says_already_changed(
    master_key: str, sends, handovers
) -> None:
    # The change already landed (order carries the size-changed tag); a Keep tap must not claim
    # "your order stays exactly as it is" -- it says the size was already changed.
    shopify = SizeShopify(_size_order(tags=("size-changed",)))
    c = await _container_on(master_key, shopify)
    await dispatch_button(c, _button(KEEP))
    assert sends.last_text == copy_for("size_change_already", "en")
    assert shopify.edit_calls == [] and c.ingest.order_actions == [] and handovers == []


async def test_confirm_payload_for_a_different_order_resolves_to_not_found(
    master_key: str, sends, handovers
) -> None:
    # A confirm payload naming an order the sender does not own. The resolved gid IS the payload's
    # own order gid (there is no separate gid to mismatch -- that branch is dead and removed), so
    # resolve_by_gid returns None for the unknown order and the tap refuses with not_found.
    other = encode_size_payload("gid://shopify/Order/999", LINE_GID, OLD, NEW)
    shopify = SizeShopify(_size_order())
    c = await _container_on(master_key, shopify)
    await dispatch_button(c, _button(other))
    assert sends.last_text == copy_for("not_found", "en")
    assert shopify.edit_calls == []


async def test_switch_off_refuses_to_mutate(master_key: str, sends, handovers) -> None:
    shopify = SizeShopify(_size_order())
    c = await _container_on(master_key, shopify, size_change="off")
    await dispatch_button(c, _button(CONFIRM))
    assert sends.last_text == copy_for("size_change_failed", "en")
    assert handovers == [OWNER] and shopify.edit_calls == []
    action, result, detail = _rows(c)[-1]
    assert (action, result) == ("size_change_requested", "error")
    assert detail is not None and "disabled" in detail


async def test_shadow_mode_no_edit_no_reply(master_key: str, sends, handovers) -> None:
    shopify = SizeShopify(_size_order())
    c = await _container_on(master_key, shopify, send_mode="shadow")
    await dispatch_button(c, _button(CONFIRM))
    assert shopify.edit_calls == [] and sends.texts == [] and sends.buttons == []


async def test_no_secret_in_logs_on_a_failing_edit(
    master_key: str, sends, handovers, caplog: pytest.LogCaptureFixture
) -> None:
    shopify = SizeShopify(_size_order(), edit_raises=ShopifyUnavailable("boom"))
    c = await _container_on(master_key, shopify)
    with caplog.at_level(logging.DEBUG, logger="app.core.order_actions"):
        await dispatch_button(c, _button(CONFIRM))
    assert "tok" not in caplog.text and "shpat_" not in caplog.text
    assert "ShopifyUnavailable" in caplog.text
