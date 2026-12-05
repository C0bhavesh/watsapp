# Exchange Filter Chips Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add two new filter chips to the admin Chats pane — "Unprocessed Exchange" and "Processed Exchange" — so the owner can quickly find exchange requests that haven't been actioned yet versus ones already being handled.

**Architecture:** Backend adds two boolean fields (`exchange_unprocessed`, `exchange_processed`) to each thread object in `GET /admin/conversations`, computed from `ExchangeStore.list_for_phone(phone)` inside the existing per-thread loop. Frontend adds two entries to the existing, fully-generic `FILTERS` array in `chats.js` — no new rendering/filtering mechanics.

**Tech Stack:** Python 3.12, FastAPI, pytest (async via `asyncio.run`), vanilla JS (no build step, `backend/app/admin/static/`).

## Global Constraints

- Definition (owner-confirmed, `docs/superpowers/specs/2026-08-21-exchange-filter-chips-design.md`): **unprocessed** = an exchange request with `status == "requested"` AND `return_tracking_url` is falsy. **processed** = any exchange request where either condition no longer holds.
- A thread counts as unprocessed/processed if **any** of its exchange requests (there can be several, one per order) matches — the two flags are independent booleans, not mutually exclusive.
- Client-side filtering only, over the currently-loaded page — matches the existing `unread`/`handoff` chips exactly. No new server-side search param.
- No changes to the per-order exchange editor (`renderExchangeDetail`, `POST /admin/exchanges/{id}`) — this only reads existing data.
- No frontend test coverage required (matches existing precedent: `unread`/`handoff` chips have none either).

---

### Task 1: Add exchange_unprocessed/exchange_processed to the conversations list endpoint

**Files:**
- Modify: `backend/app/admin/router.py:818-849` (the `list_conversations` per-thread loop and its `result.append(...)` call)
- Test: `backend/tests/admin/test_views.py`

**Interfaces:**
- Consumes: `ExchangeStore.list_for_phone(phone_e164: str) -> list[ExchangeRequest]` (already exists, `backend/app/store/base.py:455`; `ExchangeRequest` has `status: ExchangeStatus` and `return_tracking_url: str | None`, `backend/app/core/exchange_models.py`). Available via `c.exchanges` where `c = get_container()` (already in scope in `list_conversations`, see `router.py:742`).
- Produces: two new keys on every dict in the `"threads"` list returned by `GET /admin/conversations` — `exchange_unprocessed: bool`, `exchange_processed: bool`. Task 2 (frontend) reads these two exact field names.

- [ ] **Step 1: Write the failing test**

Add this test to `backend/tests/admin/test_views.py`, placed after `test_conversations_list_reports_ai_not_paused_by_default` (around line 207, before `test_conversations_list_includes_outbound_only_customer`) — it reuses the existing `login`, `_send_ai_message`, and `get_container` helpers already imported/defined at the top of this file:

