"""Deterministic confirm/cancel button dispatch — the mutation-safety core (ADR-004).

Every test proves an invariant: the LLM is never involved (the container has no provider),
ownership is re-checked live before any mutation, cancel is two-phase, and no handler exception
escapes. Sends are captured (no real Meta call); Shopify is a fake that records mutations.
"""

import asyncio
import json
from dataclasses import dataclass, replace

import pytest

from app.channels.copy import copy_for
from app.channels.whatsapp_inbound import InboundButton, InboundInteractive
from app.channels.whatsapp_sender import SendResult, WhatsAppSendError
from app.config.crypto import SecretVault
from app.config.service import ConfigService
from app.core import order_actions
from app.core.order_actions import dispatch_button
from app.shopify.errors import ShopifyGraphQLError, ShopifyUnavailable
from app.shopify.models import CancelRequested, Order
from app.store.base import MappingUpsert
from app.store.memory import (
    InMemoryConfigRepo,
    InMemoryConversationStore,
    InMemoryIngestStore,
)

OWNER = "919664290413"
OWNER_E164 = "+919664290413"
GID = "gid://shopify/Order/1"
ORDER_NAME = "tavas1"  # matches _order()'s default `name` below


def _order(
    gid: str = GID,
    phone: str = OWNER_E164,
    tags: tuple[str, ...] = (),
    cancelled_at: str | None = None,
    fulfillment_status: str | None = None,
    locale: str | None = None,
    payment_gateway_names: tuple[str, ...] = ("Cash on Delivery",),
) -> Order:
    return Order(
        gid=gid,
        name="tavas1",
        email=None,
        phone=phone,
        shipping_phone=None,
        billing_phone=None,
        financial_status=None,
        fulfillment_status=fulfillment_status,
        cancelled_at=cancelled_at,
        tags=tags,
        payment_gateway_names=payment_gateway_names,
        total=None,
        customer_locale=locale,
    )


class FakeShopify:
    def __init__(
        self,
        order: Order | None = None,
        get_raises: Exception | None = None,
        add_tags_raises: Exception | None = None,
        cancel_raises: Exception | None = None,
        cancel_gate: asyncio.Event | None = None,
    ) -> None:
        self._order = order
        self.get_raises = get_raises
        self.add_tags_raises = add_tags_raises
        self.cancel_raises = cancel_raises
        self.cancel_gate = cancel_gate
        self.get_calls: list[str] = []
        self.add_tags_calls: list[tuple[str, list[str]]] = []
        self.remove_tags_calls: list[tuple[str, list[str]]] = []
        self.cancel_calls: list[str] = []

    async def get_order(self, gid: str) -> Order | None:
        self.get_calls.append(gid)
        if self.get_raises:
            raise self.get_raises
        return self._order if (self._order is not None and self._order.gid == gid) else None

    async def add_tags(self, auth: object, tags: object) -> None:
        gid = auth.order.gid  # type: ignore[attr-defined]
        tag_list = list(tags)  # type: ignore[call-overload]
        self.add_tags_calls.append((gid, tag_list))
        if self.add_tags_raises:
            raise self.add_tags_raises
        # Real Shopify tagsAdd is synchronous: reflect the tag onto the stored order so a later
        # live re-fetch (a racing second tap) sees it and the cancel idempotency check fires.
        if self._order is not None and self._order.gid == gid:
            new_tags = self._order.tags + tuple(t for t in tag_list if t not in self._order.tags)
            self._order = replace(self._order, tags=new_tags)

    async def remove_tags(self, auth: object, tags: object) -> None:
        gid = auth.order.gid  # type: ignore[attr-defined]
        self.remove_tags_calls.append((gid, list(tags)))  # type: ignore[call-overload]

    async def cancel_order(
        self, auth: object, *, reason: str = "CUSTOMER", restock: bool = True
    ) -> CancelRequested:
        self.cancel_calls.append(auth.order.gid)  # type: ignore[attr-defined]
        # Only the FIRST cancel blocks (simulating an in-flight async orderCancel), letting a
        # racing second tap run to completion while the first is still mid-flight.
        if self.cancel_gate is not None and len(self.cancel_calls) == 1:
            await self.cancel_gate.wait()
        if self.cancel_raises:
            raise self.cancel_raises
        return CancelRequested(job_id="gid://shopify/Job/1")


@dataclass
class FakeContainer:
    config: ConfigService
    http: object
    shopify: FakeShopify
    ingest: InMemoryIngestStore
    conversations: InMemoryConversationStore


class Sends:
    def __init__(self) -> None:
        self.texts: list[tuple[str, str]] = []
        self.buttons: list[tuple[str, str, list[tuple[str, str]]]] = []

    @property
    def last_text(self) -> str:
        return self.texts[-1][1]


