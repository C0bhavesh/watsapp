"""Same-delivery grouping: new texts from one sender in ONE Meta webhook run ONE turn."""

import json

import pytest

from tests.test_whatsapp_webhook import (
    PHONE_NUMBER_ID,
    _fresh,  # noqa: F401  (autouse fixture)
    post,
    sign,
)

A = "919999999999"
B = "918888888888"


def _text(sender: str, mid: str, body: str) -> dict[str, object]:
    return {"from": sender, "id": mid, "timestamp": "1", "type": "text", "text": {"body": body}}


def _button(sender: str, mid: str) -> dict[str, object]:
    return {
        "from": sender,
        "id": mid,
        "timestamp": "1",
        "type": "button",
        "button": {"text": "Confirm Order", "payload": "order:confirm:gid://1"},
    }


async def _deliver(messages: list[dict[str, object]]) -> dict[str, object]:
    body = json.dumps(
        {
            "entry": [
                {
                    "changes": [
                        {
                            "value": {
                                "metadata": {"phone_number_id": PHONE_NUMBER_ID},
                                "messages": messages,
                            }
                        }
                    ]
                }
            ]
        }
    ).encode()
    resp = await post(body, {"X-Hub-Signature-256": sign(body)})
    assert resp.status_code == 200
    return resp.json()  # type: ignore[no-any-return]


@pytest.fixture
def turns(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, list[str], dict[str, object]]]:
    calls: list[tuple[str, list[str], dict[str, object]]] = []

    async def spy(c, event, budget_seconds=None, **kwargs):  # type: ignore[no-untyped-def]
        calls.append((event.message_id, [s.message_id for s in kwargs.get("siblings", ())], kwargs))

    async def dispatch(c, event):  # type: ignore[no-untyped-def]
        calls.append((f"button:{event.message_id}", [], {}))

    monkeypatch.setattr("app.channels.whatsapp.run_turn", spy)
    monkeypatch.setattr("app.channels.whatsapp.dispatch_button", dispatch)
    return calls


async def test_three_texts_from_one_sender_run_one_turn_with_two_siblings(turns) -> None:  # type: ignore[no-untyped-def]
    data = await _deliver([_text(A, "w1", "one"), _text(A, "w2", "two"), _text(A, "w3", "three")])
    assert [(m, s) for m, s, _ in turns] == [("w1", ["w2", "w3"])]
    assert data["processed"] == 3 and len(data["results"]) == 3  # type: ignore[arg-type]


async def test_two_senders_run_two_separate_turns(turns) -> None:  # type: ignore[no-untyped-def]
    await _deliver([_text(A, "w1", "one"), _text(B, "w2", "two"), _text(A, "w3", "three")])
    assert [(m, s) for m, s, _ in turns] == [("w1", ["w3"]), ("w2", [])]


async def test_single_text_is_unchanged_and_passes_no_siblings_argument(turns) -> None:  # type: ignore[no-untyped-def]
    await _deliver([_text(A, "w1", "one")])
    assert turns == [("w1", [], {})]


async def test_duplicate_sibling_is_excluded(turns) -> None:  # type: ignore[no-untyped-def]
    await _deliver([_text(A, "w2", "two")])
    turns.clear()
    data = await _deliver([_text(A, "w1", "one"), _text(A, "w2", "two"), _text(A, "w3", "x")])
    assert [(m, s) for m, s, _ in turns] == [("w1", ["w3"])]
    assert data["duplicate"] == 1


async def test_text_and_button_keep_their_order_and_handling(turns) -> None:  # type: ignore[no-untyped-def]
    from tests.test_whatsapp_webhook import _set_send_mode

    await _set_send_mode("live")
    await _deliver([_text(A, "w1", "one"), _button(A, "b1"), _text(B, "w2", "two")])
    assert [(m, s) for m, s, _ in turns] == [("w1", []), ("button:b1", []), ("w2", [])]


async def test_more_than_ten_siblings_overflow_into_further_turns(turns) -> None:  # type: ignore[no-untyped-def]
    messages = [_text(A, f"w{i}", f"m{i}") for i in range(25)]
    data = await _deliver(messages)
    assert [(m, len(s)) for m, s, _ in turns] == [("w0", 10), ("w11", 10), ("w22", 2)]
    handled = [m for m, s, _ in turns] + [x for _, s, _ in turns for x in s]
    assert sorted(handled) == sorted(f"w{i}" for i in range(25))
    assert data["processed"] == 25


async def test_dedupe_failure_on_the_third_event_still_processes_the_first_two_then_raises(
    turns,
    monkeypatch: pytest.MonkeyPatch,  # type: ignore[no-untyped-def]
) -> None:
    from app.deps import get_container

    c = get_container()
    real = c.messages.record_if_new

    async def flaky(message_id: str) -> bool:
        if message_id == "w3":
            raise RuntimeError("db blip")
        return await real(message_id)

    monkeypatch.setattr(c.messages, "record_if_new", flaky)
    with pytest.raises(RuntimeError, match="db blip"):
        await _deliver([_text(A, "w1", "one"), _text(A, "w2", "two"), _text(A, "w3", "three")])
    assert [(m, s) for m, s, _ in turns] == [("w1", ["w2"])]
    monkeypatch.setattr(c.messages, "record_if_new", real)
    assert await real("w3") is True  # never recorded, so Meta's retry processes it


async def test_budget_spent_grouped_delivery_skips_the_whole_group_but_acks(
    turns,
    monkeypatch: pytest.MonkeyPatch,  # type: ignore[no-untyped-def]
) -> None:
    monkeypatch.setattr("app.channels.whatsapp.TURN_TIMEOUT_SECONDS", -1.0)
    data = await _deliver([_text(A, "w1", "one"), _text(A, "w2", "two")])
    assert turns == []
    assert data["processed"] == 2
