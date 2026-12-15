"""apply_language_switch: stores the customer's Hindi/English choice and, on a switch to Hindi,
queues ONE Hindi resend of the last v2 template (spec 2026-12-15 section 7). Never sends itself."""

import json
from dataclasses import dataclass, field

import pytest

from app.core.language_switch import apply_language_switch, stored_language
from app.store.base import OutboundDraft
from app.store.memory import InMemoryIngestStore

PHONE = "+919999999999"
FGID = "gid://shopify/Fulfillment/7"
OGID = "gid://shopify/Order/5"

_HI_PARAMS = {"customer_name": "सुमन", "order_id": "tavas3733"}
_EN_PARAMS = {"customer_name": "Suman", "order_id": "tavas3733"}


class _Cfg:
    """Plain config reads only: the templates_v2 switch (on unless a test says otherwise)."""

    def __init__(self, templates_v2: str | None = "on") -> None:
        self.templates_v2 = templates_v2
        self.fail = False

    async def get_plain(self, key: str) -> str | None:
        if self.fail:
            raise RuntimeError("config down")
        return self.templates_v2 if key == "templates_v2" else None


@dataclass
class _C:
    ingest: InMemoryIngestStore
    config: _Cfg = field(default_factory=_Cfg)


def _payload(template: str = "v2_dispatched", language: str = "en") -> dict[str, object]:
    return {
        "template": template,
        "language": language,
        "body_params": _HI_PARAMS if language == "hi" else _EN_PARAMS,
        "body_params_hi": _HI_PARAMS,
        "image_url": "https://cdn.shopify.com/x.jpg",
        "fallback_image_url": "https://cdn.shopify.com/fallback.jpg",
        "buttons": ["order:cancel:gid://shopify/Order/5"],
        "url_suffix": "AWB123",
    }


async def _sent(c: _C, dedupe_key: str, payload: dict[str, object]) -> None:
    row_id = await c.ingest.enqueue_outbound(
        OutboundDraft(
            dedupe_key=dedupe_key,
            kind=dedupe_key.split(":", 1)[0],
            phone_e164=PHONE,
            payload_json=json.dumps(payload),
        )
    )
    assert row_id is not None
    await c.ingest.mark_outbound_sent(row_id, f"wamid.{row_id}")


def _resends(c: _C) -> dict[str, OutboundDraft]:
    return {k: d for k, d in c.ingest.outbound.items() if k.startswith("lang_resend:")}


@pytest.fixture
def c() -> _C:
    return _C(ingest=InMemoryIngestStore())


async def test_keyword_hindi_stores_hi_and_queues_one_hindi_resend(c: _C) -> None:
    await _sent(c, f"fulfillment_shipped:{FGID}", _payload())

    result = await apply_language_switch(c, PHONE, "hindi")

    assert result == "switched_keyword_only"
    assert await c.ingest.get_customer_language(PHONE) == "hi"
    resends = _resends(c)
    assert list(resends) == [f"lang_resend:{FGID}"]
    draft = resends[f"lang_resend:{FGID}"]
    assert draft.kind == "lang_resend"
    assert draft.phone_e164 == PHONE
    assert json.loads(draft.payload_json) == {
        **_payload(),
        "language": "hi",
        "body_params": _HI_PARAMS,
    }


async def test_second_hindi_keyword_does_not_resend_again_but_still_acks(c: _C) -> None:
    await _sent(c, f"fulfillment_shipped:{FGID}", _payload())
    await apply_language_switch(c, PHONE, "hindi")

    result = await apply_language_switch(c, PHONE, "hindi")

    assert result == "switched_keyword_only"
    assert len(_resends(c)) == 1


async def test_hindi_again_after_english_never_resends_the_same_template_twice(c: _C) -> None:
    await _sent(c, f"order_created:{OGID}", _payload("v2_cod"))
    await apply_language_switch(c, PHONE, "hindi")
    await apply_language_switch(c, PHONE, "english")

    await apply_language_switch(c, PHONE, "hindi")

    assert list(_resends(c)) == [f"lang_resend:{OGID}"]


async def test_english_keyword_stores_en_and_resends_nothing(c: _C) -> None:
    await c.ingest.set_customer_language(PHONE, "hi")
    await _sent(c, f"fulfillment_shipped:{FGID}", _payload())

    result = await apply_language_switch(c, PHONE, "english")

    assert result == "switched_keyword_only"
    assert await c.ingest.get_customer_language(PHONE) == "en"
    assert _resends(c) == {}


async def test_english_keyword_from_a_customer_already_in_english_only_acks(c: _C) -> None:
    result = await apply_language_switch(c, PHONE, "english")

    assert result == "switched_keyword_only"
    assert await c.ingest.get_customer_language(PHONE) is None


async def test_devanagari_question_switches_without_ending_the_turn(c: _C) -> None:
    await _sent(c, f"fulfillment_shipped:{FGID}", _payload())

    result = await apply_language_switch(c, PHONE, "मेरा ऑर्डर कहाँ है?")

    assert result == "switched"
    assert await c.ingest.get_customer_language(PHONE) == "hi"
    assert list(_resends(c)) == [f"lang_resend:{FGID}"]