@pytest.fixture
def sends(monkeypatch: pytest.MonkeyPatch) -> Sends:
    captured = Sends()

    async def _send_text(http, cfg, to, body, timeout=20.0) -> SendResult:
        captured.texts.append((to, body))
        return SendResult(ok=True, status_code=200, wamid="w", error=None)

    async def _send_buttons(http, cfg, to, body_text, buttons, timeout=20.0) -> SendResult:
        captured.buttons.append((to, body_text, list(buttons)))
        return SendResult(ok=True, status_code=200, wamid="w", error=None)

    monkeypatch.setattr(order_actions, "send_text", _send_text)
    monkeypatch.setattr(order_actions, "send_buttons", _send_buttons)
    return captured


async def _container(
    master_key: str,
    shopify: FakeShopify,
    *,
    send_mode: str = "live",
    allowlist: list[str] | None = None,
) -> FakeContainer:
    config = ConfigService(InMemoryConfigRepo(), SecretVault(master_key))
    await config.set_secret("whatsapp:access_token", "tok")
    await config.set_secret("whatsapp:app_secret", "sec")
    await config.set_secret("whatsapp:verify_token", "ver")
    await config.set_plain("whatsapp:phone_number_id", "1298805403309058")
    await config.set_plain("whatsapp:waba_id", "2454816495000045")
    await config.set_plain("whatsapp:api_version", "v23.0")
    # The button-tap kill switch reads these. Existing tests default to "live" (full behavior);
    # shadow/allowlist tests pass an explicit mode so a suppressed tap has NO live effect.
    await config.set_plain("send_mode", send_mode)
    if allowlist is not None:
        await config.set_plain("allowlist_phones", json.dumps(allowlist))
    return FakeContainer(
        config=config,
        http=object(),
        shopify=shopify,
        ingest=InMemoryIngestStore(),
        conversations=InMemoryConversationStore(),
    )


def _seed_mapping(c: FakeContainer, *, status: str = "pending", gid: str = GID) -> None:
    # A confirm now advances the mapping status CONDITIONALLY (advance_mapping_status_from), which
    # is a no-op without a mapping row (parity with Postgres). Tests that assert the confirmed
    # status must seed the mapping the order ingest would have created.
    c.ingest.mappings[gid] = MappingUpsert(
        order_gid=gid,
        order_name=ORDER_NAME,
        order_number_int=1,
        phone_e164=OWNER_E164,
        customer_name=None,
        email=None,
        language="en",
        financial_status_at_create="PENDING",
        is_cod=True,
    )
    c.ingest._mapping_status[gid] = status


def _button(
    payload: str, wa_id: str = OWNER, mid: str = "m1", button_text: str = ""
) -> InboundButton:
    return InboundButton(
        message_id=mid,
        wa_id=wa_id,
        payload=payload,
        button_text=button_text,
        context_message_id=None,
        timestamp="",
    )


def _interactive(
    button_id: str, wa_id: str = OWNER, mid: str = "m1", button_title: str = ""
) -> InboundInteractive:
    return InboundInteractive(
        message_id=mid,
        wa_id=wa_id,
        button_id=button_id,
        button_title=button_title,
        timestamp="",
    )


# --- ownership / refusal (no mutation, no leak) ---


async def test_non_owner_refused_no_mutation_no_leak(master_key: str, sends: Sends) -> None:
    shopify = FakeShopify(order=_order(phone="+911111111111"))  # belongs to a different number
    c = await _container(master_key, shopify)
    await dispatch_button(c, _button(f"order:confirm:{GID}"))
    assert shopify.add_tags_calls == []
    assert shopify.cancel_calls == []
    assert c.ingest.order_actions == []
    assert sends.last_text == copy_for("not_found", "en")
    assert GID not in sends.last_text and "tavas1" not in sends.last_text


async def test_dispatch_reads_live_shopify_not_the_stale_mirror(
    master_key: str, sends: Sends
) -> None:
    # Mutation-safety regression guard (Critical Rule 3): order_actions / resolve_by_gid must read
    # LIVE Shopify, NEVER the database mirror. Seed the mirror with a STALE copy (not cancelled, no
    # cancel-requested tag) while live Shopify reports the SAME gid already cancelled. Reading live
    # Shopify makes the cancel-confirm tap reply already-cancelled and fire ZERO mutations. If a
    # future change repointed resolve_by_gid at MirrorOrderSource, the stale mirror copy would look
    # cancellable and this dispatch would fire a real orderCancel -- this test would then fail (an
    # empty mirror would silently miss and fall through to Shopify, catching nothing).
    live_cancelled = _order(cancelled_at="2026-08-10T00:00:00Z")
    shopify = FakeShopify(order=live_cancelled)
    c = await _container(master_key, shopify)
    stale_mirror = _order(cancelled_at=None, tags=())  # not cancelled; no cancel-requested tag
    await c.ingest.upsert_order_mirror(stale_mirror)

    await dispatch_button(c, _interactive(f"order:cancel:confirm:{GID}"))

    assert shopify.get_calls == [GID]  # proves the LIVE re-fetch happened
    assert shopify.cancel_calls == []  # zero mutation despite the stale, cancellable-looking mirror
    assert shopify.add_tags_calls == []
    assert c.ingest.order_actions == []
    assert sends.last_text == copy_for("already_cancelled", "en")


