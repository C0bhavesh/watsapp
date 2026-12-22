import json
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta

import pytest

from app.channels.copy import copy_for
from app.core import address_flow
from app.core.address_flow import (
    PENDING_TTL,
    AddressChangeFacts,
    commit_pending_address,
    evaluate_address_change,
)
from app.core.address_payloads import decode_update_payload
from app.core.address_rules import ADDRESS_UPDATE_ACTION, AddressChanges
from app.core.pincode_check import PincodeRow
from app.shopify.errors import ShopifyGraphQLError
from app.shopify.models import AuthorizedOrder, Money, Order, ShippingAddress
from app.store.base import MappingUpsert
from app.store.memory import InMemoryIngestStore

WA_ID = "919999999999"
PHONE = "+919999999999"
GID = "gid://shopify/Order/1"
NOW = datetime(2026, 12, 20, 10, 0, tzinfo=UTC)

ADDRESS = ShippingAddress(
    first_name="Asha",
    last_name="Shah",
    address1="12 Old Street",
    address2=None,
    city="Surat",
    province="Gujarat",
    province_code="GJ",
    zip="395007",
    country_code="IN",
    phone="9999999999",
)


def _order(**kw: object) -> Order:
    base: dict[str, object] = dict(
        gid=GID,
        name="tavas6220",
        email=None,
        phone=PHONE,
        shipping_phone=None,
        billing_phone=None,
        financial_status="PENDING",
        fulfillment_status="UNFULFILLED",
        cancelled_at=None,
        tags=(),
        payment_gateway_names=("Cash on Delivery",),
        total=Money("1099.00", "INR"),
        customer_locale=None,
        line_items=(),
        shipping_address=ADDRESS,
    )
    base.update(kw)
    return Order(**base)  # type: ignore[arg-type]


class FakeShopify:
    def __init__(
        self,
        order: Order | None,
        *,
        update_raises: Exception | None = None,
        tags_raise: Exception | None = None,
    ) -> None:
        self.order = order
        self.update_raises = update_raises
        self.tags_raise = tags_raise
        self.calls: list[str] = []
        self.updates: list[ShippingAddress] = []
        self.tags: list[list[str]] = []
        self.removed: list[list[str]] = []

    async def get_order(self, gid: str) -> Order | None:
        self.calls.append("get_order")
        return self.order if self.order is not None and self.order.gid == gid else None

    async def update_shipping_address(
        self, auth: AuthorizedOrder, address: ShippingAddress
    ) -> None:
        self.calls.append("update_shipping_address")
        if self.update_raises is not None:
            raise self.update_raises
        self.updates.append(address)

    async def add_tags(self, auth: AuthorizedOrder, tags: list[str]) -> None:
        self.calls.append("add_tags")
        if self.tags_raise is not None:
            raise self.tags_raise
        self.tags.append(list(tags))

    async def remove_tags(self, auth: AuthorizedOrder, tags: list[str]) -> None:
        self.calls.append("remove_tags")
        self.removed.append(list(tags))


async def _store() -> InMemoryIngestStore:
    # The pincode gate is real: the directory must know the test address's pincode.
    store = InMemoryIngestStore()
    await store.replace_pincode_directory(
        [PincodeRow("395007", "Adajan S.O", "Surat", "GJ", "Gujarat")]
    )
    return store


async def _offer(
    changes: AddressChanges,
    *,
    order: Order | None = None,
    ingest: InMemoryIngestStore | None = None,
    wa_id: str = WA_ID,
    now: datetime = NOW,
    shopify: FakeShopify | None = None,
    preferred: str | None = None,
):
    shopify = shopify or FakeShopify(order if order is not None else _order())
    ingest = ingest or await _store()
    outcome = await evaluate_address_change(
        shopify,
        ingest,
        wa_id,
        AddressChangeFacts(GID, changes),
        "en",
        preferred=preferred,
        now=now,
    )
    return outcome, shopify, ingest


def _auth(order: Order | None = None) -> AuthorizedOrder:
    return AuthorizedOrder(order=order or _order(), verified_phone=PHONE)


async def _pending(ingest: InMemoryIngestStore, address: ShippingAddress | None = None) -> int:
    payload = json.dumps(asdict(address or replace(ADDRESS, address1="99 New Road")))
    return await ingest.create_pending_address(GID, PHONE, payload, NOW, NOW + PENDING_TTL)


