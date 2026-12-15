import json

import pytest

from app.store.base import OutboundDraft
from app.store.memory import InMemoryIngestStore

PHONE = "+919800000001"


@pytest.mark.asyncio
async def test_language_defaults_to_none_then_upserts() -> None:
    store = InMemoryIngestStore()
    assert await store.get_customer_language(PHONE) is None
    await store.set_customer_language(PHONE, "hi")
    assert await store.get_customer_language(PHONE) == "hi"
    await store.set_customer_language(PHONE, "en")
    assert await store.get_customer_language(PHONE) == "en"


@pytest.mark.asyncio
async def test_set_language_rejects_unknown() -> None:
    with pytest.raises(ValueError):
        await InMemoryIngestStore().set_customer_language(PHONE, "gu")


@pytest.mark.asyncio
async def test_find_last_v2_outbound_picks_newest_sent_v2() -> None:
    store = InMemoryIngestStore()
    for key, template in (
        ("order_created:gid://shopify/Order/1", "v2_cod"),
        ("fulfillment_shipped:gid://shopify/Fulfillment/2", "v2_dispatched"),
        ("fulfillment_delivered:gid://shopify/Fulfillment/3", "order_delivered"),  # v1: ignored
    ):
        row_id = await store.enqueue_outbound(
            OutboundDraft(
                dedupe_key=key,
                kind=key.split(":", 1)[0],
                phone_e164=PHONE,
                payload_json=json.dumps({"template": template, "language": "en"}),
            )
        )
        assert row_id is not None
        await store.mark_outbound_sent(row_id, f"wamid.{row_id}")
    last = await store.find_last_v2_outbound(PHONE)
    assert last is not None
    assert json.loads(last.payload_json)["template"] == "v2_dispatched"
    assert await store.find_last_v2_outbound("+910000000000") is None


@pytest.mark.asyncio
async def test_find_last_v2_outbound_ignores_unsent_rows() -> None:
    store = InMemoryIngestStore()
    await store.enqueue_outbound(
        OutboundDraft(
            dedupe_key="order_created:gid://shopify/Order/9",
            kind="order_created",
            phone_e164=PHONE,
            payload_json=json.dumps({"template": "v2_cod"}),
        )
    )
    assert await store.find_last_v2_outbound(PHONE) is None