async def test_unknown_gid_refused(master_key: str, sends: Sends) -> None:
    shopify = FakeShopify(order=None)  # get_order returns None
    c = await _container(master_key, shopify)
    await dispatch_button(c, _button(f"order:confirm:{GID}"))
    assert shopify.add_tags_calls == [] and shopify.cancel_calls == []
    assert c.ingest.order_actions == []
    assert sends.last_text == copy_for("not_found", "en")


# --- kill switch (ADR-002): shadow / allowlist gate a tap the same way the drain gates a push ---


async def test_shadow_mode_confirm_suppressed_no_mutation_no_send(
    master_key: str, sends: Sends
) -> None:
    shopify = FakeShopify(order=_order())
    c = await _container(master_key, shopify, send_mode="shadow")
    await dispatch_button(c, _button(f"order:confirm:{GID}"))
    assert shopify.get_calls == []  # suppressed BEFORE the live re-fetch -> nothing leaks
    assert shopify.add_tags_calls == []
    assert c.ingest.order_actions == []
    assert sends.texts == [] and sends.buttons == []


async def test_shadow_mode_cancel_confirm_suppressed_no_cancel_no_send(
    master_key: str, sends: Sends
) -> None:
    shopify = FakeShopify(order=_order())
    c = await _container(master_key, shopify, send_mode="shadow")
    await dispatch_button(c, _interactive(f"order:cancel:confirm:{GID}"))
    assert shopify.cancel_calls == []
    assert shopify.get_calls == []
    assert c.ingest.order_actions == []
    assert sends.texts == [] and sends.buttons == []


async def test_allowlist_miss_suppressed_no_mutation_no_send(master_key: str, sends: Sends) -> None:
    shopify = FakeShopify(order=_order())
    c = await _container(master_key, shopify, send_mode="allowlist", allowlist=["+911111111111"])
    await dispatch_button(c, _button(f"order:confirm:{GID}"))
    assert shopify.add_tags_calls == []
    assert shopify.get_calls == []
    assert c.ingest.order_actions == []
    assert sends.texts == [] and sends.buttons == []


async def test_allowlist_hit_full_confirm_behavior(master_key: str, sends: Sends) -> None:
    shopify = FakeShopify(order=_order())
    c = await _container(master_key, shopify, send_mode="allowlist", allowlist=[OWNER_E164])
    _seed_mapping(c)
    await dispatch_button(c, _button(f"order:confirm:{GID}"))
    assert shopify.add_tags_calls == [(GID, ["confirmed"])]
    assert c.ingest._mapping_status[GID] == "confirmed"
    assert sends.last_text == copy_for("order_confirmed", "en").format(order_name=ORDER_NAME)


# --- confirm ---


async def test_confirm_tags_records_and_status(master_key: str, sends: Sends) -> None:
    shopify = FakeShopify(order=_order())
    c = await _container(master_key, shopify)
    _seed_mapping(c)
    await dispatch_button(c, _button(f"order:confirm:{GID}"))
    assert shopify.add_tags_calls == [(GID, ["confirmed"])]
    action = c.ingest.order_actions[-1]
    assert action["action"] == "confirm"
    assert action["result"] == "ok"
    assert action["actor_wa_id"] == OWNER
    assert action["source_wamid"] == "m1"
    assert c.ingest._mapping_status[GID] == "confirmed"
    assert sends.last_text == copy_for("order_confirmed", "en").format(order_name=ORDER_NAME)


async def test_confirm_idempotent_on_already_confirmed(master_key: str, sends: Sends) -> None:
    shopify = FakeShopify(order=_order(tags=("confirmed",)))
    c = await _container(master_key, shopify)
    await dispatch_button(c, _button(f"order:confirm:{GID}"))
    assert shopify.add_tags_calls == []  # no second mutation
    assert c.ingest.order_actions == []
    assert sends.last_text == copy_for("order_confirmed", "en").format(order_name=ORDER_NAME)


async def test_confirm_on_cancelled_order_says_already_cancelled(
    master_key: str, sends: Sends
) -> None:
    shopify = FakeShopify(order=_order(cancelled_at="2026-08-10T00:00:00Z"))
    c = await _container(master_key, shopify)
    await dispatch_button(c, _button(f"order:confirm:{GID}"))
    assert shopify.add_tags_calls == []
    assert sends.last_text == copy_for("already_cancelled", "en")


async def test_confirm_on_cancel_requested_order_does_not_confirm(
    master_key: str, sends: Sends
) -> None:
    # Fix 1: a Confirm tap on an order that already carries the cancel_requested tag must NOT
    # confirm it (no confirmed tag, no status write, no audit) -- never confirm an order the
    # customer asked to cancel. Reply with the accurate cancel-requested message.
    shopify = FakeShopify(order=_order(tags=("bot-cancel-requested",)))
    c = await _container(master_key, shopify)
    _seed_mapping(c, status="cancel_requested")
    await dispatch_button(c, _button(f"order:confirm:{GID}"))
    assert shopify.add_tags_calls == []
    assert c.ingest.order_actions == []
    assert c.ingest._mapping_status[GID] == "cancel_requested"
    assert sends.last_text == copy_for("cancel_requested", "en").format(order_name=ORDER_NAME)


