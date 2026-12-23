# Chats inbox redesign Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Rebuild the admin chats page (`/admin/ui/chats.html`) as the owner-approved mockup A with the single-row header (header 3): lanes in the queue, one header bar across chat and order panel, order panel in four tabs.

**Architecture:** Two additive read-only keys on the existing conversations endpoints (`order_state` per list row, `confirmation_status` per order in the thread detail). All lane / stage / action / wording logic lives in one pure, node-testable script (`chat_state.js`); a thin DOM script (`chat_bar.js`) draws the header bar from it; `order_tabs.js` owns the tab strip. `chats.html` is restructured with every existing element id kept, so the order-action scripts (`order_*.js`, `exchange_start.js`) are not edited.

**Tech Stack:** Python 3.12 / FastAPI / pytest (backend keys); static vanilla JS + CSS under `backend/app/admin/static/` (no build step); node-driven pytest tests for JS; ruff.

Spec: `docs/superpowers/specs/2026-12-23-chats-inbox-redesign-design.md`. Visual reference: `docs/design/chats-mockup/index.html` (+ `mock.css`, `core.js`, `data.js`), open it via `py -m http.server 8767` from the repo root at `http://localhost:8767/docs/design/chats-mockup/index.html`.

## Global Constraints

- Work on a feature branch in a worktree (`feat/chats-inbox-redesign`), never on `main`. Never `git push`; never merge into `main` without explicit owner approval (Vercel deploys from `main`).
- Backend changes are additive keys only: no schema change, no migration, no new store method, no change to any existing response key.
- No new mutation. The header bar's primary button only opens or focuses an existing control (spec 6.2). The order-action scripts (`order_edit.js`, `order_fulfil.js`, `order_paid.js`, `order_cancel.js`, `order_items_edit.js`, `exchange_start.js`, `tracking_label.js`, `wa_format.js`) are NOT edited.
- Every `id` pinned in `backend/tests/admin/test_admin_hooks.py` `CHATS_IDS` stays in `chats.html`. New ids are added to that list.
- Admin CSP is `default-src 'self'; style-src 'self' 'unsafe-inline'`: no inline `<script>`, no CDN, no remote fonts. `chats.html` must keep `<link rel="stylesheet" href="tokens.css" />` and `base.css`, and must contain no `<style>` block.
- API data is inserted with `textContent` / `createElement` only, never `innerHTML` (the page does this today).
- Python style (`.claude/rules/python/python-style.md`): full type hints, no bare `except`, no `print()`, `ruff` clean. JS style: match `chats.js` (2-space indent, double quotes, `const`/`let`, semicolons).
- Run Python via `py -3` (bare `python` is not on PATH on this machine). Run all pytest commands from `d:\bhvaesh_automation\backend`.
- Compliance grep after writing any `.py` under `app/`: `grep -nE "sk-[A-Za-z0-9]{20,}|AIza[0-9A-Za-z_-]{30,}|shpat_[A-Za-z0-9]{16,}|shpss_[A-Za-z0-9]{16,}|EAA[A-Za-z0-9]{40,}|api[_-]?key\s*=\s*['\"][^'\"]+" <file>` must return nothing.
- Copy (user-facing text): sentence case, plain verbs, no emojis. Exact strings are given in the tasks; use them verbatim.
- Function names sliced by the existing node tests (`test_thread_keyboard_js.py`, `test_template_filter_js.py`) must keep their names: `el`, `threadRowLabel`, `markActiveThreadRow`, `onThreadRowKeydown`, `renderThreadRows`, `applyThreadFilters`, `renderFilterChips`, `threadListKey` and the rest those files slice.

## File map

| File | Responsibility |
|---|---|
| `backend/app/admin/router.py` | `order_state_of()` helper + `order_state` key in the list; `_confirmation_status()` helper + `confirmation_status` key per order in the detail |
| `backend/tests/admin/test_views.py` | Tests for both keys (append at end of file; reuse `_seed_order_for_thread`, `_send_ai_message`) |
| `backend/app/admin/static/chat_state.js` (new) | Pure functions: `laneOf`, `reasonOf`, `groupByLane`, `stageOf`, `primaryActionOf`, `nextStepOf`, `payLineOf`, `formatMoney`, `barModel` |
| `backend/tests/admin/test_chat_state_js.py` (new) | node-driven tests for `chat_state.js` |
| `backend/app/admin/static/order_tabs.js` (new) | Tab strip behaviour: `OrderTabs.select(id)`, click + arrow keys |
| `backend/app/admin/static/chat_bar.js` (new) | `ChatBar.render(thread, order)`: draws the header bar; More menu; primary action |
| `backend/app/admin/static/chats.html` | New skeleton (app bar, queue, bar, conversation, tabbed panel), all ids kept |
| `backend/app/admin/static/chats.css` | Layout + restyle to match the mockup |
| `backend/app/admin/static/chats.js` | Lanes in `renderThreadRows`, cross-lane keyboard, bar wiring |
| `backend/tests/admin/test_admin_hooks.py`, `test_static_mount.py`, `test_design_system.py` | Updated only where they pin the old structure |
| `backend/tests/admin/test_thread_keyboard_js.py` | Harness adapted to lanes; 4 new lane tests |
| `backend/tests/admin/test_chats_skeleton.py` (new) | Skeleton ids, tab panel contents, scripts, header bar markup |
| `docs/memory/api_registry.md`, `component_registry.md`, `docs/FR/_pipeline_status.md` | Registry + status updates (Task 7) |

---

### Task 1: List rows carry `order_state`

**Files:**
- Modify: `backend/app/admin/router.py` (add helper next to `_order_summary`, ~line 1174; add key in `list_conversations` result dict, ~line 1148-1163)
- Test: `backend/tests/admin/test_views.py` (append)

**Interfaces:**
- Produces: `order_state_of(order: Order) -> str` returning one of `"open" | "dispatched" | "delivered" | "cancelled"`; each list row gains `"order_state": str | None` (None when the customer has no mirrored order). Computed from the most recently updated mirrored order of that phone.

- [ ] **Step 1: Write the failing tests** (append to `backend/tests/admin/test_views.py`)

```python
def _list_row(client: TestClient, phone: str) -> dict[str, object]:
    rows = client.get("/admin/conversations").json()["threads"]
    return next(r for r in rows if r["phone"] == phone)


def test_conversations_list_order_state_open_for_unfulfilled_order(client: TestClient) -> None:
    login(client)
    phone = "+919876500101"
    _seed_order_for_thread(order_name="tavas9101", phone=phone, order_gid="gid://shopify/Order/9101")
    assert _list_row(client, phone)["order_state"] == "open"


def test_conversations_list_order_state_dispatched_for_fulfilled_order(client: TestClient) -> None:
    login(client)
    phone = "+919876500102"
    _seed_order_for_thread(
        order_name="tavas9102", phone=phone, order_gid="gid://shopify/Order/9102", fulfilled=True
    )
    assert _list_row(client, phone)["order_state"] == "dispatched"


def test_conversations_list_order_state_delivered(client: TestClient) -> None:
    login(client)
    phone = "+919876500103"
    _seed_order_for_thread(
        order_name="tavas9103",
        phone=phone,
        order_gid="gid://shopify/Order/9103",
        fulfilled=True,
        shipment_status="delivered",
    )
    assert _list_row(client, phone)["order_state"] == "delivered"


def test_conversations_list_order_state_cancelled_wins(client: TestClient) -> None:
    login(client)
    phone = "+919876500104"
    _seed_order_for_thread(
        order_name="tavas9104",
        phone=phone,
        order_gid="gid://shopify/Order/9104",
        cancelled_at="2026-08-20T10:00:00+05:30",
        fulfilled=True,
        shipment_status="delivered",
    )
    assert _list_row(client, phone)["order_state"] == "cancelled"


def test_conversations_list_order_state_null_without_an_order(client: TestClient) -> None:
    login(client)
    phone = "+919876500105"
    _send_ai_message(phone, "hi", "hello")
    assert _list_row(client, phone)["order_state"] is None
```

- [ ] **Step 2: Run to verify they fail**

Run: `py -3 -m pytest tests/admin/test_views.py -k order_state -q`
Expected: 5 FAILED with `KeyError: 'order_state'`.

- [ ] **Step 3: Implement**

In `router.py`, add above `_order_summary`:

```python
def order_state_of(order: Order) -> str:
    """Coarse state of one order for the chat list: cancelled > delivered > dispatched > open.

    Read-only, derived from fields the mirror already carries (no extra query). "dispatched" means a
    fulfillment exists or Shopify reports the order fulfilled/partial; "delivered" means any
    fulfillment's shipment_status is "delivered".
    """
    if order.cancelled_at:
        return "cancelled"
    if any(f.shipment_status == "delivered" for f in order.fulfillments):
        return "delivered"
    if order.fulfillments or (order.fulfillment_status or "").lower() in {"fulfilled", "partial"}:
        return "dispatched"
    return "open"
```

In `list_conversations`, in the per-thread loop right after `order_names = [...]` add:

```python
        order_state = (
            order_state_of(orders_sorted_for_name[0]) if orders_sorted_for_name else None
        )
```

and add `"order_state": order_state,` to the appended dict (after `"order_names": order_names,`).

- [ ] **Step 4: Run to verify they pass**

Run: `py -3 -m pytest tests/admin/test_views.py -k order_state -q`
Expected: 5 passed. **If `dispatched`/`delivered` fail with `"open"`**: the batched read `find_mirrored_orders_by_phones` may not hydrate `fulfillments`. Check `app/store/postgres.py` and `app/store/memory.py` for that method; if it omits fulfillments, make `order_state_of` rely on `fulfillment_status` for "dispatched" and add the missing `shipment_status` hydration to the batched read ONLY if it is a one-line parity fix with `find_mirrored_orders_by_phone` (same query shape); otherwise stop and report BLOCKED, do not add queries to the list path.

- [ ] **Step 5: Regression + lint + commit**

Run: `py -3 -m pytest tests/admin -q` then `py -3 -m ruff check app/admin/router.py tests/admin/test_views.py` and `py -3 -m ruff format --check app/admin/router.py`.
Expected: all green.

```bash
git add backend/app/admin/router.py backend/tests/admin/test_views.py
git commit -m "feat(admin): chat list rows carry order_state"
```

---

### Task 2: Thread detail orders carry `confirmation_status`

**Files:**
- Modify: `backend/app/admin/router.py` (`get_conversation_thread`, line ~1344; new helper next to `_case_open`)
- Test: `backend/tests/admin/test_views.py` (append)

**Interfaces:**
- Consumes: `c.ingest.get_mapping_status(order_gid: str) -> str | None` (exists, `app/store/base.py`).
- Produces: each element of `orders[]` in `GET /admin/conversations/{id}` gains `"confirmation_status": str | None` (the `order_mappings.status`: `pending`, `template_sent`, `confirmed`, ...; None if there is no mapping or the lookup fails).

- [ ] **Step 1: Write the failing tests** (append)

```python
def test_thread_detail_orders_carry_confirmation_status(client: TestClient) -> None:
    login(client)
    thread_id = _seed_order_for_thread(
        order_name="tavas9201",
        phone="+919876500201",
        order_gid="gid://shopify/Order/9201",
        mapping_status="confirmed",
    )
    order = client.get(f"/admin/conversations/{thread_id}").json()["orders"][0]
    assert order["confirmation_status"] == "confirmed"


def test_thread_detail_confirmation_status_pending_by_default(client: TestClient) -> None:
    login(client)
    thread_id = _seed_order_for_thread(
        order_name="tavas9202", phone="+919876500202", order_gid="gid://shopify/Order/9202"
    )
    order = client.get(f"/admin/conversations/{thread_id}").json()["orders"][0]
    assert order["confirmation_status"] == "pending"


def test_thread_detail_confirmation_status_degrades_when_lookup_raises(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    login(client)
    thread_id = _seed_order_for_thread(
        order_name="tavas9203", phone="+919876500203", order_gid="gid://shopify/Order/9203"
    )

    async def _boom(_gid: str) -> str | None:
        raise RuntimeError("order_mappings unavailable")

    monkeypatch.setattr(get_container().ingest, "get_mapping_status", _boom)

    resp = client.get(f"/admin/conversations/{thread_id}")
    assert resp.status_code == 200
    assert resp.json()["orders"][0]["confirmation_status"] is None
```

- [ ] **Step 2: Run to verify they fail**

Run: `py -3 -m pytest tests/admin/test_views.py -k confirmation_status -q`
Expected: 3 FAILED (`KeyError: 'confirmation_status'`).

- [ ] **Step 3: Implement**

Add next to `_case_open`:

```python
async def _confirmation_status(c: Container, order_gid: str) -> str | None:
    """The order's confirmation status (order_mappings.status), or None if unknown.

    Read-only and best-effort: a failed lookup degrades to None (the header bar then shows the
    Confirmed step as not reached) and never fails the thread detail.
    """
    try:
        return await c.ingest.get_mapping_status(order_gid)
    except Exception as exc:
        logger.warning("admin mapping-status lookup degraded: type=%s", type(exc).__name__)
        return None
```

Replace the `order_summaries = [...]` line in `get_conversation_thread` with:

```python
    order_summaries: list[dict[str, object]] = []
    for o in orders_sorted:
        summary = _order_summary(o, exchanges_by_order_gid.get(o.gid))
        summary["confirmation_status"] = await _confirmation_status(c, o.gid)
        order_summaries.append(summary)
```

- [ ] **Step 4: Run to verify they pass**

Run: `py -3 -m pytest tests/admin/test_views.py -k "confirmation_status or order_state" -q`
Expected: 8 passed.

- [ ] **Step 5: Full regression, lint, compliance grep, commit**

Run: `py -3 -m pytest tests/admin tests/store -q`; `py -3 -m ruff check app/admin/router.py tests/admin/test_views.py`; `py -3 -m ruff format --check app/admin/router.py`; the compliance grep on `app/admin/router.py` (must be empty); `py -3 -m mypy app/admin/router.py` (clean).

```bash
git add backend/app/admin/router.py backend/tests/admin/test_views.py
git commit -m "feat(admin): thread detail orders carry confirmation_status"
```

---

### Task 3: `chat_state.js` (pure logic, no DOM)

**Files:**
- Create: `backend/app/admin/static/chat_state.js`
- Test: `backend/tests/admin/test_chat_state_js.py` (create)

**Interfaces:**
- Produces (all on `ChatState`, also `module.exports` for node): 
  - `STAGES = ["Placed","Confirmed","Address","Dispatched","Delivered"]`, `LANES = [{id:"needs",label:"Needs you"},{id:"bot",label:"Bot handling"},{id:"done",label:"Done"}]`
  - `laneOf(thread) -> "needs"|"bot"|"done"`; `reasonOf(thread) -> string`; `groupByLane(threads) -> [{id,label,threads}]` (non-empty lanes only, lane order fixed, input order kept)
  - `stageOf(order|null) -> null | {cancelled:boolean,index:number,label:string}` (cancelled: `index -1`)
  - `primaryActionOf(order|null, thread) -> null | {id:"exchange"|"track"|"dispatch", label:string, url?:string}`
  - `nextStepOf(order|null, thread) -> string`; `payLineOf(order) -> string`; `formatMoney(amount, currency) -> string`
  - `barModel(thread, order|null) -> {name, phone, hasOrder, orderName, payLine, amount, stageLabel, cancelled, dots:[{label,state:"done"|"now"|"todo"}], primary, nextStep}`

- [ ] **Step 1: Write the failing tests** (`backend/tests/admin/test_chat_state_js.py`)

```python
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
    dispatched = order(
        fulfillment_status="fulfilled", tracking_url="https://track.example/AWB1"
    )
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
        ({"fulfillments": [{"shipment_status": "delivered"}]}, {}, "Delivered. Nothing left to do."),
        ({}, {"exchange_unprocessed": True}, "The customer asked for an exchange. Process it from the Fulfilment tab."),
        ({"fulfillment_status": "fulfilled"}, {}, "With the courier. Track it from the Fulfilment tab."),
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
        "Placed", "Confirmed", "Address", "Dispatched", "Delivered",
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
```

- [ ] **Step 2: Run to verify they fail**

Run: `py -3 -m pytest tests/admin/test_chat_state_js.py -q`
Expected: FAIL (`Cannot find module .../chat_state.js`). If node is missing the tests skip: install node or report BLOCKED; do not proceed without a node run.

- [ ] **Step 3: Implement `backend/app/admin/static/chat_state.js`**