```python
def test_conversations_list_reports_exchange_processing_flags(client: TestClient) -> None:
    login(client)
    phone_unprocessed = "+919000000101"
    phone_processed_status = "+919000000102"
    phone_processed_tracking = "+919000000103"
    phone_no_exchange = "+919000000104"

    for phone in (
        phone_unprocessed, phone_processed_status, phone_processed_tracking, phone_no_exchange,
    ):
        _send_ai_message(phone, "hi", "hello there")

    c = get_container()
    asyncio.run(c.exchanges.create("gid://o/unproc", "tavasU", phone_unprocessed, "M"))

    processed_status = asyncio.run(
        c.exchanges.create("gid://o/procstat", "tavasP1", phone_processed_status, "M")
    )
    asyncio.run(c.exchanges.set_status(processed_status.id, "return_picked_up"))

    processed_tracking = asyncio.run(
        c.exchanges.create("gid://o/proctrack", "tavasP2", phone_processed_tracking, "L")
    )
    asyncio.run(
        c.exchanges.set_return_tracking_url(processed_tracking.id, "https://track.example/1")
    )

    rows = client.get("/admin/conversations").json()["threads"]
    by_phone = {r["phone"]: r for r in rows}

    assert by_phone[phone_unprocessed]["exchange_unprocessed"] is True
    assert by_phone[phone_unprocessed]["exchange_processed"] is False

    assert by_phone[phone_processed_status]["exchange_unprocessed"] is False
    assert by_phone[phone_processed_status]["exchange_processed"] is True

    assert by_phone[phone_processed_tracking]["exchange_unprocessed"] is False
    assert by_phone[phone_processed_tracking]["exchange_processed"] is True

    assert by_phone[phone_no_exchange]["exchange_unprocessed"] is False
    assert by_phone[phone_no_exchange]["exchange_processed"] is False
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd backend && python -m pytest tests/admin/test_views.py::test_conversations_list_reports_exchange_processing_flags -v`
Expected: FAIL with `KeyError: 'exchange_unprocessed'` (the field doesn't exist on the response yet).

- [ ] **Step 3: Implement the field computation**

In `backend/app/admin/router.py`, inside the `for norm in page_phones:` loop (starts at line 819), add the exchange lookup and flag computation right after the existing `unread_count`/`paused_until`/`ai_paused` block (currently lines 841-843) and before `result.append(...)` (line 845):

```python
        unread_count = await c.conversations.count_unread_messages(thread_id)
        paused_until = await c.conversations.get_paused_until(thread_id)
        ai_paused = paused_until is not None and paused_until > datetime.now(UTC)

        exchange_requests_for_phone = await c.exchanges.list_for_phone(norm)
        exchange_unprocessed = any(
            r.status == "requested" and not r.return_tracking_url
            for r in exchange_requests_for_phone
        )
        exchange_processed = any(
            r.status != "requested" or r.return_tracking_url
            for r in exchange_requests_for_phone
        )

        result.append(
            {"thread_id": thread_id, "phone": norm, "last_active_at": last_active,
             "preview": preview, "customer_name": customer_name, "order_names": order_names,
             "unread_count": unread_count, "ai_paused": ai_paused,
             "exchange_unprocessed": exchange_unprocessed, "exchange_processed": exchange_processed}
        )
```

This replaces the existing `result.append(...)` call (lines 845-849) — every other field stays exactly as it was, only the two new keys and the `exchange_requests_for_phone`/`exchange_unprocessed`/`exchange_processed` lines above it are new.

- [ ] **Step 4: Run test to verify it passes**

Run: `cd backend && python -m pytest tests/admin/test_views.py::test_conversations_list_reports_exchange_processing_flags -v`
Expected: PASS

Also run the full admin test file to confirm no regression (this endpoint has many existing tests):
Run: `cd backend && python -m pytest tests/admin/test_views.py -v`
Expected: all PASS.

- [ ] **Step 5: Compliance grep**

Run: `grep -nE "sk-[A-Za-z0-9]{20,}|AIza[0-9A-Za-z_-]{30,}|shpat_[A-Za-z0-9]{16,}|shpss_[A-Za-z0-9]{16,}|EAA[A-Za-z0-9]{40,}|api[_-]?key\s*=\s*['\"][^'\"]+" backend/app/admin/router.py backend/tests/admin/test_views.py`
Expected: no output (empty match).

- [ ] **Step 6: Commit**

```bash
git add backend/app/admin/router.py backend/tests/admin/test_views.py
git commit -m "feat(admin): report exchange processing state on the conversations list"
```

---

### Task 2: Add the two filter chips to the Chats pane

**Files:**
- Modify: `backend/app/admin/static/chats.js:610-614` (the `FILTERS` array)

**Interfaces:**
- Consumes: `exchange_unprocessed: bool` and `exchange_processed: bool` from each thread object, produced by Task 1. No other new interface — `renderFilterChips()` and `applyThreadFilters()` already iterate `FILTERS` generically and need no changes.
- Produces: nothing consumed by further tasks — this is the final, user-visible deliverable.

- [ ] **Step 1: Add the two new filter entries**

In `backend/app/admin/static/chats.js`, replace the current `FILTERS` array (lines 610-614):

```js
const FILTERS = [
  { id: "all", label: "All", predicate: () => true },
  { id: "unread", label: "Unread", predicate: (t) => (t.unread_count || 0) > 0 },
  { id: "handoff", label: "Handed to human", predicate: (t) => !!t.ai_paused },
];
```

with:

```js
const FILTERS = [
  { id: "all", label: "All", predicate: () => true },
  { id: "unread", label: "Unread", predicate: (t) => (t.unread_count || 0) > 0 },
  { id: "handoff", label: "Handed to human", predicate: (t) => !!t.ai_paused },
  { id: "exchange_unprocessed", label: "Unprocessed Exchange", predicate: (t) => !!t.exchange_unprocessed },
  { id: "exchange_processed", label: "Processed Exchange", predicate: (t) => !!t.exchange_processed },
];
```

- [ ] **Step 2: Manually verify in the running app**

This file has no automated JS test coverage (matches the existing `unread`/`handoff` chips, which are also untested at the UI-mechanics level — only the backend fields feeding them are tested, per Task 1). Confirm manually:
1. Start the backend locally (however this project's `run` skill/dev server is normally started) and log into `/admin`.
2. Open the Chats pane — confirm two new chips "Unprocessed Exchange" and "Processed Exchange" appear after "Handed to human".
3. Create an exchange request for a test phone (via the bot conversation flow, or directly through `POST /admin/exchanges/{id}` against a seeded request) and confirm it appears under "Unprocessed Exchange" but not "Processed Exchange".
4. Set its status to something other than `requested` (or add a return tracking URL) via the existing per-order exchange editor's Save button, refresh, and confirm it now appears under "Processed Exchange" but not "Unprocessed Exchange".

- [ ] **Step 3: Compliance grep**

Run: `grep -nE "sk-[A-Za-z0-9]{20,}|AIza[0-9A-Za-z_-]{30,}|shpat_[A-Za-z0-9]{16,}|shpss_[A-Za-z0-9]{16,}|EAA[A-Za-z0-9]{40,}|api[_-]?key\s*=\s*['\"][^'\"]+" backend/app/admin/static/chats.js`
Expected: no output (empty match).

- [ ] **Step 4: Commit**

```bash
git add backend/app/admin/static/chats.js
git commit -m "feat(admin-ui): add Unprocessed/Processed Exchange filter chips"
```

---

### Task 3: Full-suite validation and doc registry update

**Files:**
- Read only: `backend/app/admin/router.py`, `backend/app/admin/static/chats.js`
- Modify: `docs/memory/component_registry.md`, `docs/FR/_pipeline_status.md`

**Interfaces:**
- Consumes: the completed Task 1 + Task 2 changes (both already committed).
- Produces: nothing new — final validation and documentation gate.

- [ ] **Step 1: Run the full backend test suite**

Run: `cd backend && python -m pytest -v`
Expected: all tests PASS (no regressions from the new per-thread `exchanges.list_for_phone` call or the frontend change, which is presentational-JS only and untested).

- [ ] **Step 2: Update `docs/memory/component_registry.md`**

Add a note under the `GET /admin/conversations` / Chats-pane entry (or create one if none exists yet for this endpoint) recording the two new response fields (`exchange_unprocessed`, `exchange_processed`) and the two new filter chips, dated 2026-08-21, referencing `docs/superpowers/specs/2026-08-21-exchange-filter-chips-design.md` as the source design.

- [ ] **Step 3: Update `docs/FR/_pipeline_status.md`**

Add a row noting the exchange filter chips feature is DONE, referencing the same design spec.

- [ ] **Step 4: Commit**

```bash
git add docs/memory/component_registry.md docs/FR/_pipeline_status.md
git commit -m "docs: register exchange filter chips in registries"
```

---

## Self-Review Notes

- **Spec coverage:** the unprocessed/processed definition (Task 1), the client-side-only filtering scope (Task 2, reusing the existing `FILTERS` mechanism), and the "any exchange request matches" thread-level semantics (Task 1's `any(...)` computation) are all covered. No spec requirement lacks a task.
- **Placeholder scan:** none — every step has literal code, exact test code, exact commands.
- **Type consistency:** `exchange_unprocessed`/`exchange_processed` are the exact field names used in both Task 1 (backend produces them) and Task 2 (frontend consumes them via `t.exchange_unprocessed`/`t.exchange_processed`) — verified consistent.
- **Scope:** single subsystem (Chats-pane thread list + filter chips), no decomposition needed beyond the natural backend/frontend split plus a validation/docs task.