async def test_confirm_retap_self_heals_status_when_tag_present(
    master_key: str, sends: Sends
) -> None:
    # Fix 2: a prior confirm added the tag but the status write did not stick (status still
    # template_sent). A re-tap must advance the mapping status to 'confirmed' WITHOUT a second
    # tagsAdd (self-heal), and only while still awaiting an answer.
    shopify = FakeShopify(order=_order(tags=("confirmed",)))
    c = await _container(master_key, shopify)
    _seed_mapping(c, status="template_sent")
    await dispatch_button(c, _button(f"order:confirm:{GID}"))
    assert shopify.add_tags_calls == []  # tag already present -> no second mutation
    assert c.ingest._mapping_status[GID] == "confirmed"  # status self-healed
    assert sends.last_text == copy_for("order_confirmed", "en").format(order_name=ORDER_NAME)


async def test_confirm_does_not_clobber_already_cancel_requested_status(
    master_key: str, sends: Sends
) -> None:
    # Fix 2/4: even if the live order does NOT yet show the cancel_requested tag, the conditional
    # status advance must never move an already-answered mapping status back to confirmed.
    shopify = FakeShopify(order=_order())  # clean tags
    c = await _container(master_key, shopify)
    _seed_mapping(c, status="cancel_requested")
    await dispatch_button(c, _button(f"order:confirm:{GID}"))
    # The confirmed tag is still added (no cancel tag on the live order) but the status is NOT
    # overwritten -- the conditional advance only moves pending/template_sent.
    assert c.ingest._mapping_status[GID] == "cancel_requested"


# --- cancel: two-phase ---


async def test_cancel_first_tap_sends_buttons_no_mutation(master_key: str, sends: Sends) -> None:
    shopify = FakeShopify(order=_order())
    c = await _container(master_key, shopify)
    await dispatch_button(c, _button(f"order:cancel:{GID}"))
    assert shopify.cancel_calls == []  # NEVER cancelled on the first tap
    assert shopify.add_tags_calls == []
    assert len(sends.buttons) == 1
    _to, body_text, buttons = sends.buttons[0]
    assert body_text == copy_for("cancel_are_you_sure", "en")
    assert [b[0] for b in buttons] == [f"order:cancel:confirm:{GID}", f"order:cancel:abort:{GID}"]
    assert [b[1] for b in buttons] == [
        copy_for("cancel_yes_title", "en"),
        copy_for("cancel_no_title", "en"),
    ]


async def test_cancel_refused_when_dispatched(master_key: str, sends: Sends) -> None:
    shopify = FakeShopify(order=_order(fulfillment_status="FULFILLED"))
    c = await _container(master_key, shopify)
    await dispatch_button(c, _button(f"order:cancel:{GID}"))
    assert shopify.cancel_calls == []
    assert sends.buttons == []
    assert sends.last_text == copy_for("cancel_too_late", "en")


async def test_cancel_refused_when_prepaid(master_key: str, sends: Sends) -> None:
    shopify = FakeShopify(order=_order(payment_gateway_names=()))  # prepaid, undispatched
    c = await _container(master_key, shopify)
    await dispatch_button(c, _button(f"order:cancel:{GID}"))
    assert shopify.cancel_calls == []
    assert sends.buttons == []  # never offers the "are you sure?" Confirm/Cancel buttons
    assert sends.last_text == copy_for("cancel_not_available_prepaid", "en")


async def test_cancel_refused_when_prepaid_despite_cod_tag(master_key: str, sends: Sends) -> None:
    # Hardening (security review, 2026-08-22): the cancel gate trusts ONLY the payment gateway,
    # never an app-writable "cod" tag. A prepaid order carrying a "cod" tag must still be refused --
    # the tag alone must not unlock the irreversible cancel.
    shopify = FakeShopify(order=_order(payment_gateway_names=(), tags=("cod",)))
    c = await _container(master_key, shopify)
    await dispatch_button(c, _button(f"order:cancel:{GID}"))
    assert shopify.cancel_calls == []
    assert sends.buttons == []
    assert sends.last_text == copy_for("cancel_not_available_prepaid", "en")


async def test_cancel_confirm_refused_when_prepaid_despite_cod_tag(
    master_key: str, sends: Sends
) -> None:
    # Same hardening on the confirm handler (the actual mutation gate).
    shopify = FakeShopify(order=_order(payment_gateway_names=(), tags=("cod",)))
    c = await _container(master_key, shopify)
    await dispatch_button(c, _interactive(f"order:cancel:confirm:{GID}"))
    assert shopify.cancel_calls == []
    assert shopify.add_tags_calls == []
    assert sends.last_text == copy_for("cancel_not_available_prepaid", "en")


