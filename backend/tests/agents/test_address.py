import json
from dataclasses import replace

import pytest

from app.agents.address import run
from app.channels.copy import copy_for
from app.core.address_flow import AddressChangeFacts
from app.core.address_rules import AddressChanges
from app.providers.base import ProviderError, ProviderErrorKind
from app.shopify.models import AuthorizedOrder, ShippingAddress
from tests.agents.test_exchange import _CapturingProvider, _context
from tests.agents.test_exchange import _order as _base_order

GID = "gid://o/1"
PHONE = "+919999999999"
_FIELDS = ("address1", "address2", "city", "state", "pincode", "phone")


def _authorized(**changes: object) -> AuthorizedOrder:
    return AuthorizedOrder(order=replace(_base_order(gid=GID), **changes), verified_phone=PHONE)


def _payload(change: object, reply: str = "Please confirm below.") -> str:
    return json.dumps(
        {"reply": reply, "handoff": False, "complaint_kind": None, "address_change": change}
    )


def _change(**fields: object) -> dict[str, object]:
    return {"order_gid": GID, **{name: None for name in _FIELDS}, **fields}


async def _run(raw: str, orders: list[AuthorizedOrder] | None = None):
    provider = _CapturingProvider(raw)
    context = _context(provider, "address change karna hai", orders or [_authorized()])
    return await run(context), provider


async def test_valid_facts_are_returned_with_the_reply_text() -> None:
    reply, _ = await _run(_payload(_change(address1="12 MG Road", pincode="395007")))
    assert reply.text == "Please confirm below."
    assert reply.address_change == AddressChangeFacts(
        GID, AddressChanges(address1="12 MG Road", pincode="395007")
    )
    assert reply.handoff is False


async def test_whitespace_is_collapsed() -> None:
    reply, _ = await _run(_payload(_change(city="  New \t  Delhi ")))
    assert reply.address_change == AddressChangeFacts(GID, AddressChanges(city="New Delhi"))


async def test_blank_field_is_dropped_but_others_survive() -> None:
    reply, _ = await _run(_payload(_change(address1="   ", city="Surat")))
    assert reply.address_change == AddressChangeFacts(GID, AddressChanges(city="Surat"))


async def test_unknown_order_gid_gives_no_facts() -> None:
    reply, _ = await _run(_payload({**_change(city="Surat"), "order_gid": "gid://o/999"}))
    assert reply.address_change is None
    assert reply.text == "Please confirm below."


@pytest.mark.parametrize(
    "fields",
    [
        {"city": "Surat\u202e"},  # bidi override (category Cf)
        {"city": "Sur\x00at"},  # NUL control character
        {"address1": "x" * 500},
        {"address1": "x" * 121},
        {"pincode": "1" * 13},
        {"phone": "9" * 21},
        {"city": 5},  # not a string
        {"city": ["Surat"]},
    ],
)
async def test_unsafe_values_reject_the_whole_object(fields: dict[str, object]) -> None:
    reply, _ = await _run(_payload(_change(**fields)))
    assert reply.address_change is None


async def test_all_null_fields_give_no_facts() -> None:
    reply, _ = await _run(_payload(_change()))
    assert reply.address_change is None


@pytest.mark.parametrize("bad", ["Surat", 5, ["x"], True])
async def test_non_object_value_gives_no_facts(bad: object) -> None:
    reply, _ = await _run(_payload(bad))
    assert reply.address_change is None


async def test_non_string_gid_gives_no_facts() -> None:
    reply, _ = await _run(_payload({**_change(city="Surat"), "order_gid": 5}))
    assert reply.address_change is None


async def test_non_json_output_falls_back_to_plain_reply() -> None:
    reply, _ = await _run("Please share the new address.")
    assert reply.text == "Please share the new address."
    assert reply.address_change is None


async def test_facts_are_ignored_when_the_reply_is_the_fallback() -> None:
    reply, _ = await _run(_payload(_change(city="Surat"), reply=""))
    assert reply.address_change is None


async def test_provider_error_returns_the_fixed_fallback() -> None:
    class _Failing:
        async def complete(self, model, messages, api_key, timeout, *, extra_params=None):
            raise ProviderError("boom", ProviderErrorKind.TIMEOUT)

    context = _context(_Failing(), "change address", [_authorized()])  # type: ignore[arg-type]
    reply = await run(context)
    assert reply.text == copy_for("error_fallback", context.language)
    assert reply.address_change is None


async def test_prompt_lists_order_name_and_gid_but_no_address_or_phone() -> None:
    address = ShippingAddress(
        first_name="Asha",
        last_name="Shah",
        address1="77 Secret Lane",
        address2="Flat 9",
        city="Vadodara",
        province="Gujarat",
        province_code="GJ",
        zip="390001",
        country_code="IN",
        phone="+918888877777",
    )
    order = _authorized(shipping_address=address, shipping_phone="+918888877777")
    _, provider = await _run(_payload(None), [order])
    assert provider.captured_messages is not None
    prompt = provider.captured_messages[0].content
    assert "tavas1" in prompt
    assert GID in prompt
    assert "already shipped" in prompt
    for private in ("Secret Lane", "Flat 9", "Vadodara", "390001", "8888877777"):
        assert private not in prompt
