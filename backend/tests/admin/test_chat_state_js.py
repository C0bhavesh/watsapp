"""Pure logic of the chats page (chat_state.js), run under node. Skipped without node."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

STATIC = Path(__file__).resolve().parents[2] / "app" / "admin" / "static"
MODULE = STATIC / "chat_state.js"
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node not installed")

RUNNER = """
const m = require(process.argv[1]);
let s = "";
process.stdin.on("data", (d) => (s += d)).on("end", () => {
  const job = JSON.parse(s);
  console.log(JSON.stringify(m[job.fn](...job.args)));
});
"""


def call(fn: str, *args: object) -> object:
    proc = subprocess.run(
        [NODE, "-e", RUNNER, str(MODULE)],
        input=json.dumps({"fn": fn, "args": list(args)}),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def order(**kw: object) -> dict[str, object]:
    base: dict[str, object] = {
        "order_name": "tavas1",
        "financial_status": "pending",
        "fulfillment_status": None,
        "cancelled_at": None,
        "is_cod": True,
        "total_amount": "1499.00",
        "total_currency": "INR",
        "amount_due_on_delivery": None,
        "tags": [],
        "fulfillments": [],
        "tracking_url": None,
        "confirmation_status": "pending",
    }
    base.update(kw)
    return base


@needs_node
@pytest.mark.parametrize(
    "thread,lane",
    [
        ({"ai_paused": True}, "needs"),
        ({"case_open": True, "order_state": "delivered"}, "needs"),
        ({"exchange_unprocessed": True, "order_state": "delivered"}, "needs"),
        ({"ai_muted": True, "order_state": "open"}, "needs"),
        ({"order_state": "delivered"}, "done"),
        ({"order_state": "cancelled"}, "done"),
        ({"order_state": "open"}, "bot"),
        ({"order_state": "dispatched"}, "bot"),
        ({"order_state": None}, "bot"),
        ({}, "bot"),
    ],
)
def test_lane_of(thread: dict[str, object], lane: str) -> None:
    assert call("laneOf", thread) == lane


@needs_node
@pytest.mark.parametrize(
    "thread,reason",
    [
        ({"case_open": True, "ai_paused": True}, "Complaint open"),
        ({"exchange_unprocessed": True, "ai_paused": True}, "Exchange requested"),
        ({"ai_paused": True, "ai_muted": True}, "Waiting for you"),
        ({"ai_muted": True}, "No AI"),
        ({"order_state": "open"}, "Not dispatched"),
        ({"order_state": "dispatched"}, "Dispatched"),
        ({"order_state": "delivered"}, "Delivered"),
        ({"order_state": "cancelled"}, "Cancelled"),
        ({}, ""),
    ],
)
def test_reason_of(thread: dict[str, object], reason: str) -> None:
    assert call("reasonOf", thread) == reason


@needs_node
def test_group_by_lane_keeps_order_and_drops_empty_lanes() -> None:
    threads = [
        {"thread_id": 1, "order_state": "delivered"},
        {"thread_id": 2, "ai_paused": True},
        {"thread_id": 3, "order_state": "open"},
        {"thread_id": 4, "case_open": True},
    ]
    groups = call("groupByLane", threads)
    assert [(g["id"], g["label"], [t["thread_id"] for t in g["threads"]]) for g in groups] == [
        ("needs", "Needs you", [2, 4]),
        ("bot", "Bot handling", [3]),
        ("done", "Done", [1]),
    ]
    assert [g["id"] for g in call("groupByLane", [{"thread_id": 9}])] == ["bot"]
    assert call("groupByLane", []) == []


@needs_node
@pytest.mark.parametrize(
    "kw,index,label",
    [
        ({}, 0, "Placed"),
        ({"confirmation_status": "confirmed"}, 1, "Confirmed"),
        ({"confirmation_status": "confirmed", "tags": ["address-confirmed"]}, 2, "Address"),
        ({"tags": ["address-confirmed"]}, 2, "Address"),
        ({"fulfillment_status": "fulfilled"}, 3, "Dispatched"),
        ({"fulfillment_status": "PARTIAL"}, 3, "Dispatched"),
        ({"fulfillments": [{"shipment_status": "in_transit"}]}, 3, "Dispatched"),
        ({"fulfillments": [{"shipment_status": "delivered"}]}, 4, "Delivered"),
        ({"confirmation_status": None}, 0, "Placed"),
    ],
)
def test_stage_of(kw: dict[str, object], index: int, label: str) -> None:
    assert call("stageOf", order(**kw)) == {"cancelled": False, "index": index, "label": label}


@needs_node
def test_stage_of_cancelled_and_no_order() -> None:
    assert call("stageOf", order(cancelled_at="2026-08-01T00:00:00Z")) == {
        "cancelled": True,
        "index": -1,
        "label": "Cancelled",
    }
    assert call("stageOf", None) is None


@needs_node
def test_primary_action_of() -> None:
    open_order = order()
    assert call("primaryActionOf", open_order, {}) == {"id": "dispatch", "label": "Dispatch"}
    assert call("primaryActionOf", open_order, {"exchange_unprocessed": True}) == {
        "id": "exchange",
        "label": "Process exchange",
    }
    dispatched = order(fulfillment_status="fulfilled", tracking_url="https://track.example/AWB1")
    assert call("primaryActionOf", dispatched, {}) == {
        "id": "track",
        "label": "Track parcel",
        "url": "https://track.example/AWB1",
    }
    assert call("primaryActionOf", order(fulfillment_status="fulfilled"), {}) is None
    assert call("primaryActionOf", order(cancelled_at="2026-08-01T00:00:00Z"), {}) is None
    delivered = order(fulfillments=[{"shipment_status": "delivered"}])
    assert call("primaryActionOf", delivered, {"exchange_unprocessed": True}) is None
    assert call("primaryActionOf", None, {}) is None


@needs_node
@pytest.mark.parametrize(
    "kw,thread,text",
    [
        ({"cancelled_at": "2026-08-01T00:00:00Z"}, {}, "This order was cancelled. Nothing is due."),
        (
            {"fulfillments": [{"shipment_status": "delivered"}]},
            {},
            "Delivered. Nothing left to do.",
        ),
        (
            {},
            {"exchange_unprocessed": True},
            "The customer asked for an exchange. Process it from the Fulfilment tab.",
        ),
        (
            {"fulfillment_status": "fulfilled"},
            {},
            "With the courier. Track it from the Fulfilment tab.",
        ),
        ({}, {}, "Waiting for the customer to confirm the order."),
        ({"confirmation_status": "confirmed"}, {}, "Not dispatched yet."),
    ],
)
def test_next_step_of(kw: dict[str, object], thread: dict[str, object], text: str) -> None:
    assert call("nextStepOf", order(**kw), thread) == text


@needs_node
def test_next_step_of_without_order_is_empty() -> None:
    assert call("nextStepOf", None, {}) == ""


@needs_node
@pytest.mark.parametrize(
    "kw,line",
    [
        ({"amount_due_on_delivery": "950.00"}, "COD ₹950 due"),
        ({}, "COD ₹1,499 due"),
        ({"financial_status": "paid"}, "COD, collected"),
        ({"is_cod": False, "financial_status": "paid"}, "Paid online"),
        ({"is_cod": False}, "Payment pending"),
        ({"cancelled_at": "2026-08-01T00:00:00Z"}, "Nothing due"),
    ],
)
def test_pay_line_of(kw: dict[str, object], line: str) -> None:
    assert call("payLineOf", order(**kw)) == line


@needs_node
def test_format_money() -> None:
    assert call("formatMoney", "1499.00", "INR") == "₹1,499"
    assert call("formatMoney", "1499.50", "INR") == "₹1,499.5"
    assert call("formatMoney", "20.00", "USD") == "20 USD"
    assert call("formatMoney", None, "INR") == ""


@needs_node
def test_bar_model_with_order() -> None:
    thread = {"customer_name": "Priya Shah", "phone": "+919876500001"}
    model = call("barModel", thread, order(confirmation_status="confirmed"))
    assert model["name"] == "Priya Shah" and model["phone"] == "+919876500001"
    assert model["hasOrder"] is True and model["orderName"] == "tavas1"
    assert model["amount"] == "₹1,499" and model["payLine"] == "COD ₹1,499 due"
    assert model["stageLabel"] == "Confirmed" and model["cancelled"] is False
    assert [d["state"] for d in model["dots"]] == ["done", "now", "todo", "todo", "todo"]
    assert [d["label"] for d in model["dots"]] == [
        "Placed",
        "Confirmed",
        "Address",
        "Dispatched",
        "Delivered",
    ]
    assert model["primary"] == {"id": "dispatch", "label": "Dispatch"}
    assert model["nextStep"] == "Not dispatched yet."


@needs_node
def test_bar_model_without_order_and_cancelled() -> None:
    model = call("barModel", {"phone": "+919876500002"}, None)
    assert model["name"] == "+919876500002" and model["hasOrder"] is False
    assert model["primary"] is None and model["dots"] == [] and model["nextStep"] == ""
    cancelled = call("barModel", {"phone": "+91"}, order(cancelled_at="2026-08-01T00:00:00Z"))
    assert cancelled["cancelled"] is True and cancelled["stageLabel"] == "Cancelled"
    assert cancelled["dots"] == [] and cancelled["primary"] is None