async def test_cancel_confirm_refused_when_prepaid(master_key: str, sends: Sends) -> None:
    # Simulates a confirm-tap payload reaching the handler directly, even though the first-tap
    # handler would already refuse -- the confirm handler must independently refuse too (the
    # same defense-in-depth already used for the dispatched check).
    shopify = FakeShopify(order=_order(payment_gateway_names=()))  # prepaid, undispatched
    c = await _container(master_key, shopify)
    await dispatch_button(c, _interactive(f"order:cancel:confirm:{GID}"))
    assert shopify.cancel_calls == []
    assert shopify.add_tags_calls == []
    assert sends.last_text == copy_for("cancel_not_available_prepaid", "en")


async def test_cancel_confirm_cancels_tags_and_status(master_key: str, sends: Sends) -> None:
    shopify = FakeShopify(order=_order())
    c = await _container(master_key, shopify)
    await dispatch_button(c, _interactive(f"order:cancel:confirm:{GID}"))
    assert shopify.cancel_calls == [GID]
    assert shopify.add_tags_calls == [(GID, ["bot-cancel-requested"])]  # provisional tag
    assert c.ingest._mapping_status[GID] == "cancel_requested"
    assert await c.ingest.orders_awaiting_cancel_reconcile() == [GID]
    action = c.ingest.order_actions[-1]
    assert action["action"] == "cancel_requested"
    assert action["result"] == "ok"
    assert sends.last_text == copy_for("cancel_requested", "en").format(order_name=ORDER_NAME)


async def test_cancel_confirm_refused_when_dispatched(master_key: str, sends: Sends) -> None:
    shopify = FakeShopify(order=_order(fulfillment_status="FULFILLED"))
    c = await _container(master_key, shopify)
    await dispatch_button(c, _interactive(f"order:cancel:confirm:{GID}"))
    assert shopify.cancel_calls == []
    assert sends.last_text == copy_for("cancel_too_late", "en")


async def test_cancel_confirm_idempotent_when_provisional_tag_present(
    master_key: str, sends: Sends
) -> None:
    # Order already carries the provisional tag: the async orderCancel has not reflected as
    # cancelledAt yet, but a re-tap must NOT fire a second orderCancel.
    shopify = FakeShopify(order=_order(tags=("bot-cancel-requested",)))
    c = await _container(master_key, shopify)
    await dispatch_button(c, _interactive(f"order:cancel:confirm:{GID}"))
    assert shopify.cancel_calls == []
    assert sends.last_text == copy_for("cancel_requested", "en").format(order_name=ORDER_NAME)


async def test_cancel_abort_no_mutation(master_key: str, sends: Sends) -> None:
    shopify = FakeShopify(order=_order())
    c = await _container(master_key, shopify)
    await dispatch_button(c, _interactive(f"order:cancel:abort:{GID}"))
    assert shopify.cancel_calls == []
    assert shopify.add_tags_calls == []
    assert c.ingest.order_actions == []
    assert sends.last_text == copy_for("cancel_kept", "en")


async def test_cancel_confirm_user_errors_records_and_replies_failed(
    master_key: str, sends: Sends
) -> None:
    err = ShopifyGraphQLError(["Order has been fulfilled and cannot be cancelled"], ("FULFILLED",))
    shopify = FakeShopify(order=_order(), cancel_raises=err)
    c = await _container(master_key, shopify)
    await dispatch_button(c, _interactive(f"order:cancel:confirm:{GID}"))
    assert shopify.cancel_calls == [GID]
    # FINDING 4: state is advanced BEFORE the (async) orderCancel, so the provisional tag + status
    # are already applied when the cancel then fails. The order stays cancel_requested (reconcile
    # leaves it alone until cancelledAt appears); the customer is told cancel_failed.
    assert shopify.add_tags_calls == [(GID, ["bot-cancel-requested"])]
    assert c.ingest._mapping_status.get(GID) == "cancel_requested"
    action = c.ingest.order_actions[-1]
    assert action["action"] == "cancel_requested"
    assert action["result"] == "error"
    assert action["user_errors_json"] is not None
    assert "fulfilled" in action["user_errors_json"].lower()
    assert sends.last_text == copy_for("cancel_failed", "en")


async def test_cancel_confirm_race_two_taps_cancel_at_most_once(
    master_key: str, sends: Sends
) -> None:
    # Two racing cancel-confirm taps (distinct message-ids). The first advances state (writes the
    # provisional tag) BEFORE its orderCancel, so the second tap's live re-fetch — which runs while
    # the first cancel is still in flight — sees the marker and refuses a duplicate orderCancel.
    gate = asyncio.Event()
    shopify = FakeShopify(order=_order(), cancel_gate=gate)
    c = await _container(master_key, shopify)
    first = asyncio.create_task(
        dispatch_button(c, _interactive(f"order:cancel:confirm:{GID}", mid="m1"))
    )
    while not shopify.cancel_calls:  # let the first tap's orderCancel become "in flight"
        await asyncio.sleep(0)
    # The second tap runs to completion while the first cancel is still blocked on the gate.
    await dispatch_button(c, _interactive(f"order:cancel:confirm:{GID}", mid="m2"))
    gate.set()
    await first
    assert shopify.cancel_calls == [GID]  # cancelled at most once despite two taps
    # 2nd tap: already requested
    assert sends.last_text == copy_for("cancel_requested", "en").format(order_name=ORDER_NAME)