async def test_devanagari_from_a_hindi_customer_changes_nothing(c: _C) -> None:
    await c.ingest.set_customer_language(PHONE, "hi")
    await _sent(c, f"fulfillment_shipped:{FGID}", _payload())

    assert await apply_language_switch(c, PHONE, "मेरा ऑर्डर कहाँ है?") == "none"
    assert _resends(c) == {}


async def test_hinglish_changes_nothing(c: _C) -> None:
    await _sent(c, f"fulfillment_shipped:{FGID}", _payload())

    assert await apply_language_switch(c, PHONE, "mera order kab aayega") == "none"
    assert await c.ingest.get_customer_language(PHONE) is None
    assert _resends(c) == {}


async def test_last_template_already_in_hindi_is_not_resent(c: _C) -> None:
    await _sent(c, f"fulfillment_shipped:{FGID}", _payload(language="hi"))

    await apply_language_switch(c, PHONE, "hindi")

    assert _resends(c) == {}


async def test_last_template_without_hindi_params_is_not_resent(c: _C) -> None:
    payload = _payload()
    del payload["body_params_hi"]
    await _sent(c, f"fulfillment_shipped:{FGID}", payload)

    await apply_language_switch(c, PHONE, "hindi")

    assert await c.ingest.get_customer_language(PHONE) == "hi"
    assert _resends(c) == {}


async def test_no_v2_template_sent_yet_just_stores(c: _C) -> None:
    assert await apply_language_switch(c, PHONE, "hindi") == "switched_keyword_only"
    assert await c.ingest.get_customer_language(PHONE) == "hi"
    assert _resends(c) == {}


async def test_admin_resend_key_resends_under_the_order_gid(c: _C) -> None:
    await _sent(c, f"admin_resend:{OGID}:v2_cod:abc-uuid", _payload("v2_cod"))

    await apply_language_switch(c, PHONE, "hindi")

    assert list(_resends(c)) == [f"lang_resend:{OGID}"]


async def test_store_only_stores_the_preference_but_queues_nothing(c: _C) -> None:
    await _sent(c, f"fulfillment_shipped:{FGID}", _payload())

    result = await apply_language_switch(c, PHONE, "hindi", store_only=True)

    assert result == "switched_keyword_only"
    assert await c.ingest.get_customer_language(PHONE) == "hi"
    assert _resends(c) == {}


async def test_store_read_failure_is_soft(c: _C, monkeypatch: pytest.MonkeyPatch) -> None:
    async def boom(phone: str) -> str | None:
        raise RuntimeError("db down")

    monkeypatch.setattr(c.ingest, "get_customer_language", boom)

    assert await apply_language_switch(c, PHONE, "hindi") == "none"


async def test_store_write_failure_is_soft(c: _C, monkeypatch: pytest.MonkeyPatch) -> None:
    async def boom(phone: str, lang: str) -> None:
        raise RuntimeError("db down")

    monkeypatch.setattr(c.ingest, "set_customer_language", boom)

    assert await apply_language_switch(c, PHONE, "hindi") == "none"


async def test_resend_failure_keeps_the_switch(c: _C, monkeypatch: pytest.MonkeyPatch) -> None:
    await _sent(c, f"fulfillment_shipped:{FGID}", _payload())

    async def boom(outbound: OutboundDraft) -> int | None:
        raise RuntimeError("db down")

    monkeypatch.setattr(c.ingest, "enqueue_outbound", boom)

    assert await apply_language_switch(c, PHONE, "hindi") == "switched_keyword_only"
    assert await c.ingest.get_customer_language(PHONE) == "hi"


async def test_stored_language_reads_and_fails_soft(c: _C, monkeypatch: pytest.MonkeyPatch) -> None:
    assert await stored_language(c.ingest, PHONE) is None
    assert await stored_language(c.ingest, None) is None
    await c.ingest.set_customer_language(PHONE, "hi")
    assert await stored_language(c.ingest, PHONE) == "hi"

    async def boom(phone: str) -> str | None:
        raise RuntimeError("db down")

    monkeypatch.setattr(c.ingest, "get_customer_language", boom)
    assert await stored_language(c.ingest, PHONE) is None


@pytest.mark.parametrize("value", [None, "off", "garbage"])
async def test_switch_off_does_nothing(c: _C, value: str | None) -> None:
    # templates_v2 off is the rollback: behaviour must equal the pre-v2 bot (no store, no resend).
    c.config.templates_v2 = value
    await _sent(c, f"fulfillment_shipped:{FGID}", _payload())

    assert await apply_language_switch(c, PHONE, "hindi") == "none"
    assert await apply_language_switch(c, PHONE, "मेरा ऑर्डर कहाँ है?") == "none"
    assert await c.ingest.get_customer_language(PHONE) is None
    assert _resends(c) == {}


async def test_switch_read_failure_counts_as_off(c: _C) -> None:
    c.config.fail = True
    await _sent(c, f"fulfillment_shipped:{FGID}", _payload())

    assert await apply_language_switch(c, PHONE, "hindi") == "none"
    assert await c.ingest.get_customer_language(PHONE) is None
    assert _resends(c) == {}
