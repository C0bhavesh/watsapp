# Admin chats page: order-first inbox (mockup A, header 3)

Date: 2026-12-23. Owner and sole decision-maker: Bhavesh. Status: DRAFT, waiting for owner review.

Reference mockup (static, sample data): `docs/design/chats-mockup/index.html` (+ `mock.css`, `core.js`, `data.js`). Comparison of the other layouts: `docs/design/chats-mockup/gallery.html`.

## 1. Goal

Replace the layout of the admin chats page (`/admin/ui/chats.html`) with the owner-approved mockup A with header option 3:

- a three-column page: **queue** (grouped into lanes), **conversation**, **order panel**;
- one compact **header bar** across the top of the conversation and the order panel, showing customer, order, amount, progress dots and one primary action;
- the order panel reorganised into four tabs: Customer, Items, Fulfilment, Tags.

The first redesign (merged 2026-12-23) only restyled the page. This one changes layout and interaction. Visual tokens (`tokens.css`, `base.css`, Fraunces + Inter, brand colours) are already shipped and are reused unchanged.

## 2. Non-goals

- No change to any order mutation, to the reply/template send path, or to polling.
- No new mutation. The bar's primary button only opens or focuses an existing control (section 6). The LLM-never-mutates rule is untouched.
- Layouts B to G in the gallery, mobile layout, and the Settings page are out of scope.
- A per-chat **handoff reason** ("Asked to change size", "New address to review" in the mockup) is NOT in scope. That text is sample data. The system does not record why the bot handed a chat over (section 3.3).

## 3. Data check (done 2026-12-23, read-only)

### 3.1 Already available, no change needed

`GET /admin/conversations` returns per thread: `thread_id, phone, last_active_at, preview, customer_name, order_names, unread_count, ai_paused, ai_muted, case_open, exchange_unprocessed, exchange_processed, templates_sent`.

`GET /admin/conversations/{id}` returns `entries`, `paused_until`, `ai_muted`, `case_open`, and `orders[]`, each with: `order_name, financial_status, fulfillment_status, cancelled_at, is_cod, total_amount, amount_due_on_delivery, tags, fulfillments[{courier, tracking_number, shipment_status}], customer_name, address fields, line_items, exchange`.

This covers the queue grouping, the unread dot, the header bar name/phone/order/amount/COD due, and the cancelled / dispatched / delivered dots.

### 3.2 Two read-only additions (owner approved 2026-12-23)

1. **List row: `order_state`** (`"open" | "dispatched" | "delivered" | "cancelled" | null`) for the customer's most recent order, derived in Python from the mirrored orders the list already fetches (`orders_by_phone`). No new query. Needed for the Done lane and the row stage text. `null` when the customer has no order.
2. **Detail order: `confirmation_status`** (`str | null`) from the existing `IngestStore.get_mapping_status(order_gid)` (the `order_mappings.status`: pending, template_sent, confirmed, and so on). One query per order, wrapped in the same degrade-to-`null` guard the router uses for the mirror and exchange reads. Needed for the "Confirmed" dot.

No schema change, no migration, no new store method, no deploy-config change. Both are additive keys; no existing field changes.

### 3.3 Not available, deliberately not built

The reason a chat needs a person ("asked to change size", "new address sent"). The queue row's reason line therefore uses only what exists (section 5.2). Recording a handoff reason is a separate backend feature if the owner wants it later.

## 4. Architecture and files

Frontend only, plus the two router keys. No new endpoint. New logic goes in small files instead of growing `chats.js` (already 1299 lines).

| File | Change |
|---|---|
| `backend/app/admin/router.py` | `list_conversations` adds `order_state`; `get_conversation_thread` adds `confirmation_status` per order. A pure helper `order_state_of(order)` lives next to `_order_summary`. |
| `backend/app/admin/static/chat_state.js` (new) | Pure functions, no DOM: `laneOf(thread)`, `reasonOf(thread)`, `stageOf(order)`, `primaryActionOf(order, thread)`. Unit-testable under node. |
| `backend/app/admin/static/chat_bar.js` (new) | Renders the header bar from `(thread, order)`. Owns the bar's markup only. |
| `backend/app/admin/static/chats.html` | New grid: app bar, queue, bar, conversation, order panel with four tab panels. Every existing `id` kept (pinned by `tests/admin/test_admin_hooks.py`). |
| `backend/app/admin/static/chats.css` | New layout rules for the grid, lanes, bar and tabs. |
| `backend/app/admin/static/chats.js` | Thread list renders lanes (calls `chat_state.js`), selects an order for the bar, wires the tabs. The order-action scripts (`order_*.js`, `exchange_start.js`) are not edited; they keep filling the same element ids. |

The order panel today is one long scroll of sections filled by id (`#order-customer`, `#order-products`, `#order-items-edit`, `#order-detail`, `#order-fulfil`, `#order-paid`, `#order-tags`, `#order-exchange`, `#order-exchange-start`, `#order-cancel`). The redesign moves those same elements into four tab containers in `chats.html`. Because the scripts address them by id, they keep working. Tab mapping:

- **Customer**: `#order-customer`
- **Items**: `#order-products`, `#order-items-edit`
- **Fulfilment**: `#order-detail` (payment, courier, tracking), `#order-fulfil`, `#order-paid`, `#order-exchange`, `#order-exchange-start`, `#order-cancel`
- **Tags**: `#order-tags`

`#order-number` and `#order-select` stay at the top of the panel as a small order picker, so a customer with several orders can switch between them.

## 5. Queue

### 5.1 Lanes

