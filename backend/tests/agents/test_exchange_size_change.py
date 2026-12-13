import json
from dataclasses import replace

import pytest

from app.agents.exchange import run
from app.core.size_change import SizeChangeFacts
from app.shopify.models import AuthorizedOrder
from tests.agents.test_exchange import _CapturingProvider, _context, _FakeExchangeStore
from tests.agents.test_exchange import _order as _delivered_order

GID = "gid://o/1"
PHONE = "+919999999999"


def _unfulfilled(**changes: object) -> AuthorizedOrder:
    fields: dict[str, object] = {"fulfillment_status": "UNFULFILLED", **changes}
    order = replace(_delivered_order(gid=GID, fulfillments=()), **fields)
    return AuthorizedOrder(order=order, verified_phone=PHONE)


def _reply(
    size_change: object,
    reply: str = "Let me check that size for you.",
    create_exchange: object = None,
) -> str:
    return json.dumps(
        {
            "reply": reply,
            "handoff": False,
            "create_exchange": create_exchange,
            "size_change": size_change,
        }
    )


async def _run(raw: str, orders: list[AuthorizedOrder] | None = None, *, enabled: bool = True):
    provider = _CapturingProvider(raw)
    store = _FakeExchangeStore()
    context = replace(
        _context(provider, "Size m karnii haii", orders or [_unfulfilled()]),
        size_change_enabled=enabled,
    )
    reply = await run(context, store)
    return reply, provider, store


async def test_valid_size_change_facts_are_returned() -> None:
    reply, _, store = await _run(_reply({"order_gid": GID, "line": 1, "size": "L"}))
    assert reply.size_change == SizeChangeFacts(GID, 1, "L")
    assert reply.handoff is False
    assert store.created == []


async def test_null_line_is_accepted_and_size_is_stripped() -> None:
    reply, _, _ = await _run(_reply({"order_gid": GID, "line": None, "size": " L "}))
    assert reply.size_change == SizeChangeFacts(GID, None, "L")


async def test_unknown_order_gid_drops_the_facts() -> None:
    reply, _, _ = await _run(_reply({"order_gid": "gid://o/999", "line": None, "size": "L"}))
    assert reply.size_change is None


@pytest.mark.parametrize(
    "raw",
    [
        {"order_gid": GID, "line": 0, "size": "L"},  # line must be >= 1
        {"order_gid": GID, "line": "1", "size": "L"},  # line must be an int or null
        {"order_gid": GID, "line": True, "size": "L"},  # a bool is not a line number
        {"order_gid": GID, "line": None, "size": "   "},  # blank size
        {"order_gid": GID, "line": None, "size": "x" * 21},  # too long
        {"order_gid": GID, "line": None, "size": "L|XL"},  # payload delimiter
        {"order_gid": GID, "line": None, "size": "http://evil.com/x"},  # URL (':' disallowed)
        {"order_gid": GID, "line": None, "size": "<b>L</b>"},  # markup (angle brackets)
        {"order_gid": GID, "line": None, "size": "L\nXL"},  # newline
        {"order_gid": GID, "line": None, "size": 5},  # not a string
        {"order_gid": 5, "line": None, "size": "L"},  # gid not a string
        "L",  # not an object
    ],
)
async def test_malformed_facts_are_dropped(raw: object) -> None:
    reply, _, _ = await _run(_reply(raw))
    assert reply.size_change is None


@pytest.mark.parametrize("size", ["L", "XL", "2XL", "38", "M/L", "Free Size", "XS-S", "L+"])
async def test_safe_sizes_with_allowed_characters_are_accepted(size: str) -> None:
    reply, _, _ = await _run(_reply({"order_gid": GID, "line": None, "size": size}))
    assert reply.size_change == SizeChangeFacts(GID, None, size)


async def test_facts_are_ignored_when_the_reply_is_the_fallback() -> None:
    reply, _, _ = await _run(_reply({"order_gid": GID, "line": None, "size": "L"}, reply=""))
    assert reply.size_change is None


async def test_size_change_wins_over_create_exchange_and_writes_nothing() -> None:
    reply, _, store = await _run(
        _reply(
            {"order_gid": GID, "line": None, "size": "L"},
            create_exchange={"order_gid": GID, "size": "L"},
        )
    )
    assert reply.size_change is not None
    assert store.created == []


# The per-order marker's distinctive phrase; the capability guidance also mentions the words
# "not dispatched yet", so the order line is checked by this longer, marker-only substring.
_MARKER = "size change before dispatch is possible"


async def test_prompt_marks_only_an_unfulfilled_undelivered_order_not_dispatched_yet() -> None:
    _, provider, _ = await _run(_reply(None), [_unfulfilled()])
    assert provider.captured_messages is not None
    assert _MARKER in provider.captured_messages[0].content

    for blocked in (
        AuthorizedOrder(order=_delivered_order(gid=GID), verified_phone=PHONE),  # delivered
        _unfulfilled(cancelled_at="2026-12-10T00:00:00Z"),
        _unfulfilled(fulfillment_status="FULFILLED"),
    ):
        _, provider, _ = await _run(_reply(None), [blocked])
        assert provider.captured_messages is not None
        assert _MARKER not in provider.captured_messages[0].content


# --- safety switch OFF: behave exactly as today (no size-change capability at all) ---


async def test_when_disabled_no_marker_no_contract_and_facts_are_ignored() -> None:
    reply, provider, store = await _run(
        _reply({"order_gid": GID, "line": None, "size": "L"}), enabled=False
    )
    assert reply.size_change is None
    assert provider.captured_messages is not None
    prompt = provider.captured_messages[0].content
    assert "not dispatched yet" not in prompt
    assert "size_change" not in prompt
    # The ordinary create_exchange path still works when the feature is off.
    assert store.created == []


async def test_when_disabled_create_exchange_still_runs() -> None:
    eligible = AuthorizedOrder(order=_delivered_order(gid=GID), verified_phone=PHONE)
    reply, _, store = await _run(
        _reply(None, reply="Done", create_exchange={"order_gid": GID, "size": "L"}),
        [eligible],
        enabled=False,
    )
    assert reply.size_change is None
    assert store.created == [(GID, "tavas1", PHONE, "L")]