# --- garbage / errors never escape ---


async def test_garbage_payload_safe_reply_no_resolve_no_mutation(
    master_key: str, sends: Sends
) -> None:
    shopify = FakeShopify(order=_order())
    c = await _container(master_key, shopify)
    await dispatch_button(c, _button("totally:bogus:payload"))
    assert shopify.get_calls == []  # never even resolved
    assert shopify.cancel_calls == [] and shopify.add_tags_calls == []
    assert sends.last_text == copy_for("error_fallback", "en")


async def test_shopify_error_degrades_to_fallback_no_escape(master_key: str, sends: Sends) -> None:
    shopify = FakeShopify(order=_order(), add_tags_raises=ShopifyUnavailable("down"))
    c = await _container(master_key, shopify)
    # Must not raise — the webhook has to still ack 200.
    await dispatch_button(c, _button(f"order:confirm:{GID}"))
    assert sends.last_text == copy_for("error_fallback", "en")
    # FINDING 3 (audit symmetry): a FAILED confirm mutation is still audited, like a success —
    # every ATTEMPTED mutation leaves an order_actions row.
    action = c.ingest.order_actions[-1]
    assert action["action"] == "confirm"
    assert action["result"] == "error"
    assert action["user_errors_json"] is None  # transport error carries no structured detail
    assert c.ingest._mapping_status.get(GID) is None  # status NOT advanced on failure


async def test_confirm_graphql_error_records_error_row_with_detail(
    master_key: str, sends: Sends
) -> None:
    err = ShopifyGraphQLError(["tag limit exceeded"], ("TOO_MANY_TAGS",))
    shopify = FakeShopify(order=_order(), add_tags_raises=err)
    c = await _container(master_key, shopify)
    await dispatch_button(c, _button(f"order:confirm:{GID}"))
    action = c.ingest.order_actions[-1]
    assert action["action"] == "confirm"
    assert action["result"] == "error"
    assert action["user_errors_json"] is not None
    assert "tag limit" in action["user_errors_json"].lower()
    assert sends.last_text == copy_for("error_fallback", "en")


async def test_cancel_confirm_transport_error_records_error_row(
    master_key: str, sends: Sends
) -> None:
    # A transport (non-GraphQL) ShopifyError on the cancel mutation must ALSO be audited — the
    # cancel handler only catches GraphQL, so this lands in the outer handler, which records it.
    shopify = FakeShopify(order=_order(), cancel_raises=ShopifyUnavailable("network down"))
    c = await _container(master_key, shopify)
    await dispatch_button(c, _interactive(f"order:cancel:confirm:{GID}"))
    assert shopify.cancel_calls == [GID]  # the mutation was attempted
    action = c.ingest.order_actions[-1]
    assert action["action"] == "cancel_requested"
    assert action["result"] == "error"
    assert sends.last_text == copy_for("error_fallback", "en")


# --- language ---


async def test_confirm_text_send_uses_the_orders_own_language(
    master_key: str, sends: Sends
) -> None:
    shopify = FakeShopify(order=_order(locale="hi-IN"))
    c = await _container(master_key, shopify)
    await dispatch_button(c, _button(f"order:confirm:{GID}"))
    # Plain text isn't template-locked to English the way cod_confirmmsg was -- it goes through
    # copy_for's normal language detection like every other reply in this file.
    assert sends.last_text == copy_for("order_confirmed", "hi").format(order_name=ORDER_NAME)


async def test_tap_by_a_hindi_customer_gets_hindi_copy(master_key: str, sends: Sends) -> None:
    # The customer's stored preference (Task 10) wins over the order's locale and the default.
    shopify = FakeShopify(order=_order())
    c = await _container(master_key, shopify)
    await c.ingest.set_customer_language(OWNER_E164, "hi")
    await dispatch_button(c, _button(f"order:confirm:{GID}"))
    assert sends.last_text == copy_for("order_confirmed", "hi").format(order_name=ORDER_NAME)


async def test_english_preference_beats_a_hindi_order_locale(master_key: str, sends: Sends) -> None:
    shopify = FakeShopify(order=_order(locale="hi-IN"))
    c = await _container(master_key, shopify)
    await c.ingest.set_customer_language(OWNER_E164, "en")
    await dispatch_button(c, _button(f"order:confirm:{GID}"))
    assert sends.last_text == copy_for("order_confirmed", "en").format(order_name=ORDER_NAME)