async def _commit(
    shopify: FakeShopify,
    ingest: InMemoryIngestStore,
    pending_id: int,
    *,
    now: datetime = NOW,
    order: Order | None = None,
):
    return await commit_pending_address(
        shopify, ingest, _auth(order), pending_id, WA_ID, "wamid.1", "en", now=now
    )


# --- offer step ---------------------------------------------------------------------------


async def test_offer_stores_pending_and_builds_one_button() -> None:
    outcome, shopify, ingest = await _offer(AddressChanges(address1="99 New Road"))
    assert outcome.handoff is False
    assert outcome.buttons is not None and len(outcome.buttons) == 1
    button_id, title = outcome.buttons[0]
    assert title == copy_for("address_update_title", "en")
    decoded = decode_update_payload(button_id)
    assert decoded is not None and decoded[1] == GID
    assert "tavas6220" in outcome.text and "99 New Road" in outcome.text
    assert "Surat" in outcome.text  # full merged address, not just the changed field
    row = await ingest.consume_pending_address(decoded[0], GID, PHONE, NOW)
    assert row is not None
    assert ShippingAddress(**json.loads(row.address_json)) == replace(
        ADDRESS, address1="99 New Road"
    )
    assert row.phone_e164 == PHONE
    assert row.expires_at == NOW + PENDING_TTL
    assert shopify.calls == ["get_order"]  # the offer never mutates


async def test_offer_with_bad_pincode_asks_and_stores_nothing() -> None:
    outcome, _, ingest = await _offer(AddressChanges(pincode="123"))
    assert outcome.text == copy_for("address_problem_pincode", "en")
    assert outcome.buttons is None
    assert await ingest.consume_pending_address(1, GID, PHONE, NOW) is None


async def test_offer_with_an_unlisted_pincode_is_allowed() -> None:
    # 395099 is absent from the directory but 395xxx is a Gujarat prefix: soft, never blocks.
    outcome, shopify, ingest = await _offer(AddressChanges(pincode="395099"))
    assert outcome.buttons is not None and len(outcome.buttons) == 1
    decoded = decode_update_payload(outcome.buttons[0][0])
    assert decoded is not None
    row = await ingest.consume_pending_address(decoded[0], GID, PHONE, NOW)
    assert row is not None and json.loads(row.address_json)["zip"] == "395099"
    assert shopify.calls == ["get_order"]


async def test_offer_with_an_absent_pincode_of_another_state_is_blocked() -> None:
    outcome, _, _ = await _offer(AddressChanges(pincode="600079"))
    assert outcome.buttons is None
    assert outcome.text == copy_for("address_problem_pincode", "en")


async def test_offer_with_unknown_state_asks_for_the_state() -> None:
    outcome, _, _ = await _offer(AddressChanges(state="Atlantis"))
    assert outcome.text == copy_for("address_problem_state", "en")
    assert outcome.buttons is None


async def test_offer_reports_the_first_problem_only() -> None:
    outcome, _, _ = await _offer(AddressChanges(city="  ", pincode="1"))
    assert outcome.text == copy_for("address_problem_city", "en")


async def test_gate_runs_only_when_the_validator_is_clean(monkeypatch: pytest.MonkeyPatch) -> None:
    gate_calls: list[ShippingAddress] = []

    async def gate(ingest: object, address: ShippingAddress):
        gate_calls.append(address)
        return ("pincode",)

    monkeypatch.setattr(address_flow, "pincode_gate", gate)
    bad, _, _ = await _offer(AddressChanges(pincode="123"))
    assert gate_calls == []  # validator already failed
    gated, _, ingest = await _offer(AddressChanges(address1="99 New Road"))
    assert len(gate_calls) == 1
    assert gated.text == copy_for("address_problem_pincode", "en")
    assert gated.buttons is None
    assert bad.buttons is None
    assert await ingest.consume_pending_address(1, GID, PHONE, NOW) is None


async def test_offer_dispatched_order_is_too_late_with_handoff() -> None:
    outcome, _, _ = await _offer(
        AddressChanges(address1="99 New Road"), order=_order(fulfillment_status="FULFILLED")
    )
    assert outcome.text == copy_for("address_too_late", "en").format(order_name="tavas6220")
    assert outcome.handoff is True and outcome.buttons is None