```js
// Pure logic for the admin chats page: queue lanes, order stage, header-bar wording and the one
// primary action. No DOM here so it can be unit-tested under node (see test_chat_state_js.py).
(function (root) {
  const STAGES = ["Placed", "Confirmed", "Address", "Dispatched", "Delivered"];
  const LANES = [
    { id: "needs", label: "Needs you" },
    { id: "bot", label: "Bot handling" },
    { id: "done", label: "Done" },
  ];
  const ADDRESS_CONFIRMED_TAG = "address-confirmed";

  function laneOf(t) {
    if (t.ai_paused || t.case_open || t.exchange_unprocessed || t.ai_muted) return "needs";
    if (t.order_state === "delivered" || t.order_state === "cancelled") return "done";
    return "bot";
  }

  const ORDER_STATE_REASON = {
    open: "Not dispatched",
    dispatched: "Dispatched",
    delivered: "Delivered",
    cancelled: "Cancelled",
  };

  function reasonOf(t) {
    if (t.case_open) return "Complaint open";
    if (t.exchange_unprocessed) return "Exchange requested";
    if (t.ai_paused) return "Waiting for you";
    if (t.ai_muted) return "No AI";
    return ORDER_STATE_REASON[t.order_state] || "";
  }

  function groupByLane(threads) {
    const groups = LANES.map((l) => ({ id: l.id, label: l.label, threads: [] }));
    for (const t of threads) groups.find((g) => g.id === laneOf(t)).threads.push(t);
    return groups.filter((g) => g.threads.length > 0);
  }

  function isDispatched(order) {
    const status = String(order.fulfillment_status || "").toLowerCase();
    return (order.fulfillments || []).length > 0 || status === "fulfilled" || status === "partial";
  }

  function isDelivered(order) {
    return (order.fulfillments || []).some((f) => f.shipment_status === "delivered");
  }

  function stageOf(order) {
    if (!order) return null;
    if (order.cancelled_at) return { cancelled: true, index: -1, label: "Cancelled" };
    let index = 0;
    if (order.confirmation_status === "confirmed") index = 1;
    if ((order.tags || []).includes(ADDRESS_CONFIRMED_TAG)) index = Math.max(index, 2);
    if (isDispatched(order)) index = 3;
    if (isDelivered(order)) index = 4;
    return { cancelled: false, index, label: STAGES[index] };
  }

  function primaryActionOf(order, thread) {
    const stage = stageOf(order);
    if (!stage || stage.cancelled || stage.index === 4) return null;
    if (thread && thread.exchange_unprocessed) return { id: "exchange", label: "Process exchange" };
    if (stage.index === 3) {
      return order.tracking_url
        ? { id: "track", label: "Track parcel", url: order.tracking_url }
        : null;
    }
    return { id: "dispatch", label: "Dispatch" };
  }

  function nextStepOf(order, thread) {
    const stage = stageOf(order);
    if (!stage) return "";
    if (stage.cancelled) return "This order was cancelled. Nothing is due.";
    if (stage.index === 4) return "Delivered. Nothing left to do.";
    if (thread && thread.exchange_unprocessed) {
      return "The customer asked for an exchange. Process it from the Fulfilment tab.";
    }
    if (stage.index === 3) return "With the courier. Track it from the Fulfilment tab.";
    if (stage.index === 0) return "Waiting for the customer to confirm the order.";
    return "Not dispatched yet.";
  }

  function formatMoney(amount, currency) {
    if (amount === null || amount === undefined || amount === "") return "";
    const n = Number(amount);
    if (!Number.isFinite(n)) return "";
    const text = n.toLocaleString("en-IN", { maximumFractionDigits: 2 });
    return !currency || currency === "INR" ? "\u20B9" + text : text + " " + currency;
  }

  function isPaid(order) {
    return String(order.financial_status || "").toLowerCase() === "paid";
  }

  function payLineOf(order) {
    if (order.cancelled_at) return "Nothing due";
    if (order.is_cod) {
      if (order.amount_due_on_delivery) {
        return "COD " + formatMoney(order.amount_due_on_delivery, order.total_currency) + " due";
      }
      if (isPaid(order)) return "COD, collected";
      return "COD " + formatMoney(order.total_amount, order.total_currency) + " due";
    }
    return isPaid(order) ? "Paid online" : "Payment pending";
  }

  function barModel(thread, order) {
    const base = {
      name: thread.customer_name || thread.phone || "",
      phone: thread.phone || "",
      hasOrder: Boolean(order),
    };
    const stage = stageOf(order);
    if (!stage) {
      return { ...base, orderName: "", payLine: "", amount: "", stageLabel: "", cancelled: false,
        dots: [], primary: null, nextStep: "" };
    }
    const dots = stage.cancelled
      ? []
      : STAGES.map((label, i) => ({
          label,
          state: i < stage.index ? "done" : i === stage.index ? "now" : "todo",
        }));
    return {
      ...base,
      orderName: order.order_name,
      payLine: payLineOf(order),
      amount: formatMoney(order.total_amount, order.total_currency),
      stageLabel: stage.label,
      cancelled: stage.cancelled,
      dots,
      primary: primaryActionOf(order, thread),
      nextStep: nextStepOf(order, thread),
    };
  }

  const api = {
    STAGES, LANES, laneOf, reasonOf, groupByLane, stageOf, primaryActionOf,
    nextStepOf, payLineOf, formatMoney, barModel,
  };
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  else root.ChatState = api;
})(typeof window !== "undefined" ? window : globalThis);
```

- [ ] **Step 4: Run to verify they pass**

Run: `py -3 -m pytest tests/admin/test_chat_state_js.py -q`
Expected: all pass (about 45 cases). If `formatMoney` assertions fail only on grouping (e.g. `1,499` vs `1499`), node lacks full ICU: report it (do not hard-code grouping).

- [ ] **Step 5: Lint + commit**

Run: `py -3 -m ruff check tests/admin/test_chat_state_js.py` and `py -3 -m ruff format tests/admin/test_chat_state_js.py` (the project formats tests with ruff; accept its reformatting of the long parametrize lines).

```bash
git add backend/app/admin/static/chat_state.js backend/tests/admin/test_chat_state_js.py
git commit -m "feat(admin): pure chat state logic for lanes, stages and header bar"
```

---

### Task 4: Page skeleton, tabbed order panel, app bar

After this task the page already has the new layout and works end to end (queue still flat, header still shows the old content, but spans both columns). Nothing is hidden or lost.

**Files:**
- Modify: `backend/app/admin/static/chats.html`, `backend/app/admin/static/chats.css`, `backend/app/admin/static/chats.js` (`renderOrderPanel` only)
- Create: `backend/app/admin/static/order_tabs.js`
- Test: `backend/tests/admin/test_admin_hooks.py` (add new ids, script presence), create `backend/tests/admin/test_chats_skeleton.py`

**Interfaces:**
- Produces: `OrderTabs.select(id)` where `id` is one of `"customer" | "items" | "fulfilment" | "tags"`; it shows that tab panel, sets `aria-selected`, and returns nothing. `OrderTabs.focusFirstControl(containerId)` focuses the first focusable element inside the element with that id (or does nothing if none).
- New element ids: `app-bar`, `queue-toolbar`, `order-next-step`, `order-pick`, `order-body`, `order-tabs`, `tabbtn-customer|items|fulfilment|tags`, `tab-customer|items|fulfilment|tags`.

- [ ] **Step 1: Write the failing tests**

Create `backend/tests/admin/test_chats_skeleton.py`:

```python
"""Skeleton of the redesigned chats page: ids, tab wiring, scripts, CSP-safe markup."""

import re

from fastapi.testclient import TestClient

NEW_IDS = (
    "app-bar queue-toolbar order-next-step order-pick order-body order-tabs "
    "tabbtn-customer tabbtn-items tabbtn-fulfilment tabbtn-tags "
    "tab-customer tab-items tab-fulfilment tab-tags"
).split()

TAB_CONTENT = {
    "tab-customer": ["order-customer"],
    "tab-items": ["order-products", "order-items-edit"],
    "tab-fulfilment": [
        "order-detail", "order-fulfil", "order-paid", "order-exchange",
        "order-exchange-start", "order-cancel",
    ],
    "tab-tags": ["order-tags"],
}


def _html(client: TestClient) -> str:
    return client.get("/admin/ui/chats.html").text


def test_new_skeleton_ids_present(client: TestClient) -> None:
    html = _html(client)
    assert [i for i in NEW_IDS if f'id="{i}"' not in html] == []


def test_each_tab_panel_contains_its_existing_sections(client: TestClient) -> None:
    html = _html(client)
    for panel, ids in TAB_CONTENT.items():
        start = html.index(f'id="{panel}"')
        nxt = [html.find('role="tabpanel"', start + 10)]
        end = nxt[0] if nxt[0] != -1 else html.index("</div>\n  </div>", start)
        chunk = html[start:end]
        for i in ids:
            assert f'id="{i}"' in chunk, (panel, i)


def test_tabs_are_aria_tabs(client: TestClient) -> None:
    html = _html(client)
    assert html.count('role="tab"') == 4
    assert html.count('role="tabpanel"') == 4
    assert 'role="tablist"' in html


def test_new_scripts_load_before_chats_js(client: TestClient) -> None:
    html = _html(client)
    order = [html.index(f'src="{s}"') for s in
             ("chat_state.js", "order_tabs.js", "chat_bar.js", "chats.js")]
    assert order == sorted(order)
    for s in ("chat_state.js", "order_tabs.js", "chat_bar.js"):
        assert client.get(f"/admin/ui/{s}").status_code == 200


def test_app_bar_links_and_no_inline_script_or_style_block(client: TestClient) -> None:
    html = _html(client)
    assert 'href="/admin/ui/"' in html
    assert "<style>" not in html
    assert not re.search(r"<script(?![^>]*\ssrc=)[^>]*>", html)
    assert "Sign out" not in html
```

In `test_admin_hooks.py`, extend `CHATS_IDS` string with the new ids from `NEW_IDS` (append them to the space-separated list).

Also add node test for the tab script in `test_chats_skeleton.py` is NOT needed (small, DOM-only); behaviour is checked in Task 7's browser pass.

- [ ] **Step 2: Run to verify they fail**

Run: `py -3 -m pytest tests/admin/test_chats_skeleton.py tests/admin/test_admin_hooks.py -q`
Expected: FAILs (missing ids / scripts).

- [ ] **Step 3: Implement `order_tabs.js`**

```js
// Tab strip of the order panel (Customer / Items / Fulfilment / Tags). Panels are plain containers
// that hold the existing order sections; the order-action scripts fill them by id and never know
// about the tabs.
(function (root) {
  const IDS = ["customer", "items", "fulfilment", "tags"];

  function select(id) {
    for (const name of IDS) {
      const on = name === id;
      const btn = document.getElementById("tabbtn-" + name);
      const panel = document.getElementById("tab-" + name);
      if (btn) {
        btn.setAttribute("aria-selected", on ? "true" : "false");
        btn.tabIndex = on ? 0 : -1;
      }
      if (panel) panel.hidden = !on;
    }
  }

  function focusFirstControl(containerId) {
    const box = document.getElementById(containerId);
    const first = box && box.querySelector("button, input, select, textarea, a[href]");
    if (first) first.focus();
  }

  function onKeydown(e) {
    const i = IDS.indexOf(e.target.id.replace("tabbtn-", ""));
    if (i < 0 || e.ctrlKey || e.altKey || e.metaKey) return;
    let next = null;
    if (e.key === "ArrowRight") next = IDS[(i + 1) % IDS.length];
    else if (e.key === "ArrowLeft") next = IDS[(i + IDS.length - 1) % IDS.length];
    else if (e.key === "Home") next = IDS[0];
    else if (e.key === "End") next = IDS[IDS.length - 1];
    else return;
    e.preventDefault();
    select(next);
    document.getElementById("tabbtn-" + next).focus();
  }

  function init() {
    const strip = document.getElementById("order-tabs");
    if (!strip) return;
    strip.addEventListener("click", (e) => {
      const btn = e.target.closest("[role=tab]");
      if (btn) select(btn.id.replace("tabbtn-", ""));
    });
    strip.addEventListener("keydown", onKeydown);
    select("customer");
  }

  root.OrderTabs = { select, focusFirstControl };
  if (typeof document !== "undefined") init();
})(typeof window !== "undefined" ? window : globalThis);
```

(`order_tabs.js` is loaded at the end of `<body>`, so the DOM exists when `init()` runs.)

- [ ] **Step 4: Restructure `chats.html`**

Replace the `<div id="app">...</div>` block (keep `<head>`, add nothing to it) with the skeleton below. Keep every pre-existing element exactly as-is (attributes, inline `style="display:none"`, text) and only move it to the place shown. Pre-existing elements are marked `<!-- existing -->`; copy their current markup verbatim from the file (the reply bar, template dialog, emoji popup, status divs, `#load-older-btn`, `#thread-filters`, `#thread-search`, etc.).

```html
<body>
  <div id="app">
    <header id="app-bar">
      <img src="brand-mark-dark.png" alt="Thetavas" width="94" height="20" />
      <nav aria-label="Sections">
        <a href="/admin/ui/chats.html" aria-current="page">Chats</a>
        <a href="/admin/ui/">Settings</a>
      </nav>
    </header>

    <div id="thread-list-pane">
      <div id="queue-toolbar">   <!-- new wrapper -->
        <div id="thread-list-header">   <!-- existing id; now a slim toolbar row -->
          <span class="brand"><span>Conversations</span></span>
          <button id="refresh-btn" class="btn btn-sm">Refresh</button>
        </div>
        <!-- existing: #thread-search input, #thread-filters div -->
      </div>
      <!-- existing: #thread-list, #load-older-btn, #list-status -->
    </div>

    <div id="chat-header">   <!-- existing id and children, moved out of #chat-pane; spans chat + panel -->
      <span id="chat-header-phone"></span>
      <span id="chat-header-actions">
        <!-- existing: #no-ai-indicator, #no-more-ai-btn, #resume-ai-btn (unchanged) -->
      </span>
    </div>

    <div id="chat-pane">
      <!-- existing: #chat-messages, #thread-status, #reply-bar (with #emoji-btn, #template-btn,
           #reply-input, #reply-send-btn, #emoji-popup), #template-dialog..., #reply-status -->
    </div>

    <div id="order-panel">
      <p id="order-next-step"></p>
      <div id="order-empty">No orders for this customer</div>   <!-- existing -->
      <div id="order-pick">
        <span id="order-number"></span>   <!-- existing id -->
        <select id="order-select" style="display:none"></select>   <!-- existing -->
      </div>
      <div id="order-body">
        <div id="order-tabs" role="tablist" aria-label="Order sections">
          <button id="tabbtn-customer" role="tab" type="button" aria-selected="true" aria-controls="tab-customer">Customer</button>
          <button id="tabbtn-items" role="tab" type="button" aria-selected="false" aria-controls="tab-items" tabindex="-1">Items</button>
          <button id="tabbtn-fulfilment" role="tab" type="button" aria-selected="false" aria-controls="tab-fulfilment" tabindex="-1">Fulfilment</button>
          <button id="tabbtn-tags" role="tab" type="button" aria-selected="false" aria-controls="tab-tags" tabindex="-1">Tags</button>
        </div>
        <div id="tab-customer" role="tabpanel" aria-labelledby="tabbtn-customer">
          <div id="order-customer"></div>
        </div>
        <div id="tab-items" role="tabpanel" aria-labelledby="tabbtn-items" hidden>
          <div id="order-products"></div>
          <div id="order-items-edit"></div>
        </div>
        <div id="tab-fulfilment" role="tabpanel" aria-labelledby="tabbtn-fulfilment" hidden>
          <div id="order-detail"></div>
          <div id="order-fulfil" style="display:none"></div>
          <div id="order-paid" style="display:none"></div>
          <div id="order-exchange" style="display:none"></div>
          <div id="order-exchange-start" style="display:none"></div>
          <div id="order-cancel" style="display:none"></div>
        </div>
        <div id="tab-tags" role="tabpanel" aria-labelledby="tabbtn-tags" hidden>
          <div id="order-tags"></div>
        </div>
      </div>
    </div>
  </div>
  <script src="wa_format.js"></script>
  <script src="tracking_label.js"></script>
  <script src="order_edit.js"></script>
  <script src="exchange_start.js"></script>
  <script src="order_fulfil.js"></script>
  <script src="order_paid.js"></script>
  <script src="order_cancel.js"></script>
  <script src="order_items_edit.js"></script>
  <script src="chat_state.js"></script>
  <script src="order_tabs.js"></script>
  <script src="chat_bar.js"></script>
  <script src="chats.js"></script>
</body>
```

The old `<h3>Order Details</h3>` is removed. `chat_bar.js` does not exist yet: create it now as an empty stub file containing only the line `// Header bar renderer. Filled in by Task 6.` so the script tag resolves (Task 6 replaces it). The `chats.html` page must still pass `test_page_links_design_system_and_has_no_inline_style_block`.