Grouping is a view over the already-loaded, already-filtered thread list. Search, filter chips, template filter, paging and auto-load keep working unchanged; lanes only group the result. Sort inside a lane stays by `last_active_at` descending.

| Lane | Rule (first match wins) |
|---|---|
| Needs you | `ai_paused` or `case_open` or `exchange_unprocessed` or `ai_muted` |
| Done | `order_state` is `delivered` or `cancelled` |
| Bot handling | everything else |

Defaults the owner can change cheaply: chats with "No more AI" (`ai_muted`) are in Needs you; a delivered order with an open complaint stays in Needs you.

Lane headings are buttons that collapse their rows (`aria-expanded`). Empty lanes are hidden. Counts come from the grouped list.

### 5.2 Row

Name, last-active time, preview, unread dot (and count), and one status line plus the order number. Status line text, from existing data only:

`case_open` -> "Complaint open"; `exchange_unprocessed` -> "Exchange requested"; `ai_paused` -> "Waiting for you"; `ai_muted` -> "No AI"; otherwise from `order_state`: "Not dispatched" (open), "Dispatched", "Delivered", "Cancelled"; no order -> no status text.

Keyboard access from the 2026-12-23 merge (`tabindex`, `role=button`, arrow/Home/End, Enter/Space, focus restore, `aria-current`) is kept and now moves continuously across lanes.

## 6. Header bar

One row, about 64px, across the conversation and the order panel. Contents left to right: name and phone, divider, order number with payment line, amount, five progress dots with the current step named, **More**, then one primary button.

- The bar shows the order currently selected in the panel. A customer with several orders keeps the existing `#order-select` (moved to the top of the order panel); changing it updates the bar.
- Payment line: COD with balance due -> "COD 1,499 due"; cancelled -> "Nothing due"; COD collected -> "COD, collected"; prepaid -> "Paid online".
- "No more AI" / "Resume AI" move under **More**. Their ids (`no-more-ai-btn`, `resume-ai-btn`, `no-ai-indicator`) stay, and the existing click handlers are untouched.
- A one-line explanation of the next step sits at the top of the order panel, not under the bar (it costs no height).
- Narrow widths: the bar wraps to two rows (container query); a long name is truncated with an ellipsis.

### 6.1 Progress dots

Five dots: Placed, Confirmed, Address, Dispatched, Delivered. The current step is the highest one reached; dots before it are filled.

| Dot | Reached when |
|---|---|
| Placed | an order exists |
| Confirmed | `confirmation_status` is `confirmed` |
| Address | `tags` contains `address-confirmed` |
| Dispatched | `fulfillments` is non-empty or `fulfillment_status` is fulfilled |
| Delivered | a fulfillment `shipment_status` indicates delivered (exact value confirmed against the mirror during implementation) |

A cancelled order (`cancelled_at` set) shows "Cancelled" instead of dots and has no primary button.

### 6.2 Primary action (no new mutation)

The button only focuses or opens a control that already exists in the order panel.

| State (first match) | Label | Does |
|---|---|---|
| cancelled or delivered | none | |
| `exchange_unprocessed` | Process exchange | opens the Fulfilment tab and focuses the exchange status controls in `#order-exchange` |
| dispatched | Track parcel | opens the order's `tracking_url` in a new tab (already shown in the panel) |
| not dispatched | Dispatch | opens the Fulfilment tab and focuses `#order-fulfil` |

The mockup's other labels ("Update address", "Change size", "Open complaint", "Send a reminder") need the handoff reason or actions that do not exist, so they are not built.

## 7. Error handling and degradation

- `order_state` or `confirmation_status` missing (older cached response, store failure) -> treated as `null`: chat falls into Bot handling, Confirmed dot not reached, no status text. Never an error.
- Thread detail with no orders -> bar shows name and phone only; panel shows the existing "No orders for this customer".
- All new text is inserted with `textContent` (no `innerHTML` on API data), as in the current page.

## 8. Testing

- **Backend (TDD):** `order_state_of` unit tests for each state and for no fulfilments; router tests that the list and detail carry the new keys, that `confirmation_status` degrades to `null` when the mapping lookup raises, and that no existing key changed.
- **Pure JS under node:** `chat_state.js` tests for lanes (every rule and the precedence), reason text, stages, primary action, with fixtures for each case in the tables above.
- **Existing:** `test_admin_hooks.py` (ids), `test_thread_keyboard_js.py` (keyboard behaviour) and the static-mount tests keep passing; the hooks test gains the new ids/scripts.
- **Not verifiable here:** real-browser focus rings, screen-reader output, and anything with real data. The owner checks the branch in a browser before merge, as with earlier chats changes.

## 9. Delivery

Per CLAUDE.md: spec, then plan (`writing-plans`), then `developer` agent in stages on a feature branch in a worktree, with code review after each stage and security review for the router change. Stages: (1) the two router fields, (2) `chat_state.js` and its tests, (3) page shell and queue lanes, (4) header bar, (5) order panel tabs. Merge into `main` and `git push` each need explicit owner approval (Vercel deploys from `main`).

## 10. Open items for the owner

1. Top app bar (decided by the owner's "do it"): the page gets an app bar with the logo and "Chats | Settings" links. There is no Sign out, because the admin has no logout endpoint and adding one is out of scope. Refresh moves into the queue toolbar. The Settings page has no link back to Chats; adding one is a follow-up.
2. Lane defaults in 5.1 (muted chats, delivered chats with an open complaint).
3. Primary action rules in 6.2 (the four listed).
4. Whether the mockup folder `docs/design/` is committed to the repository as the design reference (currently untracked).