async def test_offer_cancelled_order() -> None:
    outcome, _, _ = await _offer(
        AddressChanges(address1="99 New Road"), order=_order(cancelled_at="2026-12-19T00:00:00Z")
    )
    assert outcome.text == copy_for("already_cancelled", "en")
    assert outcome.handoff is False


async def test_offer_order_without_shipping_address_hands_off() -> None:
    outcome, _, _ = await _offer(
        AddressChanges(address1="99 New Road"), order=_order(shipping_address=None)
    )
    assert outcome.text == copy_for("address_failed", "en")
    assert outcome.handoff is True


async def test_offer_foreign_phone_reveals_nothing() -> None:
    outcome, shopify, ingest = await _offer(
        AddressChanges(address1="99 New Road"), wa_id="918888888888"
    )
    assert outcome.text == copy_for("not_found", "en")
    assert outcome.handoff is False and outcome.buttons is None
    assert shopify.calls == ["get_order"]
    assert await ingest.consume_pending_address(1, GID, PHONE, NOW) is None


async def test_offer_identical_address_is_address_same() -> None:
    outcome, _, ingest = await _offer(AddressChanges(address1="12 Old Street"))
    assert outcome.text == copy_for("address_same", "en").format(order_name="tavas6220")
    assert outcome.buttons is None
    assert await ingest.consume_pending_address(1, GID, PHONE, NOW) is None


async def test_offer_shopify_read_failure_hands_off() -> None:
    class Down(FakeShopify):
        async def get_order(self, gid: str) -> Order | None:
            raise ShopifyGraphQLError(["boom"])

    outcome, _, _ = await _offer(AddressChanges(address1="x road"), shopify=Down(_order()))
    # resolve_by_gid swallows the read error into "not owned/missing": same non-enumerable reply
    assert outcome.text == copy_for("not_found", "en")
    assert outcome.handoff is False


async def test_second_offer_supersedes_the_first() -> None:
    first, _, ingest = await _offer(AddressChanges(address1="99 New Road"))
    second, _, _ = await _offer(AddressChanges(address1="7 Other Lane"), ingest=ingest)
    assert first.buttons is not None and second.buttons is not None
    first_id = decode_update_payload(first.buttons[0][0])
    second_id = decode_update_payload(second.buttons[0][0])
    assert first_id is not None and second_id is not None
    assert await ingest.consume_pending_address(first_id[0], GID, PHONE, NOW) is None
    assert await ingest.consume_pending_address(second_id[0], GID, PHONE, NOW) is not None


async def test_offer_language_prefers_stored_choice() -> None:
    outcome, _, _ = await _offer(AddressChanges(pincode="123"), preferred="hi")
    assert outcome.text == copy_for("address_problem_pincode", "hi")


# --- commit step --------------------------------------------------------------------------


async def test_commit_updates_tags_audits_and_replies() -> None:
    ingest = await _store()
    pending_id = await _pending(ingest)
    shopify = FakeShopify(_order())
    outcome = await _commit(shopify, ingest, pending_id)
    assert outcome.text == copy_for("address_updated", "en").format(order_name="tavas6220")
    assert outcome.handoff is False
    assert len(shopify.updates) == 1
    assert shopify.updates[0].address1 == "99 New Road"
    assert shopify.updates[0].city == "Surat"  # full merged address, nothing dropped
    assert shopify.tags == [["address-updated"]]
    assert shopify.calls == ["update_shipping_address", "add_tags"]
    assert ingest.order_actions == [
        {
            "order_gid": GID,
            "action": ADDRESS_UPDATE_ACTION,
            "actor_wa_id": WA_ID,
            "source_wamid": "wamid.1",
            "result": "ok",
            "user_errors_json": None,
            "created_at": ingest.order_actions[0]["created_at"],
        }
    ]


async def test_commit_normalises_the_phone_to_e164() -> None:
    ingest = await _store()
    pending_id = await _pending(ingest, replace(ADDRESS, phone="98765 43210"))
    shopify = FakeShopify(_order())
    await _commit(shopify, ingest, pending_id)
    assert [a.phone for a in shopify.updates] == ["+919876543210"]