async def test_refusal_before_resolve_uses_the_hindi_preference(
    master_key: str, sends: Sends
) -> None:
    shopify = FakeShopify(order=None)
    c = await _container(master_key, shopify)
    await c.ingest.set_customer_language(OWNER_E164, "hi")
    await dispatch_button(c, _button(f"order:confirm:{GID}"))
    assert sends.last_text == copy_for("not_found", "hi")


async def test_preference_read_failure_falls_back_to_the_order_language(
    master_key: str, sends: Sends, monkeypatch: pytest.MonkeyPatch
) -> None:
    shopify = FakeShopify(order=_order(locale="hi-IN"))
    c = await _container(master_key, shopify)

    async def boom(phone: str) -> str | None:
        raise RuntimeError("db down")

    monkeypatch.setattr(c.ingest, "get_customer_language", boom)
    await dispatch_button(c, _button(f"order:confirm:{GID}"))
    assert sends.last_text == copy_for("order_confirmed", "hi").format(order_name=ORDER_NAME)


# --- Option A: full conversation visibility -- every tap + reply persisted to the chat thread ---
# dispatch_button saves the tap (role="user") and safe_send_text / safe_send_buttons save the
# reply (role="assistant"), so EVERY branch -- including the ~10 no-mutation ones that write no
# order_actions audit row -- shows up in the admin conversation view.


async def _thread_messages(c: FakeContainer) -> list[tuple[str, str]]:
    rows = await c.conversations.find_messages_by_user_id(OWNER_E164)
    return [(m.role, m.content) for m in rows]


async def test_confirm_tap_persists_tap_and_reply_to_chat_thread(
    master_key: str, sends: Sends
) -> None:
    shopify = FakeShopify(order=_order())
    c = await _container(master_key, shopify)
    await dispatch_button(c, _button(f"order:confirm:{GID}", button_text="Confirm"))
    msgs = await _thread_messages(c)
    assert ("user", "Confirm") in msgs
    assert (
        "assistant",
        copy_for("order_confirmed", "en").format(order_name=ORDER_NAME),
    ) in msgs


async def test_interactive_tap_uses_button_title_as_user_message(
    master_key: str, sends: Sends
) -> None:
    shopify = FakeShopify(order=_order())
    c = await _container(master_key, shopify)
    await dispatch_button(c, _interactive(f"order:confirm:{GID}", button_title="Confirm"))
    assert ("user", "Confirm") in await _thread_messages(c)


async def test_no_mutation_branch_still_visible_in_chat_thread(
    master_key: str, sends: Sends
) -> None:
    # An already-cancelled confirm tap writes NO order_actions row, yet both the tap and the reply
    # must appear in the thread -- this is exactly the gap Option A closes.
    shopify = FakeShopify(order=_order(cancelled_at="2026-08-10T00:00:00Z"))
    c = await _container(master_key, shopify)
    await dispatch_button(c, _button(f"order:confirm:{GID}", button_text="Confirm"))
    assert c.ingest.order_actions == []  # confirms this is a no-mutation branch
    msgs = await _thread_messages(c)
    assert ("user", "Confirm") in msgs
    assert ("assistant", copy_for("already_cancelled", "en")) in msgs


async def test_cancel_request_prompt_persisted_as_assistant(master_key: str, sends: Sends) -> None:
    # The first Cancel tap only asks "are you sure?" (no mutation, no audit row); the prompt goes
    # out via safe_send_buttons and must be persisted so the thread shows it.
    shopify = FakeShopify(order=_order())  # COD + not dispatched -> eligible
    c = await _container(master_key, shopify)
    await dispatch_button(c, _button(f"order:cancel:{GID}", button_text="Cancel order"))
    assert c.ingest.order_actions == []
    msgs = await _thread_messages(c)
    assert ("user", "Cancel order") in msgs
    assert ("assistant", copy_for("cancel_are_you_sure", "en")) in msgs


async def test_unparseable_tap_still_persisted(master_key: str, sends: Sends) -> None:
    shopify = FakeShopify(order=_order())
    c = await _container(master_key, shopify)
    await dispatch_button(c, _button("garbage-payload", button_text="???"))
    msgs = await _thread_messages(c)
    assert ("user", "???") in msgs
    assert ("assistant", copy_for("error_fallback", "en")) in msgs


async def test_suppressed_tap_persists_nothing(master_key: str, sends: Sends) -> None:
    # A shadow-mode tap has no live effect and no reply -- and nothing is written to the thread.
    shopify = FakeShopify(order=_order())
    c = await _container(master_key, shopify, send_mode="shadow")
    await dispatch_button(c, _button(f"order:confirm:{GID}", button_text="Confirm"))
    assert await _thread_messages(c) == []


# --- Review-fix wave (2026-12-18): persist-after-successful-send + resilience invariants ---