- [ ] **Step 5: Panel wiring in `chats.js`**

In `renderOrderPanel(orders)` (function at ~line 620): after `currentOrders = orders;` add

```js
  el("order-body").style.display = orders.length ? "block" : "none";
  el("order-next-step").textContent = "";
```

and at the very end of the branch that renders orders (just before `renderOrderDetail(orders[0]);`) add `OrderTabs.select("customer");` so every thread switch starts on the Customer tab. Do not change anything else in this function.

- [ ] **Step 6: CSS (`chats.css`)**

Add the page grid and restyle, replacing the old `#app { display:flex }` rule. Layout rules (use the mockup `docs/design/chats-mockup/mock.css` as the visual reference; its tokens `--raised`, `--rose-soft`, `--burg-soft`, `--burg-edge`, `--ink-2` are NOT in `tokens.css`, so declare them in a page-scoped `:root` block at the top of `chats.css` named `--chat-raised: #fffdfa; --chat-rose-soft: rgba(138, 95, 90, 0.14); --chat-burg-soft: rgba(99, 24, 47, 0.07); --chat-burg-edge: rgba(99, 24, 47, 0.22); --chat-ink-2: #5c4c46;`):

```css
#app { display: grid; height: 100vh;
  grid-template-columns: 336px minmax(0, 1fr) 372px;
  grid-template-rows: 48px auto minmax(0, 1fr); }
#app-bar { grid-column: 1 / -1; grid-row: 1; display: flex; align-items: center; gap: 28px;
  padding: 0 20px; border-bottom: 1px solid var(--c-line); background: var(--c-bg); }
#app-bar img { display: block; height: 20px; width: auto; }
#app-bar nav { display: flex; gap: 20px; height: 100%; }
#app-bar nav a { display: flex; align-items: center; color: var(--c-muted); text-decoration: none;
  font-weight: 500; border-bottom: 2px solid transparent; margin-bottom: -1px; }
#app-bar nav a[aria-current="page"] { color: var(--c-primary); border-color: var(--c-primary); }
#thread-list-pane { grid-column: 1; grid-row: 2 / span 2; width: auto; }
#chat-header { grid-column: 2 / span 2; grid-row: 2; }
#chat-pane { grid-column: 2; grid-row: 3; min-width: 0; min-height: 0; }
#order-panel { grid-column: 3; grid-row: 3; min-height: 0; overflow-y: auto;
  background: var(--c-surface); border-left: 1px solid var(--c-line); }
```

Also: remove the burgundy `#thread-list-header` styling (it is now a slim toolbar row: transparent background, `var(--c-text)` text, Refresh as a normal ghost button), drop the now-dead `#thread-list-header .brand img`, `#thread-list-header :focus-visible` inverse-outline rules, and the `@media (max-width: 1100px)` rules that referenced the old header; keep `@media (max-width: 1180px) { #app { grid-template-columns: 290px minmax(0, 1fr) 320px; } }`. Style `#order-tabs`/`[role=tab]` like the mockup `.tabs` (gap 18px, bottom border, selected = `--c-primary` with a 2px underline), `#order-pick` as a small row (order name + select), `#order-next-step` as `margin: 16px 20px 0; padding-left: 12px; border-left: 3px solid var(--c-gold); color: var(--chat-ink-2); font-size: .85rem` with `#order-next-step:empty { display: none }`, `#order-body` padding `0 20px 24px`, and `[hidden]` panels must stay hidden (`[role=tabpanel][hidden] { display: none }`). `#chat-header` for now: keep its existing look but make it a bordered surface row spanning both columns.

- [ ] **Step 7: Run tests**

Run: `py -3 -m pytest tests/admin -q`
Expected: green. Update ONLY assertions that pin the old structure (for example a test that expects `brand-mark.png` or the burgundy header, or `<h3>Order Details</h3>`): change the assertion to the new equivalent and say so in the commit body. Do not weaken any other test.

- [ ] **Step 8: Commit**

```bash
git add backend/app/admin/static backend/tests/admin
git commit -m "feat(admin): chats page skeleton with app bar and tabbed order panel"
```

---

### Task 5: Queue lanes

**Files:**
- Modify: `backend/app/admin/static/chats.js` (`threadRowLabel` unchanged; `onThreadRowKeydown`, `renderThreadRows`, new `visibleThreadRows`, `collapsedLanes`), `backend/app/admin/static/chats.css`
- Test: `backend/tests/admin/test_thread_keyboard_js.py` (adapt the harness, add 4 lane tests)

**Interfaces:**
- Consumes: `ChatState.groupByLane(threads)`, `ChatState.reasonOf(thread)` (Task 3).
- Produces: `#thread-list` contains one `<section class="lane" data-lane="needs|bot|done">` per non-empty lane. Each section has `<h2 class="lane-title"><button class="lane-head" aria-expanded="true|false" aria-controls="lane-rows-<id>"><span class="lane-name">Needs you</span><span class="lane-count">3</span></button></h2>` followed by `<div class="lane-rows" id="lane-rows-<id>">` holding `.thread-row` elements. Row children: `.phone` (name, unread badge, `.ts`), `.preview`, `.reason` (text: reason, then ` ` and the first order name when there is one, the order name in `<span class="reason-order">`). A collapsed lane has class `collapsed`; collapsed state survives re-render via module-level `collapsedLanes = new Set()`.

- [ ] **Step 1: Adapt the keyboard harness first (so the existing 22 tests describe the new structure)**

In `test_thread_keyboard_js.py`'s `_HARNESS` string make exactly these changes:

1. Slice two more functions into `pieces` (add to the array, before `renderThreadRows`): `sliceBraced("function visibleThreadRows(")` and `sliceBraced("function buildThreadRow(")`.
2. Provide the module-level state those functions read. Change the `build` factory to take `ChatState` and define `collapsedLanes` inside the evaluated source:

```js
const ChatState = require(process.argv[2]);   // path to chat_state.js, passed by the Python runner
const build = new Function(
  "document", "currentThreadId", "loadThread", "ChatState",
  "const collapsedLanes = new Set();\n" + pieces +
  "\nreturn { renderThreadRows, onThreadRowKeydown, markActiveThreadRow, threadRowLabel };"
);
```
   and pass `ChatState` as the 4th argument where `build(...)` is called. In the Python `_run`, add `str(STATIC / "chat_state.js")` as the extra argv after the harness path (look at how `_run` builds its `subprocess.run` argument list and append it).
3. Extend the `El` stub (class `El`) so the new code runs:

```js
  querySelectorAll(sel) {
    const out = [];
    const walk = (n, inCollapsed) => {
      for (const c of n.children) {
        const collapsed = inCollapsed || c.classList.contains("collapsed");
        if (c.classList.contains("thread-row")) {
          if (sel === ".thread-row" || !collapsed) out.push(c);
        } else walk(c, collapsed);
      }
    };
    walk(this, false);
    return out;
  }
  get textContent() {
    return (this._t || "") + this.children.map((c) => c.textContent).join("");
  }
```
   (replace the stub's existing simple `textContent` getter with the one above; the setter stays). Also make the stub's `classList.toggle(c, on)` remove the class from `className` when `on` is false: `toggle: (c, on) => { if (on) this.cls.add(c); else { this.cls.delete(c); this.className = this.className.split(" ").filter((x) => x !== c).join(" "); } }`.
4. `const rows = () => list.children;` becomes `const rows = () => list.querySelectorAll(".thread-row");` and `doc.querySelectorAll = () => list.querySelectorAll(".thread-row");`.

The 22 existing tests must keep their semantics (Enter/Space activate, arrows/Home/End move focus in visual order without wrapping, modifier keys ignored, focus restored only when a row had focus, scroll kept only with `keepScroll`, `aria-current`). The threads in those tests carry no `order_state` or flags, so they all land in one "bot" lane and their expected indexes are unchanged.

- [ ] **Step 2: Write the new failing lane tests**

Add one new harness op to the same `_HARNESS` (next to `mark`):

```js
  } else if (job.op === "lanes") {
    api.renderThreadRows(job.threads);
    if (job.collapse) list.children.find((l) => l.dataset.lane === job.collapse).children[0].children[0].listeners.click();
    if (job.rerender) api.renderThreadRows(job.threads);
    out = list.children.map((l) => ({
      lane: l.dataset.lane,
      collapsed: l.classList.contains("collapsed"),
      expanded: l.children[0].children[0].getAttribute("aria-expanded"),
      count: l.children[0].children[0].children[1].textContent,
      rows: l.children[1].children.map((r) => ({ id: r.dataset.threadId, reason: r.children[2].textContent })),
    }));
  }
```

and append these tests to `test_thread_keyboard_js.py` (they reuse its `_run` and `needs_node`):

```python
LT = [
    {"thread_id": "p", "phone": "1", "ai_paused": True, "order_names": ["tavas1"], "preview": "a"},
    {"thread_id": "q", "phone": "2", "order_state": "open", "order_names": [], "preview": "b"},
    {"thread_id": "r", "phone": "3", "order_state": "delivered", "order_names": ["tavas3"], "preview": "c"},
]


@needs_node
def test_threads_are_grouped_into_lanes_with_counts_and_reasons() -> None:
    lanes = _run({"op": "lanes", "threads": LT})
    assert [(l["lane"], l["count"]) for l in lanes] == [("needs", "1"), ("bot", "1"), ("done", "1")]
    assert lanes[0]["rows"] == [{"id": "p", "reason": "Waiting for you tavas1"}]
    assert lanes[1]["rows"] == [{"id": "q", "reason": "Not dispatched"}]
    assert lanes[2]["rows"] == [{"id": "r", "reason": "Delivered tavas3"}]


@needs_node
def test_no_threads_render_no_lanes() -> None:
    assert _run({"op": "lanes", "threads": []}) == []


@needs_node
def test_arrow_keys_cross_lanes_in_visual_order() -> None:
    # needs(p) -> bot(q) -> done(r): rows() order is p, q, r
    down = _run({"op": "key", "threads": LT, "from": 0, "key": "ArrowDown"})
    assert down["focusedIndex"] == 1
    end = _run({"op": "key", "threads": LT, "from": 0, "key": "End"})
    assert end["focusedIndex"] == 2
    home = _run({"op": "key", "threads": LT, "from": 2, "key": "Home"})
    assert home["focusedIndex"] == 0


@needs_node
def test_collapsed_lane_survives_rerender_and_is_skipped_by_arrows() -> None:
    lanes = _run({"op": "lanes", "threads": LT, "collapse": "bot", "rerender": True})
    bot = next(l for l in lanes if l["lane"] == "bot")
    assert bot["collapsed"] is True and bot["expanded"] == "false"
    # q is collapsed away, so ArrowDown from p lands on r (index 1 of the visible rows)
    down = _run({"op": "key", "threads": LT, "from": 0, "key": "ArrowDown", "collapse": "bot"})
    assert down["focusedIndex"] == 1
```

For the last test, the `key` op must honour an optional `job.collapse` (click that lane's head after the first render, before sending the key); add one line to the `key` op: `if (job.collapse) list.children.find((l) => l.dataset.lane === job.collapse).children[0].children[0].listeners.click();`. Note `collapsedLanes` is fresh per `build(...)` call, i.e. per node run, so state does not leak between tests; the `rerender` assertion above works because both renders happen in one run.

- [ ] **Step 3: Run to verify failure**

Run: `py -3 -m pytest tests/admin/test_thread_keyboard_js.py -q`
Expected: the 4 new tests FAIL; the 22 existing tests also fail until the harness is adapted AND the implementation below lands (they exercise the new `ChatState` argument).

- [ ] **Step 4: Implement in `chats.js`**

Add above `onThreadRowKeydown`:

```js
// Lanes the operator collapsed; survives the full re-render done on every poll/page/filter change.
const collapsedLanes = new Set();

function visibleThreadRows() {
  return [...el("thread-list").querySelectorAll(".lane:not(.collapsed) .thread-row")];
}
```

Replace the sibling-based navigation in `onThreadRowKeydown`:

```js
  const rows = visibleThreadRows();
  const i = rows.indexOf(row);
  if (e.key === "ArrowDown") target = rows[i + 1] || null;
  else if (e.key === "ArrowUp") target = rows[i - 1] || null;
  else if (e.key === "Home") target = rows[0] || null;
  else if (e.key === "End") target = rows[rows.length - 1] || null;
  else return;
```

(keep the Enter/Space branch and the `ctrl/alt/meta` early return as they are; keep `e.preventDefault(); if (target) target.focus();`).

In `renderThreadRows`, replace the loop body so rows are built inside lane sections:

```js
  for (const group of ChatState.groupByLane(threads)) {
    const lane = document.createElement("section");
    lane.className = "lane lane-" + group.id + (collapsedLanes.has(group.id) ? " collapsed" : "");
    lane.dataset.lane = group.id;
    const title = document.createElement("h2");
    title.className = "lane-title";
    const head = document.createElement("button");
    head.className = "lane-head";
    head.type = "button";
    head.setAttribute("aria-expanded", collapsedLanes.has(group.id) ? "false" : "true");
    head.setAttribute("aria-controls", "lane-rows-" + group.id);
    const laneName = document.createElement("span");
    laneName.className = "lane-name";
    laneName.textContent = group.label;
    const laneCount = document.createElement("span");
    laneCount.className = "lane-count";
    laneCount.textContent = String(group.threads.length);
    head.appendChild(laneName);
    head.appendChild(laneCount);
    head.addEventListener("click", () => {
      const nowCollapsed = !lane.classList.contains("collapsed");
      lane.classList.toggle("collapsed", nowCollapsed);
      if (nowCollapsed) collapsedLanes.add(group.id);
      else collapsedLanes.delete(group.id);
      head.setAttribute("aria-expanded", nowCollapsed ? "false" : "true");
    });
    title.appendChild(head);
    lane.appendChild(title);
    const rowsBox = document.createElement("div");
    rowsBox.className = "lane-rows";
    rowsBox.id = "lane-rows-" + group.id;
    for (const t of group.threads) {
      const row = buildThreadRow(t);   // the existing row-building code, moved into this helper
      rowsBox.appendChild(row);
      if (focusedThreadId !== null && row.dataset.threadId === focusedThreadId) rowToFocus = row;
    }
    lane.appendChild(rowsBox);
    list.appendChild(lane);
  }
```

Extract the existing per-row construction (everything from `const row = document.createElement("div")` through the `addEventListener` calls, with its `open` handler) into `function buildThreadRow(t)` returning `row`; keep every attribute (`tabindex`, `role=button`, `aria-label` via `threadRowLabel`, `aria-current`, `.active`) unchanged, and add the reason line after `.preview`:

```js
    const reason = document.createElement("div");
    reason.className = "reason";
    reason.textContent = ChatState.reasonOf(t);
    const orderName = (t.order_names || [])[0];
    if (orderName) {
      const ord = document.createElement("span");
      ord.className = "reason-order";
      ord.textContent = " " + orderName; // leading space keeps screen readers from fusing the words
      reason.appendChild(ord);
    }
    row.appendChild(reason);
```

(append `.phone`, `.preview`, `.reason` to the row in that order). Add `"order_state:" + t.order_state` to the `threadListKey` fold so a changed state refreshes the list. `markActiveThreadRow` uses `document.querySelectorAll(".thread-row")` and needs no change.

Careful: the `focusedRow`/`list.contains(...)` logic, `keepScroll` and the `list.innerHTML = ""` clear stay exactly as they are.

- [ ] **Step 5: CSS**

Style per the mockup: `.lane-title { margin: 0 }`, `.lane-head` is a full-width flex button (`justify-content: space-between`, `padding: 18px 16px 8px`, display font 17px/600 `var(--c-primary)` for the name, count in `var(--c-muted)` 13px); `.lane.collapsed .lane-rows { display: none }` and a muted name colour when collapsed; `.thread-row` gets `border-left: 3px solid transparent` and `.lane-needs .thread-row { border-left-color: var(--chat-burg-edge) }`, active row `border-left-color: var(--c-primary)` on a `var(--chat-raised)` background; `.thread-row .reason { font-size: .78rem; color: var(--c-muted); margin-top: .15rem }`, `.lane-needs .thread-row .reason { color: var(--c-primary); font-weight: 600 }`, `.reason-order { margin-left: .5rem; font-weight: 400; color: var(--c-muted) }`. Keep `.thread-row:focus-visible { outline-offset: -2px; }`. Row padding stays as today (`.75rem 1rem`).

- [ ] **Step 6: Run tests and commit**

Run: `py -3 -m pytest tests/admin -q` (green), `py -3 -m ruff check tests/admin && py -3 -m ruff format tests/admin/test_thread_keyboard_js.py`.

```bash
git add backend/app/admin/static backend/tests/admin
git commit -m "feat(admin): group the chat queue into lanes with cross-lane keyboard access"
```

---

### Task 6: Header bar

**Files:**
- Replace: `backend/app/admin/static/chat_bar.js` (the stub from Task 4)
- Modify: `backend/app/admin/static/chats.html` (`#chat-header` contents), `backend/app/admin/static/chats.css`, `backend/app/admin/static/chats.js` (three small call sites)
- Test: extend `backend/tests/admin/test_chats_skeleton.py`

**Interfaces:**
- Consumes: `ChatState.barModel(thread, order)` (Task 3); `OrderTabs.select`, `OrderTabs.focusFirstControl` (Task 4).
- Produces: `ChatBar.render(thread, order)` where `thread` is a list-row object (or `{ phone }` when unknown) and `order` an element of `orders[]` or `null`.

- [ ] **Step 1: Failing tests** (append to `test_chats_skeleton.py`)

```python
BAR_IDS = (
    "chat-header-phone chat-header-number bar-order bar-order-name bar-pay bar-amount "
    "bar-dots bar-stage bar-more bar-more-menu bar-primary chat-header-actions "
    "no-ai-indicator no-more-ai-btn resume-ai-btn"
).split()


def test_header_bar_markup(client: TestClient) -> None:
    html = _html(client)
    assert [i for i in BAR_IDS if f'id="{i}"' not in html] == []
    start = html.index('id="bar-more-menu"')
    end = html.index("</div>", start)
    menu = html[start:end]
    assert 'id="no-more-ai-btn"' in menu and 'id="resume-ai-btn"' in menu


def test_header_bar_is_labelled_region_and_primary_is_hidden_by_default(
    client: TestClient,
) -> None:
    html = _html(client)
    assert 'id="chat-header"' in html and 'aria-label="Customer and order"' in html
    assert re.search(r'id="bar-primary"[^>]*\bhidden\b', html)
```

Add the new ids to `CHATS_IDS` in `test_admin_hooks.py`.

- [ ] **Step 2: Run to verify failure**

Run: `py -3 -m pytest tests/admin/test_chats_skeleton.py -q`
Expected: the two new tests FAIL.

- [ ] **Step 3: Header markup in `chats.html`**

Replace the contents of `<div id="chat-header">` with (keep the existing AI buttons' ids, text and inline `style="display:none"`):

```html
    <div id="chat-header" role="region" aria-label="Customer and order">
      <div class="bar-who">
        <span id="chat-header-phone"></span>
        <span id="chat-header-number"></span>
      </div>
      <span class="bar-sep" aria-hidden="true"></span>
      <div id="bar-order" class="bar-order" hidden>
        <span id="bar-order-name"></span>
        <span id="bar-pay"></span>
      </div>
      <span id="bar-amount" hidden></span>
      <span id="bar-dots" class="bar-dots" role="img" hidden></span>
      <span id="bar-stage" hidden></span>
      <span class="bar-grow"></span>
      <span id="chat-header-actions">
        <span id="no-ai-indicator" style="display:none">No AI</span>
        <span class="bar-more">
          <button id="bar-more" type="button" aria-haspopup="menu" aria-expanded="false" aria-controls="bar-more-menu">More</button>
          <div id="bar-more-menu" role="menu" hidden>
            <button id="no-more-ai-btn" role="menuitem" style="display:none">No more AI</button>
            <button id="resume-ai-btn" role="menuitem" style="display:none">Resume AI</button>
          </div>
        </span>
        <button id="bar-primary" type="button" hidden></button>
      </span>
    </div>
```

- [ ] **Step 4: Implement `chat_bar.js`**

```js
// Draws the header bar (customer, order, amount, progress dots, More menu, one primary action).
// All wording and rules come from ChatState; this file only maps the model onto the DOM.
(function (root) {
  const byId = (id) => document.getElementById(id);
  let primary = null; // the action currently shown on the primary button

  function setText(id, text) {
    const node = byId(id);
    node.textContent = text;
    node.hidden = !text;
  }

  function renderDots(model) {
    const box = byId("bar-dots");
    box.textContent = "";
    box.hidden = model.dots.length === 0;
    if (box.hidden) return;
    box.setAttribute("aria-label", "Order progress: " + model.stageLabel);
    model.dots.forEach((d, i) => {
      if (i > 0) {
        const bar = document.createElement("u");
        if (d.state !== "todo") bar.className = "d";
        box.appendChild(bar);
      }
      const dot = document.createElement("i");
      dot.className = d.state === "done" ? "d" : d.state === "now" ? "n" : "";
      box.appendChild(dot);
    });
  }

  function render(thread, order) {
    const model = ChatState.barModel(thread || {}, order || null);
    byId("chat-header-phone").textContent = model.name;
    byId("chat-header-number").textContent = model.name === model.phone ? "" : model.phone;
    byId("bar-order").hidden = !model.hasOrder;
    byId("bar-order-name").textContent = model.orderName;
    byId("bar-pay").textContent = model.payLine;
    setText("bar-amount", model.amount);
    renderDots(model);
    setText("bar-stage", model.stageLabel);
    byId("order-next-step").textContent = model.nextStep;

    primary = model.primary;
    const btn = byId("bar-primary");
    btn.hidden = !primary;
    btn.textContent = primary ? primary.label : "";
    if (primary) btn.setAttribute("aria-describedby", "order-next-step");
    else btn.removeAttribute("aria-describedby");
  }

  function runPrimary() {
    if (!primary) return;
    if (primary.id === "track") {
      // Only ever open a plain web link from the store's tracking data.
      if (/^https?:\/\//i.test(primary.url)) window.open(primary.url, "_blank", "noopener,noreferrer");
      return;
    }
    OrderTabs.select("fulfilment");
    OrderTabs.focusFirstControl(primary.id === "exchange" ? "order-exchange" : "order-fulfil");
  }

  function setMenu(open) {
    const menu = byId("bar-more-menu");
    menu.hidden = !open;
    byId("bar-more").setAttribute("aria-expanded", open ? "true" : "false");
    if (open) {
      const first = [...menu.querySelectorAll("button")].find((b) => b.style.display !== "none");
      if (first) first.focus();
    }
  }

  function init() {
    byId("bar-primary").addEventListener("click", runPrimary);
    byId("bar-more").addEventListener("click", () => setMenu(byId("bar-more-menu").hidden));
    byId("bar-more-menu").addEventListener("click", () => setMenu(false));
    document.addEventListener("click", (e) => {
      if (!byId("bar-more-menu").hidden && !e.target.closest(".bar-more")) setMenu(false);
    });
    byId("bar-more-menu").addEventListener("keydown", (e) => {
      if (e.key === "Escape") { setMenu(false); byId("bar-more").focus(); }
    });
  }

  root.ChatBar = { render };
  if (typeof document !== "undefined") init();
})(typeof window !== "undefined" ? window : globalThis);
```

- [ ] **Step 5: Wire it in `chats.js` (three call sites, nothing else)**

1. In `loadThread`, replace the two lines that set `el("chat-header-phone").textContent = headerName ? ... : ...` (including the preceding `const headerName = ...`) with: `ChatBar.render(threadMeta || { phone: phone }, null);` (instant header while the detail loads; the order part stays empty until the detail arrives).
2. In `renderOrderDetail(order)`, as the first statement: `ChatBar.render(currentThreadMeta(), order);` and add (near `renderOrderPanel`)

```js
function currentThreadMeta() {
  return allThreads.find((t) => t.thread_id === currentThreadId) || { phone: currentPhone };
}
```

3. In the `!orders.length` branch of `renderOrderPanel`, before the `return`: `ChatBar.render(currentThreadMeta(), null);`.

The `isMuted`/`isPaused` button toggling code in `loadThread` is untouched: the buttons keep their ids and now sit in the More menu. After that code runs, make the More button disappear only if both buttons are hidden: they never are (one of "No more AI" / "Resume AI" is always shown), so no extra logic is needed.

- [ ] **Step 6: CSS**

Style `#chat-header` as one 64px-ish row: `display: flex; align-items: center; gap: 14px; margin: 12px 20px; padding: 10px 16px; background: var(--chat-raised); border: 1px solid var(--c-line); border-radius: 14px; box-shadow: 0 1px 0 rgba(61,47,42,.04), 0 6px 20px -12px rgba(61,47,42,.25)`; container-query narrowing from `mock.css` (`container-type: inline-size` on `#chat-header` and the `@container (max-width: 800px)` wrap rule: `flex-wrap: wrap; row-gap: 10px`, `.bar-grow { display: none }`, `#chat-header-actions { margin-left: auto }`). `#chat-header-phone`: display font 21px/600 `var(--c-primary)`, ellipsis, `max-width: 300px`, `flex: 0 1 auto`; `#chat-header-number` muted 12.5px, below the name (put name and number in a column in `.bar-who`). `.bar-sep` 1px divider. `#bar-order-name` display font 16px/600; `#bar-pay` muted 12px; `#bar-amount` display font 19px/600. `.bar-dots` styles for `i`, `u`, `.d`, `.n` copied from `.s3 .mini` in `mock.css` (rename selectors to `.bar-dots i/u`, same sizes/colours). `#bar-stage` 13px/600. `#bar-more` and `#bar-primary` use the existing button look: `#bar-more` ghost (`border: 1px solid var(--c-input-border); color: var(--c-text)`), `#bar-primary` filled `var(--c-primary)` white text 600 weight, radius 9px; `#bar-more-menu` an absolutely positioned popover under More (`position: absolute; right: 0; top: calc(100% + 6px); min-width: 170px; background: var(--chat-raised); border: 1px solid var(--c-line); border-radius: 10px; padding: 4px; box-shadow: var(--shadow-1); z-index: 20`) with menu buttons full-width, left aligned; `.bar-more { position: relative }`; `[hidden] { display: none !important }` for the bar's hideable children. Keep the existing `#no-more-ai-btn` danger styling and `#no-ai-indicator` pill. Respect `prefers-reduced-motion` (no new animations).

- [ ] **Step 7: Run tests and commit**

Run: `py -3 -m pytest tests/admin -q` (green), `py -3 -m ruff check tests/admin`.

```bash
git add backend/app/admin/static backend/tests/admin
git commit -m "feat(admin): single-row customer and order header bar"
```

---

### Task 7: Verification, docs and handoff

**Files:**
- Modify: `docs/memory/api_registry.md`, `docs/memory/component_registry.md`, `docs/FR/_pipeline_status.md`, `docs/memory/error_learnings.md` (only if something non-obvious was learned)
- Create (scratchpad, NOT in the repo): a fixture page for screenshots

- [ ] **Step 1: Full suite**

Run: `py -3 -m pytest -q` (whole backend suite), `py -3 -m ruff check app tests`, `py -3 -m ruff format --check` on every file this branch touched, `py -3 -m mypy app` (clean).
Expected: all green. Report exact counts (baseline on `main` is 4193 passed / 189 skipped; this branch adds tests, so passed must be higher and skipped unchanged). The roughly 19 older files that already fail `ruff format --check` on `main` are not this task's concern; do not reformat them.

- [ ] **Step 2: Visual check against the mockup with a fixture**

In the scratchpad directory, create a copy of `chats.html` (rewrite the `src`/`href` of the page's own scripts and styles to absolute `http://localhost:<port>/backend/app/admin/static/...` paths, or serve `backend/app/admin/static` directly) with this stub injected as the FIRST script, so no backend is needed:

```html
<script>
const T = [
  { thread_id: 1, phone: "+917055869291", customer_name: "Sandhya Sharma", last_active_at: "2026-12-23T09:42:00Z",
    preview: "Mera address change karna hai", order_names: ["tavas6597"], unread_count: 1, ai_paused: true,
    ai_muted: false, case_open: false, exchange_unprocessed: false, exchange_processed: false,
    templates_sent: [], order_state: "open" },
  { thread_id: 2, phone: "+919845022437", customer_name: "Saurav Gulzaar", last_active_at: "2026-12-23T08:21:00Z",
    preview: "Size L mein change ho sakta hai?", order_names: ["tavas6594"], unread_count: 0, ai_paused: false,
    ai_muted: false, case_open: false, exchange_unprocessed: false, exchange_processed: false,
    templates_sent: [], order_state: "dispatched" },
  { thread_id: 3, phone: "+919000000003", customer_name: "Amruta Patil", last_active_at: "2026-12-22T12:00:00Z",
    preview: "Your order has been cancelled.", order_names: ["tavas6593"], unread_count: 0, ai_paused: false,
    ai_muted: false, case_open: false, exchange_unprocessed: false, exchange_processed: false,
    templates_sent: [], order_state: "cancelled" },
];
const ORDER = (name, o) => ({ order_name: name, financial_status: "pending", fulfillment_status: null,
  cancelled_at: null, is_cod: true, total_amount: "1499.00", total_currency: "INR",
  amount_due_on_delivery: null, tags: [], tracking_url: null, fulfillments: [], customer_name: "Test",
  address_line1: "St Mary's school", address_line2: "", city: "Haridwar", state: "Uttarakhand",
  postal_code: "249407", line_items: [{ title: "Peplum Top", quantity: 1, variant_title: "Red / 2XL",
  price_amount: "1499.00", price_currency: "INR" }], confirmation_status: "pending", ...o });
const DETAIL = {
  1: { orders: [ORDER("tavas6597", { confirmation_status: "confirmed" })] },
  2: { orders: [ORDER("tavas6594", { fulfillment_status: "fulfilled", tracking_url: "https://track.example/AWB1",
      fulfillments: [{ courier: "Delhivery", tracking_number: "AWB1", shipment_status: "in_transit" }] })] },
  3: { orders: [ORDER("tavas6593", { cancelled_at: "2026-12-22T11:00:00Z" })] },
};
window.fetch = async (url) => {
  const u = String(url);
  const m = u.match(/\/admin\/conversations\/(\d+)$/);
  const body = m
    ? { entries: [{ type: "customer_message", timestamp: "2026-12-23T09:42:00Z", text: "Hello" }],
        paused_until: null, ai_muted: false, case_open: false, ...DETAIL[m[1]] }
    : u.includes("/activity") ? { latest: "x", paused_until: null, case_open: false, ai_muted: false }
    : { threads: T, next_cursor: null, has_more: false };
  return new Response(JSON.stringify(body), { status: 200, headers: { "Content-Type": "application/json" } });
};
</script>
```

Serve with `py -m http.server 8767` from the repo root and screenshot with headless Edge at 1440x900 (page must be served over http, not `file://`):

```
"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe" --headless --disable-gpu --window-size=1440,900 --virtual-time-budget=4000 --screenshot=<scratchpad>\chats-new-1.png "http://localhost:8767/<fixture path>#"
```

Capture and look at: (1) Sandhya selected (Needs you lane, header with COD due and Confirmed dot, Dispatch primary), (2) Saurav (dispatched, Track parcel), (3) Amruta (cancelled: no dots, no primary), (4) the Fulfilment tab open, (5) a 1280x800 screenshot. Compare against `docs/design/chats-mockup/index.html`. Fix any visible regression (clipped header, overflowing row, tab panel showing wrong sections) in a follow-up commit before finishing. State plainly which behaviours could NOT be checked here (real-browser focus rings, screen reader output, real data, Vercel deploy).

- [ ] **Step 3: Registries and status (delegate to `doc-updater` per `.claude/rules/common/agents.md`, or do inline if run inside the developer agent)**

- `docs/memory/api_registry.md`: add `order_state` to `GET /admin/conversations` rows and `confirmation_status` to `orders[]` of `GET /admin/conversations/{id}` (both additive, nullable, read-only).
- `docs/memory/component_registry.md`: add entries for `chat_state.js`, `order_tabs.js`, `chat_bar.js` and the lane renderer in `chats.js` (purpose, public functions, tests).
- `docs/FR/_pipeline_status.md`: add a row "Admin chats inbox redesign (mockup A + header 3), REVIEW, not pushed, not merged": branch name, the two additive router keys (no schema/migration/deploy change), what was verified (counts from Step 1, screenshots), and what was NOT verified (real browser focus rings/screen reader/real data), plus follow-ups: Settings page has no link back to Chats; handoff reason is not recorded so queue reasons are generic; the mockup's "Update address" / "Change size" primary buttons are not built.
- `docs/memory/error_learnings.md`: append only if something non-obvious was learned (e.g. the batched mirror read not hydrating fulfillments in Task 1).

- [ ] **Step 4: Commit and stop**

```bash
git add docs
git commit -m "docs: record chats inbox redesign status and registries"
```

Do NOT merge into `main` and do NOT push. Report: branch name, commit list, test counts, the screenshot paths, and the unverified items, then wait for the owner's review and explicit approval to merge and (separately) to push.