async def test_commit_twice_second_is_expired() -> None:
    ingest = await _store()
    pending_id = await _pending(ingest)
    shopify = FakeShopify(_order())
    await _commit(shopify, ingest, pending_id)
    second = await _commit(shopify, ingest, pending_id)
    assert second.text == copy_for("address_expired", "en")
    assert len(shopify.updates) == 1


async def test_commit_after_expiry_does_not_update() -> None:
    ingest = await _store()
    pending_id = await _pending(ingest)
    shopify = FakeShopify(_order())
    outcome = await _commit(
        shopify, ingest, pending_id, now=NOW + PENDING_TTL + timedelta(seconds=1)
    )
    assert outcome.text == copy_for("address_expired", "en")
    assert shopify.updates == []


async def test_commit_dispatched_refuses_with_handoff_and_leaves_pending_unconsumed() -> None:
    ingest = await _store()
    pending_id = await _pending(ingest)
    shopify = FakeShopify(_order())
    outcome = await _commit(
        shopify, ingest, pending_id, order=_order(fulfillment_status="FULFILLED")
    )
    assert outcome.text == copy_for("address_too_late", "en").format(order_name="tavas6220")
    assert outcome.handoff is True
    assert shopify.updates == []
    assert await ingest.consume_pending_address(pending_id, GID, PHONE, NOW) is not None


async def test_commit_cancelled_refuses_without_handoff_and_leaves_pending() -> None:
    ingest = await _store()
    pending_id = await _pending(ingest)
    shopify = FakeShopify(_order())
    outcome = await _commit(
        shopify, ingest, pending_id, order=_order(cancelled_at="2026-12-19T00:00:00Z")
    )
    assert outcome.text == copy_for("already_cancelled", "en")
    assert outcome.handoff is False
    assert shopify.updates == []
    assert await ingest.consume_pending_address(pending_id, GID, PHONE, NOW) is not None


async def test_commit_tag_failure_does_not_undo_the_update() -> None:
    ingest = await _store()
    pending_id = await _pending(ingest)
    shopify = FakeShopify(_order(), tags_raise=ShopifyGraphQLError(["tag boom"]))
    outcome = await _commit(shopify, ingest, pending_id)
    assert outcome.text == copy_for("address_updated", "en").format(order_name="tavas6220")
    assert len(shopify.updates) == 1
    assert [a["result"] for a in ingest.order_actions] == ["ok"]


async def test_commit_fix_clears_the_mismatch_tag_and_records_ok() -> None:
    ingest = await _store()
    ingest.mappings[GID] = MappingUpsert(
        order_gid=GID,
        order_name="tavas6220",
        order_number_int=1,
        phone_e164=PHONE,
        customer_name=None,
        email=None,
        language="en",
        financial_status_at_create="PENDING",
        is_cod=True,
    )
    await ingest.record_pincode_check(GID, "state_mismatch", NOW, NOW)
    pending_id = await _pending(ingest)
    shopify = FakeShopify(_order(tags=("pincode-mismatch",)))
    await _commit(shopify, ingest, pending_id, order=_order(tags=("pincode-mismatch",)))
    assert shopify.removed == [["pincode-mismatch"]]
    assert ingest._pincode[GID].status == "ok"
    assert ingest._pincode[GID].warn_due_at is None


async def test_commit_to_an_unlisted_pincode_swaps_the_tag_without_a_warning() -> None:
    ingest = await _store()
    ingest.mappings[GID] = MappingUpsert(
        order_gid=GID,
        order_name="tavas6220",
        order_number_int=1,
        phone_e164=PHONE,
        customer_name=None,
        email=None,
        language="en",
        financial_status_at_create="PENDING",
        is_cod=True,
    )
    await ingest.record_pincode_check(GID, "invalid", NOW, NOW)
    pending_id = await _pending(ingest, replace(ADDRESS, zip="395099"))
    shopify = FakeShopify(_order(tags=("pincode-invalid",)))
    outcome = await _commit(shopify, ingest, pending_id, order=_order(tags=("pincode-invalid",)))
    assert outcome.text == copy_for("address_updated", "en").format(order_name="tavas6220")
    assert [a.zip for a in shopify.updates] == ["395099"]
    assert shopify.tags == [["address-updated"], ["pincode-unlisted"]]
    assert shopify.removed == [["pincode-invalid"]]
    assert ingest._pincode[GID].status == "unlisted"
    assert ingest._pincode[GID].warn_due_at is None