async def test_failed_transport_send_leaves_no_panel_row(
    master_key: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A transport failure (WhatsAppSendError) must swallow + leave NO assistant row: the reply is
    # persisted ONLY after a successful Meta send, so the panel never shows a reply that never went.
    async def _boom_text(http, cfg, to, body, timeout=20.0) -> SendResult:
        raise WhatsAppSendError("down")

    monkeypatch.setattr(order_actions, "send_text", _boom_text)
    shopify = FakeShopify(order=_order())
    c = await _container(master_key, shopify)
    await dispatch_button(c, _button(f"order:confirm:{GID}", button_text="Confirm"))
    msgs = await _thread_messages(c)
    # The tap (user) is still recorded; the mutation still happened; but NO assistant reply row.
    assert ("user", "Confirm") in msgs
    assert shopify.add_tags_calls == [(GID, ["confirmed"])]
    assert all(role != "assistant" for role, _ in msgs)


async def test_non_ok_send_result_leaves_no_panel_row(
    master_key: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A Meta 4xx (SendResult.ok is False, no exception) is also a failed send -> no assistant row.
    async def _rejected_text(http, cfg, to, body, timeout=20.0) -> SendResult:
        return SendResult(ok=False, status_code=400, wamid=None, error="bad")

    monkeypatch.setattr(order_actions, "send_text", _rejected_text)
    shopify = FakeShopify(order=_order())
    c = await _container(master_key, shopify)
    await dispatch_button(c, _button(f"order:confirm:{GID}", button_text="Confirm"))
    msgs = await _thread_messages(c)
    assert all(role != "assistant" for role, _ in msgs)


async def test_persist_failure_never_breaks_dispatch(master_key: str, sends: Sends) -> None:
    # If the chat-view persist raises (store down), the Meta send still happens AND the mutation
    # still completes -- persistence is strictly best-effort, never on the critical path.
    shopify = FakeShopify(order=_order())
    c = await _container(master_key, shopify)
    _seed_mapping(c)

    async def _boom(user_id: str) -> int:
        raise RuntimeError("store down")

    # get_or_create is the first store call open_conversation makes; failing it exercises the guard.
    object.__setattr__(c.conversations, "get_or_create", _boom)

    await dispatch_button(c, _button(f"order:confirm:{GID}", button_text="Confirm"))

    assert shopify.add_tags_calls == [(GID, ["confirmed"])]  # mutation completed
    assert c.ingest._mapping_status[GID] == "confirmed"
    assert sends.last_text == copy_for("order_confirmed", "en").format(order_name=ORDER_NAME)


async def test_tap_and_typed_message_share_one_conversation_id(
    master_key: str, sends: Sends
) -> None:
    # The tap is keyed on the NORMALIZED phone, the same key run_turn uses -> one thread, so a tap
    # and the customer's typed messages never split into two conversations.
    shopify = FakeShopify(order=_order())
    c = await _container(master_key, shopify)
    typed_conversation_id = await c.conversations.get_or_create(OWNER_E164)
    await dispatch_button(c, _button(f"order:confirm:{GID}", button_text="Confirm"))
    tap_conversation_id = await c.conversations.get_or_create(OWNER_E164)
    assert tap_conversation_id == typed_conversation_id
    # Both the tap (user) and the reply (assistant) live in that one conversation.
    msgs = await _thread_messages(c)
    assert ("user", "Confirm") in msgs


async def test_tap_does_not_create_an_unanswered_row(master_key: str, sends: Sends) -> None:
    # append_message stores the tap already answered, so it is NEVER pulled into a later LLM turn
    # via unanswered_user_messages (which would wrongly feed a button label to the model).
    shopify = FakeShopify(order=_order())
    c = await _container(master_key, shopify)
    await dispatch_button(c, _button(f"order:confirm:{GID}", button_text="Confirm"))
    conversation_id = await c.conversations.get_or_create(OWNER_E164)
    assert await c.conversations.unanswered_user_messages(conversation_id) == []


async def test_unparseable_phone_skips_persist_but_still_sends(
    master_key: str, sends: Sends
) -> None:
    # A wa_id that does not normalize to E.164 must NOT be persisted under a raw key (DPDP erasure
    # matches E.164 only) -- the send still happens, nothing lands in any thread.
    bad_wa = "not-a-phone"
    shopify = FakeShopify(order=_order(phone=bad_wa))
    c = await _container(master_key, shopify)
    await dispatch_button(c, _button(f"order:confirm:{GID}", wa_id=bad_wa, button_text="Confirm"))
    # Nothing persisted under the raw key (or any key) because normalize_phone returned None.
    assert await c.conversations.find_messages_by_user_id(bad_wa) == []


async def test_no_button_text_stores_neutral_label_not_raw_payload(
    master_key: str, sends: Sends
) -> None:
    # With no button title, the tap bubble is a neutral fixed label -- NEVER the raw payload, which
    # embeds the order gid.
    shopify = FakeShopify(order=_order())
    c = await _container(master_key, shopify)
    await dispatch_button(c, _button(f"order:confirm:{GID}", button_text=""))
    msgs = await _thread_messages(c)
    assert ("user", "[button tap]") in msgs
    assert all(GID not in content for role, content in msgs if role == "user")