async def test_commit_resync_failure_does_not_undo_the_update() -> None:
    ingest = await _store()
    pending_id = await _pending(ingest)
    shopify = FakeShopify(_order(), tags_raise=ShopifyGraphQLError(["tag boom"]))
    # A city mismatch makes the re-sync add a tag, which fails (best effort).
    await ingest.replace_pincode_directory(
        [PincodeRow("395007", "Pal H.O", "Rajkot", "GJ", "Gujarat")]
    )
    outcome = await _commit(shopify, ingest, pending_id)
    assert outcome.text == copy_for("address_updated", "en").format(order_name="tavas6220")
    assert len(shopify.updates) == 1


async def test_commit_resync_store_error_does_not_undo_the_update(
    caplog: pytest.LogCaptureFixture,
) -> None:
    ingest = await _store()
    pending_id = await _pending(ingest)

    async def boom(*args: object) -> None:
        raise RuntimeError("column pincode_status does not exist")

    ingest.record_pincode_check = boom  # type: ignore[method-assign]
    shopify = FakeShopify(_order())
    outcome = await _commit(shopify, ingest, pending_id)
    assert outcome.text == copy_for("address_updated", "en").format(order_name="tavas6220")
    assert len(shopify.updates) == 1
    assert [a["result"] for a in ingest.order_actions] == ["ok"]
    assert "RuntimeError" in caplog.text and "does not exist" not in caplog.text


async def test_commit_update_failure_propagates() -> None:
    ingest = await _store()
    pending_id = await _pending(ingest)
    shopify = FakeShopify(_order(), update_raises=ShopifyGraphQLError(["nope"]))
    with pytest.raises(ShopifyGraphQLError):
        await _commit(shopify, ingest, pending_id)
    assert ingest.order_actions == []  # the dispatcher records the error row, not this step


@pytest.mark.parametrize("bad_json", ["{not json", json.dumps({"address1": "x"}), "[]"])
async def test_commit_with_corrupt_pending_json_hands_off(bad_json: str) -> None:
    ingest = await _store()
    pending_id = await ingest.create_pending_address(GID, PHONE, bad_json, NOW, NOW + PENDING_TTL)
    shopify = FakeShopify(_order())
    outcome = await _commit(shopify, ingest, pending_id)
    assert outcome.text == copy_for("address_failed", "en")
    assert outcome.handoff is True
    assert shopify.updates == []


async def test_commit_revalidates_the_stored_address() -> None:
    ingest = await _store()
    pending_id = await _pending(ingest, replace(ADDRESS, zip="12"))
    shopify = FakeShopify(_order())
    outcome = await _commit(shopify, ingest, pending_id)
    assert outcome.text == copy_for("address_problem_pincode", "en")
    assert shopify.updates == []


async def test_commit_gate_problem_blocks_the_update(monkeypatch: pytest.MonkeyPatch) -> None:
    async def gate(ingest: object, address: ShippingAddress):
        return ("pincode",)

    monkeypatch.setattr(address_flow, "pincode_gate", gate)
    ingest = await _store()
    pending_id = await _pending(ingest)
    shopify = FakeShopify(_order())
    outcome = await _commit(shopify, ingest, pending_id)
    assert outcome.text == copy_for("address_problem_pincode", "en")
    assert shopify.updates == []


async def test_offer_with_no_stated_fields_asks_for_the_address() -> None:
    outcome, _, ingest = await _offer(AddressChanges())
    assert outcome.text == copy_for("address_send_new", "en")
    assert outcome.buttons is None and outcome.handoff is False
    assert await ingest.consume_pending_address(1, GID, PHONE, NOW) is None


async def test_offer_with_no_fields_on_a_dispatched_order_refuses_and_hands_off() -> None:
    outcome, _, _ = await _offer(AddressChanges(), order=_order(fulfillment_status="FULFILLED"))
    assert outcome.text == copy_for("address_too_late", "en").format(order_name="tavas6220")
    assert outcome.handoff is True


async def test_offer_with_no_fields_on_a_cancelled_order_says_cancelled() -> None:
    outcome, _, _ = await _offer(
        AddressChanges(), order=_order(cancelled_at="2026-12-19T00:00:00Z")
    )
    assert outcome.text == copy_for("already_cancelled", "en")
