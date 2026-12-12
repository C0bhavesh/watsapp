# Order Amount Disclosure and Pre-Dispatch Size Change Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking. Per CLAUDE.md, ALL app code (`backend/app/**`) is written by the `developer` agent, strict TDD (RED then GREEN). Tasks marked **OWNER GATE** are NOT executed by the developer.

**Goal:** The bot can state the customer's own order total (COD amount to pay), and can change the size of an unshipped order through an automated Shopify order edit that only happens when the customer taps a Confirm button.

**Architecture:** Part A adds an `amount` option to the existing `reveal_fields` disclosure control, renders the total in the order-tracking prompt only when enabled, and routes order-specific payment questions to `order_tracking`. Part B adds a pure eligibility function (`core/size_change.decide_size_change`), a small Shopify order-edit adapter (`ShopifyClient.edit_order_variant`, 2026-07 `orderEditBegin` / `orderEditAddVariant` / `orderEditSetQuantity` / `orderEditCommit`), an offer step (`core/size_change_flow`, runs after the exchange agent reports FACTS, re-fetches the order live, sends a Confirm / Keep button message), and a deterministic tap handler in `core/order_actions.py` that re-fetches and re-checks again before mutating, audits to `order_actions`, and opens a case on any failure. The LLM only reports facts; only the Confirm tap mutates.

**Tech Stack:** Python 3.12+, FastAPI, Pydantic v2, httpx, Shopify Admin GraphQL 2026-07, pytest + pytest-asyncio (asyncio_mode auto), ruff, mypy strict.

**Spec:** `docs/superpowers/specs/2026-12-10-order-amount-and-size-edit-design.md` (committed `32d89db`). No schema change, no migration.

## Sequencing (read first)

This plan runs AFTER `docs/superpowers/plans/2026-12-09-complaint-intake.md` is merged on `feat/complaint-intake` (at least its Phase 1, Tasks 1-17 code tasks). It edits files the intake plan also edits: `core/conversation.py` (intake Tasks 8, 9, 11, 12 reshape `_agent_reply` and split `_answer_batch` into `_ReplyPlan` + `_deliver`), `channels/copy.py`, `agents/base.py` (`AgentReply`), `agents/router.py`, `agents/order_tracking.py`. Do not start Part B Task 14 (conversation wiring) until Task 0 greps confirm the intake shape (Task 0 below). Part A (Tasks 1-4) touches only `admin/controls.py`, `agents/base.py` (one tuple), `agents/order_tracking.py`, `agents/router.py`, the admin static files and tests; it can be cherry-picked and shipped before the intake plan if the owner prefers, but expect trivial merge conflicts in `order_tracking.py` and `base.py`.

## Amendments (2026-12-12, owner decisions after Task 5; these OVERRIDE anything below that disagrees)

Task 5 read the live Thetavas catalog (41 active products). Findings and the owner's decisions:

1. **No stock check.** Every variant has `inventoryItem.tracked = false`, `inventoryPolicy = DENY`, `availableForSale = true` and `inventoryQuantity` of 0 or negative (stock is not kept in Shopify). Owner: "no need to check for stock, just give them." So: drop the `out_of_stock` reason, `variant_in_stock`'s quantity logic, and the `inventoryQuantity` / `tracked` fields and their tests. The only gate on a target variant is `availableForSale` (a merchant-disabled variant is not offered). A stock-out is handled by the team after the fact.
2. **Match on the exact variant, never on the size alone.** Products have two options (`Color` and `Size`; some have only `Title` = single variant, no size, which goes to a case as `no_size_option`). The target variant must have the SAME value as the old variant for every option except the size option (compare `casefold()` + stripped). If that combination does not exist (e.g. no Red / XL), the reason is `size_unavailable` -> case. Add a test with two colours that proves a Black / L line asked for "M" gets Black / M, never Red / M.
3. **Unique identity end to end.** The offer, the button payload and the Confirm tap identify the target by Shopify unique ids: `order_gid`, the order `line_gid`, AND the old and target variant gids (extend the payload so it still fits 256 chars; use the numeric tails if needed). At the Confirm tap, after the fresh re-fetch, abort to a case unless the line still holds the old variant gid and the target variant gid is still returned by the product. The offer text names the product title, colour and old size -> new size, so the customer sees what will change. An order with several lines asks which item (existing `line` position) before offering.
4. **Size aliases (customers say "XXL", the catalog says "2XL").** Normalise BOTH the requested size and every variant's size value with one pure function `normalize_size` before comparing: `casefold`, strip, remove spaces and hyphens, then `x{2,}l` -> `{n}xl` (XXL -> 2XL, XXXL -> 3XL, XXXXL -> 4XL), `x{2,}s` -> `{n}xs`, and the words `small`/`medium`/`large`/`extra large`/`extra small`/`double extra large`/`triple extra large` (and hinglish/hindi spellings that already appear in tests or the catalog) to S/M/L/XL/XS/2XL/3XL. Table-driven tests for every mapping and for non-sizes ("32", "free size") staying unchanged. This replaces Open item 4 ("no alias table").
5. Open items 1 and 2 stand as built in Part A (`₹1099` format, display-only `is_cod`).

## Global Constraints

- "The LLM never triggers a mutation; the Confirm tap does, after a fresh re-fetch." "Before committing, the order is re-fetched again and re-checked (fulfilled in the meantime, cancelled, stock gone, price changed)." (spec 2.1, 2.3; CLAUDE.md rule 2)
- "Ownership check before anything is revealed or edited." The amount is disclosed only for orders resolved through `resolve_by_phone` / `resolve_by_order_name` / `resolve_by_gid`. (spec 1, 2.3; rule 3)
- Scope is "size only: another size of the SAME product at the SAME price". Different product, price difference, quantity change go to the team as a case. A multi-quantity line keeps its quantity (new variant added with the old line's quantity).
- Eligibility, all on a fresh live order: owned by the sender, not cancelled, `fulfillment_status` unfulfilled (`None` or `UNFULFILLED`), no earlier size change on this order, the product has a variant for the requested size, that variant has stock, its price equals the current line's price.
- "one edit per order, from `order_actions`": action label `size_change_requested`; result `started` (before the mutation), `ok`, `error`. The live order tag `size-changed` is the second guard.
- Mutation sequence (Admin API 2026-07, verified Task 5): `orderEditBegin` -> `orderEditAddVariant` -> `orderEditSetQuantity(quantity: 0, restock: true)` on the old line -> `orderEditCommit(notifyCustomer: false)` -> `tagsAdd` `size-changed`. Nothing is committed unless the calculated total equals the original order total.
- Out of stock or no matching variant: open a case straight away; the bot never lists alternatives. Success: confirm the new size. Any failure or failed re-check: say the change could not be made automatically, open a case (category `other`, existing `apply_complaint` path), never claim the edit happened.
- An already fulfilled order: no case; point to the existing post-delivery exchange policy (48 hours after delivery).
- Shadow and allowlist modes: no button is sent and no edit happens when sends are off (button taps already pass `send_decision`; the offer is only sent through the existing `will_send` gate in delivery).
- Fixed copy in en / hi / hinglish / gu, no emojis. Button titles at most 20 characters (`MAX_BUTTON_TITLE_LEN`).
- No secret is logged; logs carry ids and exception type names only. Audit via `c.ingest.record_order_action`. No new table, no `schema.sql` change.
- `app/core` must not import `app/store`, `app/admin` or asyncpg at module level other than what the file already does (`order_actions.py` already imports `app.admin.controls`; new pure modules `size_change.py` import only `app.shopify.models`). (python-style.md, fastapi-layering.md)
- No `print()`, no bare `except:`, full type hints, mypy strict clean, ruff clean.
- Run from `backend/`: `python -m pytest -q`, `ruff check .`, `mypy app`. Compliance grep after each `app/` file: `grep -nE "sk-[A-Za-z0-9]{20,}|AIza[0-9A-Za-z_-]{30,}|shpat_[A-Za-z0-9]{16,}|shpss_[A-Za-z0-9]{16,}|EAA[A-Za-z0-9]{40,}|api[_-]?key\s*=\s*['\"][^'\"]+"` must be empty.
- OWNER GATES (never executed by the developer): production tick of `amount` in the admin panel, the live mutation drill on a disposable real order, every `git push`, deploy. Nothing in this plan is applied to production. (rules 5, 7)
- Commits: conventional messages; end each with `Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>`. Never push.

## Verified against the code and the 2026-07 schema (read-only, 2026-12-10)

| Assumption | Verified? | Evidence |
|---|---|---|
| `reveal_fields` has no amount option | Yes | `REVEAL_ALLOWED` in `admin/controls.py:26` is five values; `AdminControls.reveal_fields` default and `max_length=5`; `agents/base.DEFAULT_REVEAL_FIELDS` is pinned to it by `tests/agents/test_base.py:181`. |
| Stored production value is not overwritten by a new default | Yes | `controls.py` load path keeps a valid stored list (spec 1). Owner must tick `amount` after deploy (Task 4). |
| `_format_money` already exists | Yes | `agents/order_tracking.py:133` ("999.00" -> "₹999"). Reuse it; it strips `.00`, which matches the spec example loosely ("₹1099"); see Open items 1. |
| Router sends payment questions to `policy` | Yes | `_ROUTER_PROMPT` policy bullet lists "COD availability"; no payment-amount case in `order_tracking`. |
| Order query has no line item / variant / product ids | Yes | `ORDER_FIELDS` lineItems node is `title quantity variant { title } sku originalUnitPriceSet`; `LineItem` has no gid. Task 6 adds them. |
| `orderEditBegin(id: ID!)` -> `calculatedOrder`, `orderEditSession`, `userErrors` | Yes (MCP `graphql_schema`, 2026-12-10) | Payload fields confirmed. |
| `orderEditAddVariant(id, variantId, quantity: Int!, allowDuplicates: Boolean, locationId)` | Yes | `id` is the CALCULATED ORDER id returned by Begin. |
| `orderEditSetQuantity(id, lineItemId, quantity: Int!, restock: Boolean)` | Yes | `lineItemId` is the CALCULATED line item id, not the order's `LineItem` gid. Returns `calculatedOrder`, `calculatedLineItem`, `userErrors`. |
| `orderEditCommit(id, notifyCustomer: Boolean, staffNote: String)` | Yes | Returns `order`, `successMessages`, `userErrors`. Docs: "You can only edit unfulfilled line items." |
| `CalculatedOrder.lineItems`, `totalPriceSet`, `totalOutstandingSet` exist; `CalculatedLineItem` has `id`, `quantity`, `variant`, `originalUnitPriceSet` | Yes | Type dump. |
| `ProductVariant` has `selectedOptions`, `price` (Money, no currency), `inventoryQuantity`, `availableForSale`, `inventoryPolicy`, `inventoryItem.tracked` | Yes | Type dump (`tracked` is on `InventoryItem`; confirmed again in Task 5 against a read-only query). |
| App holds `write_order_edits` | Yes | `docs/phase0-verification-results.md` row 2. |
| `order_actions` has no per-order reader | Yes | Only `find_order_actions_by_wa_ids` (returns `OrderActionEntry(order_gid, action, result, created_at)`); the prior-edit check filters that result by gid. No store change needed. |
| `_alert_owner` / `_send_owner_text` are private to `conversation.py` | Yes | Task 11 makes `alert_owner` public (mechanical rename) so the tap handler can reuse it. |

## File Structure

Create:
- `backend/app/core/size_change.py` - `SizeChangeFacts`, `SizeChangeReason`, `SizeChangeDecision`, `decide_size_change`, `disposition_for`, `size_of_variant`, `variant_in_stock`, `encode_size_payload`, `decode_size_payload`, constants (pure, no I/O).
- `backend/app/core/size_change_flow.py` - `SizeOutcome`, `evaluate_size_change` (live re-fetch, decide, build offer text/buttons).
- `backend/app/core/case_handover.py` - `hand_over_to_team` (case + owner alert for a tap-time failure).
- Tests: `tests/core/test_size_change.py`, `tests/core/test_size_change_flow.py`, `tests/core/test_size_change_wiring.py`, `tests/core/test_size_tap.py`, `tests/core/test_case_handover.py`, `tests/test_client_order_edit.py`, `tests/agents/test_exchange_size_change.py`, `tests/core/test_size_change_screenshots.py`.

Modify:
- Part A: `backend/app/admin/controls.py`, `backend/app/agents/base.py`, `backend/app/agents/order_tracking.py`, `backend/app/agents/router.py`, `backend/app/admin/static/index.html`, `backend/app/admin/static/admin.js`; tests `tests/admin/test_controls.py`, `tests/agents/test_base.py`, `tests/agents/test_order_tracking.py`, `tests/agents/test_router.py`.
- Part B: `backend/app/shopify/models.py` (`LineItem` ids, `ProductVariantInfo`), `backend/app/shopify/client.py` (`ORDER_FIELDS`, parser, `get_product_variants`, `edit_order_variant`), `backend/app/shopify/errors.py` (`SizeEditError`), `backend/app/channels/copy.py`, `backend/app/agents/base.py` (`AgentReply.size_change`, `AgentReply.buttons`), `backend/app/agents/exchange.py`, `backend/app/core/conversation.py`, `backend/app/core/order_actions.py`; tests `tests/test_copy.py`, `tests/test_client_reads.py`, `tests/core/test_button_dispatch.py` (none changed; reused), `tests/core/test_conversation.py` (only if the intake plan left a tuple unpack).
- Docs (Task 15): registries, `docs/FR/_pipeline_status.md`, `docs/memory/error_learnings.md`, `docs/phase0-verification-results.md` (Task 5), the spec.

---

### Task 0: Precondition check (no code)

**Files:** none.

- [ ] **Step 1:** From `d:\bhvaesh_automation`, run `git status --short` and `git log --oneline -5`. Expected: branch `feat/complaint-intake`, only `.mcp.json` and `policy/` untracked (not ours; never `git add` them).
- [ ] **Step 2:** From `backend/`, run the intake-shape greps. All must succeed; if one fails, STOP and report that the intake plan is not merged (this plan's Part B wiring depends on it).

```bash
grep -n "class _ReplyPlan" app/core/conversation.py
grep -n "async def _deliver" app/core/conversation.py
grep -n "async def _agent_reply" -A12 app/core/conversation.py | grep -n "AgentReply"
grep -n "complaint_kind" app/agents/base.py
```
Expected: each prints at least one line (the last grep shows `_agent_reply` returns `AgentReply`).
- [ ] **Step 3:** Baseline: `python -m pytest -q`, `ruff check .`, `mypy app`. Expected: all green; note the pass count.

---

# PART A - Amount disclosure (no schema, ships alone)

### Task 1: `amount` reveal option (admin control, default, UI)

**Files:**
- Modify: `backend/app/admin/controls.py` (`REVEAL_ALLOWED`, `reveal_fields` default and `max_length`)
- Modify: `backend/app/agents/base.py` (`DEFAULT_REVEAL_FIELDS`)
- Modify: `backend/app/admin/static/index.html` (checkbox after `c-rv-tracking`)
- Modify: `backend/app/admin/static/admin.js` (load and save, lines ~319-340)
- Test: `backend/tests/admin/test_controls.py`, `backend/tests/agents/test_base.py`

**Interfaces:**
- Produces: `REVEAL_ALLOWED == ("order_number", "email", "status", "items", "tracking", "amount")`; `DEFAULT_REVEAL_FIELDS` identical; `AdminControls().reveal_fields` default is the same six, `max_length=6`; element id `c-rv-amount`.

- [ ] **Step 1: Failing tests.** In `backend/tests/admin/test_controls.py` change the expected default in `test_defaults` (line 21) to `["order_number", "email", "status", "items", "tracking", "amount"]` and append:

```python
def test_amount_is_an_accepted_reveal_field_and_default_enabled() -> None:
    from app.admin.controls import REVEAL_ALLOWED, AdminControls

    assert "amount" in REVEAL_ALLOWED
    assert "amount" in AdminControls().reveal_fields
    assert AdminControls(reveal_fields=["amount"]).reveal_fields == ["amount"]


def test_all_six_reveal_fields_fit_the_cap() -> None:
    from app.admin.controls import REVEAL_ALLOWED, AdminControls

    assert len(AdminControls(reveal_fields=list(REVEAL_ALLOWED)).reveal_fields) == 6
```
`tests/agents/test_base.py::test_default_reveal_fields_tracks_the_admin_allowed_set` needs no edit; it must go RED because `DEFAULT_REVEAL_FIELDS` is not updated yet.

- [ ] **Step 2:** `python -m pytest tests/admin/test_controls.py tests/agents/test_base.py -q`. Expected: FAIL (`test_defaults`, the two new tests).

- [ ] **Step 3: Implement.** `controls.py`:

```python
REVEAL_ALLOWED: tuple[str, ...] = ("order_number", "email", "status", "items", "tracking", "amount")
```
and in `AdminControls`:

```python
    reveal_fields: list[str] = Field(
        default_factory=lambda: ["order_number", "email", "status", "items", "tracking", "amount"],
        max_length=6,
    )
```
Add one comment line above `REVEAL_ALLOWED`: `# "amount" (2026-12-10) discloses the order total, COD amount-to-pay included; owner-directed, admin-toggleable.` `agents/base.py`:

```python
DEFAULT_REVEAL_FIELDS: tuple[str, ...] = (
    "order_number", "email", "status", "items", "tracking", "amount"
)
```
`index.html`, directly after the `c-rv-tracking` label:

```html
        <label><input type="checkbox" id="c-rv-amount" style="width:auto" /> order total</label>
```
`admin.js`: after the `c-rv-tracking` load line add `el("c-rv-amount").checked = c.reveal_fields.includes("amount");` and after the tracking save line add `if (el("c-rv-amount").checked) reveal.push("amount");`.

- [ ] **Step 4:** `python -m pytest tests/admin tests/agents/test_base.py -q`. Expected: PASS. Then `ruff check . && mypy app`.
- [ ] **Step 5:** Compliance grep on the three Python/JS files; expected empty. Commit:

```bash
git add backend/app/admin/controls.py backend/app/agents/base.py backend/app/admin/static/index.html backend/app/admin/static/admin.js backend/tests/admin/test_controls.py backend/tests/agents/test_base.py
git commit -m "feat(admin): add an amount option to the reveal-fields disclosure control" -m "Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

---

### Task 2: Order total in the order-tracking prompt (behind `amount`)

**Files:**
- Modify: `backend/app/agents/order_tracking.py` (`_order_line`, system prompt paragraph near line 111)
- Test: `backend/tests/agents/test_order_tracking.py` (append)

**Interfaces:**
- Consumes: `_format_money`, `Order.total: Money | None`, `Order.is_cod()`, `Order.financial_status`.
- Produces: `_amount_line(order: Order) -> str | None`. Rendered line, exactly: `  - Order total: ₹1099` (non-COD or paid), or `  - Order total: ₹1099 (Cash on Delivery: this is the amount to pay on delivery)` when `is_cod()` and `financial_status` upper-cased is not `PAID`/`PARTIALLY_PAID`/`REFUNDED`.

- [ ] **Step 1: Failing tests.** Append to `tests/agents/test_order_tracking.py` (it already defines `_order(...)`, `AuthorizedOrder`, `Money`, `DEFAULT_REVEAL_FIELDS`; build orders with `dataclasses.replace`):

```python
from dataclasses import replace

from app.agents.order_tracking import _order_line

_PHONE = "+919999999999"


def _authorized(**changes: object) -> AuthorizedOrder:
    base = _order("tavas6220", _PHONE)
    return AuthorizedOrder(order=replace(base, **changes), verified_phone=_PHONE)


def test_amount_shown_when_enabled_for_a_pending_cod_order() -> None:
    order = _authorized(total=Money("1099.00", "INR"), financial_status="PENDING")
    text = _order_line(order, ("order_number", "status", "amount"))
    assert "Order total: ₹1099 (Cash on Delivery: this is the amount to pay on delivery)" in text


def test_amount_for_a_paid_prepaid_order_has_no_pay_on_delivery_note() -> None:
    order = _authorized(
        total=Money("1099.00", "INR"), financial_status="PAID",
        payment_gateway_names=("razorpay",),
    )
    text = _order_line(order, ("order_number", "status", "amount"))
    assert "Order total: ₹1099" in text
    assert "amount to pay on delivery" not in text


def test_amount_withheld_when_not_in_reveal_fields() -> None:
    order = _authorized(total=Money("1099.00", "INR"), financial_status="PENDING")
    text = _order_line(order, ("order_number", "status", "items", "tracking"))
    assert "1099" not in text
    assert "Order total" not in text


def test_amount_shown_even_when_status_is_withheld() -> None:
    order = _authorized(total=Money("1099.00", "INR"), financial_status="PENDING")
    text = _order_line(order, ("order_number", "amount"))
    assert "Order total: ₹1099" in text
    assert "payment status" not in text


def test_amount_line_omitted_when_the_order_has_no_total() -> None:
    order = _authorized(total=None)
    assert "Order total" not in _order_line(order, ("order_number", "status", "amount"))


def test_non_inr_total_uses_the_currency_code() -> None:
    order = _authorized(total=Money("12.50", "USD"), financial_status="PAID",
                        payment_gateway_names=("stripe",))
    assert "Order total: 12.50 USD" in _order_line(order, ("status", "amount"))
```

- [ ] **Step 2:** `python -m pytest tests/agents/test_order_tracking.py -q -k "amount"`. Expected: FAIL (no "Order total" in output).

- [ ] **Step 3: Implement.** In `order_tracking.py` add above `_order_line`:

```python
_SETTLED_PAYMENT_STATES = frozenset({"PAID", "PARTIALLY_PAID", "REFUNDED", "PARTIALLY_REFUNDED"})


def _amount_line(order: Order) -> str | None:
    """The order total (and, for an unpaid COD order, the amount to pay on delivery).

    Gated by the caller on the ``amount`` reveal field; the currency comes from the order's own
    Money value, never assumed.
    """
    if order.total is None:
        return None
    line = f"  - Order total: {_format_money(order.total)}"
    status = (order.financial_status or "").upper()
    if order.is_cod() and status not in _SETTLED_PAYMENT_STATES:
        line += " (Cash on Delivery: this is the amount to pay on delivery)"
    return line
```
In `_order_line`, change the status-withheld early return and the end of the function so the amount is gated only by `amount`:

```python
    amount_line = _amount_line(order.order) if "amount" in reveal_fields else None
    if "status" not in reveal_fields:
        withheld = f"- {label} (the store has not approved sharing its status over WhatsApp)"
        return withheld if amount_line is None else f"{withheld}\n{amount_line}"
```
and just before `estimate_line = _delivery_estimate_line(...)` add `if amount_line is not None: lines.append(amount_line)`. Update the `_order_line` docstring field list to include `amount` ("adds the order total; for an unpaid COD order it is the amount to pay on delivery"). Add this paragraph to the order-tracking system prompt after the "Cash on Delivery order is still marked Pending" paragraph:

```
If the customer asks how much they have to pay (including how much to pay on delivery for a
Cash on Delivery order), answer from the "Order total" line of THEIR order. If that order has no
"Order total" line, say the store has not enabled sharing amounts over WhatsApp and that the
exact amount is on their order confirmation; never estimate or compute an amount yourself.
```
- [ ] **Step 4:** `python -m pytest tests/agents -q`. Expected: PASS. `ruff check . && mypy app`.
- [ ] **Step 5:** Compliance grep; commit:

```bash
git add backend/app/agents/order_tracking.py backend/tests/agents/test_order_tracking.py
git commit -m "feat(agents): state the order total and COD amount to pay when amount disclosure is on" -m "Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

---

### Task 3: Route order-specific payment and amount questions to `order_tracking`

**Files:**
- Modify: `backend/app/agents/router.py` (`_ROUTER_PROMPT` `order_tracking` and `policy` bullets)
- Test: `backend/tests/agents/test_router.py` (append)

**Interfaces:** none new. The router is an LLM call, so the test pins the prompt text and the classification plumbing (the real routing is judged in the Task 18 live drill).

- [ ] **Step 1: Failing test.** Append:

```python
from app.agents.router import _ROUTER_PROMPT


def test_router_prompt_sends_order_specific_payment_questions_to_order_tracking() -> None:
    lowered = _ROUTER_PROMPT.lower()
    assert "how much" in lowered and "cod amount" in lowered
    order_tracking_bullet = lowered.split("- order_tracking:")[1].split("- product_search:")[0]
    assert "how much" in order_tracking_bullet
    policy_bullet = lowered.split("- policy:")[1].split("- recommendations:")[0]
    assert "general cod" in policy_bullet
```
- [ ] **Step 2:** `python -m pytest tests/agents/test_router.py -q -k payment`. Expected: FAIL (`IndexError` or assertion).
- [ ] **Step 3: Implement.** Append to the `order_tracking` bullet text (before the next bullet): ` A question about how much THEY must pay for an order they placed ("how much do I pay", "my COD amount", "kitna payment karna hai", "order total") belongs here too, not policy.` In the `policy` bullet, after "COD availability" insert ` (general COD policy only, never the amount of a specific order the customer placed)`; keep the bullet's other wording unchanged.
- [ ] **Step 4:** `python -m pytest tests/agents/test_router.py -q`. Expected: PASS. `ruff check . && mypy app`.
- [ ] **Step 5:** Commit:

```bash
git add backend/app/agents/router.py backend/tests/agents/test_router.py
git commit -m "feat(agents): route order-specific payment and amount questions to order tracking" -m "Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

---

### Task 4: OWNER GATE - ship the amount fix

NOT executed by the developer.

- [ ] **Step 1:** Developer runs the full gate locally: `python -m pytest -q`, `ruff check .`, `mypy app`, compliance grep. Report the counts.
- [ ] **Step 2 (owner approval):** Push only on explicit approval (Vercel auto-deploys from `main`; rule 7). No schema or migration is involved.
- [ ] **Step 3 (owner, after deploy):** In the admin panel (Controls -> Reveal fields) tick "order total". The production setting is stored as five values and the new default does not overwrite it; until ticked the bot will not state amounts. Record the tick in `docs/FR/_pipeline_status.md`.
- [ ] **Step 4 (owner, live check):** From an allowlisted number that owns a COD order send "Kitna payment karna hai cod mai". Expected: the reply states the order total as the amount to pay on delivery. Send the same text from a number that does NOT own any order; expected: no amount, asks for the order number. Log the result in `_pipeline_status.md`.

---

# PART B - Pre-dispatch size change

### Task 5: Verify the order-edit mutations against 2026-07 and record them

**Files:**
- Modify: `docs/phase0-verification-results.md` (append a section; no app code)

**Interfaces:** Produces the verified mutation shapes that Tasks 7 and 9 encode. Read-only; nothing is executed against production data.

- [ ] **Step 1:** With the Shopify MCP `graphql_schema` tool (Admin schema; if `store_info` shows a store other than the Thetavas one, that is fine, the schema is store-independent) look up `orderEditBegin`, `orderEditAddVariant`, `orderEditSetQuantity`, `orderEditCommit`, and the types `CalculatedOrder`, `CalculatedLineItem`, `ProductVariant`, `InventoryItem`, `ProductOption`. Confirm these exact signatures (verified once during planning on 2026-12-10, re-confirm because the API moves quarterly):
  - `orderEditBegin(id: ID!)` -> `{ calculatedOrder { id lineItems { nodes { id quantity variant { id } } } } userErrors { field message } }`
  - `orderEditAddVariant(id: ID!, variantId: ID!, quantity: Int!, allowDuplicates: Boolean, locationId: ID)` -> `{ calculatedLineItem { id } calculatedOrder { id } userErrors { field message } }`
  - `orderEditSetQuantity(id: ID!, lineItemId: ID!, quantity: Int!, restock: Boolean)` -> `{ calculatedOrder { id totalPriceSet { shopMoney { amount currencyCode } } } userErrors { field message } }`
  - `orderEditCommit(id: ID!, notifyCustomer: Boolean, staffNote: String)` -> `{ order { id } userErrors { field message } }`
  - `ProductVariant`: `id title price availableForSale inventoryQuantity inventoryPolicy inventoryItem { tracked } selectedOptions { name value }`; `Product.options { name }`, `Product.variants(first:)`.
  If any name or arg differs, STOP and amend Tasks 7 and 9 before coding them.
- [ ] **Step 2:** Run ONE read-only `graphql_query` against the connected store to prove the variant read shape parses (substitute a real product gid from `products(first: 1)`):

```graphql
query($id: ID!) { product(id: $id) { id options { name } variants(first: 100) {
  pageInfo { hasNextPage }
  nodes { id title price availableForSale inventoryQuantity inventoryItem { tracked }
          selectedOptions { name value } } } } }
```
Record: the option name(s) actually used for size on the Thetavas catalog (expected `Size`), whether any product uses a non-English option name, and what `inventoryItem.tracked` / `inventoryQuantity` look like for an in-stock and a sold-out size. This answers the spec's open points 2 and 3 empirically.
- [ ] **Step 3:** Append a dated section "Order edit mutations (Admin API 2026-07), verified 2026-12-10" to `docs/phase0-verification-results.md` containing the four signatures above, the variant read shape, and the recorded catalog observations. State clearly: "mutations NOT yet exercised on a live order; see the Task 18 owner drill".
- [ ] **Step 4:** Commit:

```bash
git add docs/phase0-verification-results.md
git commit -m "docs: record verified order-edit mutation shapes for Admin API 2026-07" -m "Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

---

### Task 6: Line item and variant ids on the live order read

**Files:**
- Modify: `backend/app/shopify/models.py` (`LineItem`; new `ProductVariantInfo`)
- Modify: `backend/app/shopify/client.py` (`ORDER_FIELDS` lineItems selection, `_line_items_from_node`)
- Test: `backend/tests/test_client_reads.py` (append; match that file's existing helper style, it already builds a mocked GraphQL order node)

**Interfaces:**
- Produces:

```python
@dataclass(frozen=True)
class LineItem:                       # existing fields unchanged, three appended with defaults
    title: str
    quantity: int
    variant_title: str | None
    price: Money | None
    sku: str | None = None
    gid: str | None = None
    variant_gid: str | None = None
    product_gid: str | None = None

@dataclass(frozen=True)
class ProductVariantInfo:
    gid: str
    title: str
    price: str                         # Money amount string, shop currency, e.g. "1099.00"
    selected_options: tuple[tuple[str, str], ...]   # (option name, value)
    inventory_quantity: int | None
    tracked: bool
    available_for_sale: bool
```
- All appended fields default to `None`, so the mirror, webhook parsers and every existing test that constructs `LineItem(...)` keep working unchanged.

- [ ] **Step 1: Failing test.** Append to `tests/test_client_reads.py`:

```python
def test_line_items_carry_line_variant_and_product_gids() -> None:
    from app.shopify.client import _line_items_from_node

    node = {"lineItems": {"edges": [{"node": {
        "id": "gid://shopify/LineItem/11", "title": "Kurta", "quantity": 1,
        "variant": {"id": "gid://shopify/ProductVariant/21", "title": "M",
                    "product": {"id": "gid://shopify/Product/31"}},
        "sku": "K-M",
        "originalUnitPriceSet": {"shopMoney": {"amount": "1099.00", "currencyCode": "INR"}},
    }}]}}
    (item,) = _line_items_from_node(node)
    assert item.gid == "gid://shopify/LineItem/11"
    assert item.variant_gid == "gid://shopify/ProductVariant/21"
    assert item.product_gid == "gid://shopify/Product/31"


def test_line_item_without_a_variant_leaves_ids_none() -> None:
    from app.shopify.client import _line_items_from_node

    node = {"lineItems": {"edges": [{"node": {"title": "Gift", "quantity": 1, "variant": None}}]}}
    (item,) = _line_items_from_node(node)
    assert item.gid is None and item.variant_gid is None and item.product_gid is None
```
- [ ] **Step 2:** `python -m pytest tests/test_client_reads.py -q -k "gids or leaves_ids"`. Expected: FAIL (`AttributeError: 'LineItem' ... gid`).
- [ ] **Step 3: Implement.** Add the three fields and `ProductVariantInfo` to `models.py` as above. In `client.py` change the lineItems selection in `ORDER_FIELDS` to:

```python
    "lineItems(first: 50) { edges { node { id title quantity "
    "variant { id title product { id } } sku "
    "originalUnitPriceSet { shopMoney { amount currencyCode } } } } }"
```
and in `_line_items_from_node` add `gid=item_node.get("id"), variant_gid=variant.get("id"), product_gid=(variant.get("product") or {}).get("id")` to the `LineItem(...)` call.
- [ ] **Step 4:** `python -m pytest tests/test_client_reads.py tests/test_client_graphql.py tests/test_shopify_orders.py tests/store -q`. Expected: PASS (defaults keep everything else green). `ruff check . && mypy app`.
- [ ] **Step 5:** Commit:

```bash
git add backend/app/shopify/models.py backend/app/shopify/client.py backend/tests/test_client_reads.py
git commit -m "feat(shopify): read line item, variant and product ids on the live order query" -m "Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

---

### Task 7: `ShopifyClient.get_product_variants`

**Files:**
- Modify: `backend/app/shopify/client.py` (new method after `search_products`)
- Test: `backend/tests/test_client_order_edit.py` (create)

**Interfaces:**
- Consumes: `ProductVariantInfo` (Task 6), `ShopifyClient._graphql`.
- Produces: `async def get_product_variants(self, product_gid: str) -> list[ProductVariantInfo]` - empty list when the product does not exist; raises `ShopifyGraphQLError(["variants truncated"])` when the product has more than 100 variants (`pageInfo.hasNextPage`), because a partial list could wrongly report a size as missing.

- [ ] **Step 1: Failing tests.** Create `tests/test_client_order_edit.py`:

```python
import json

import httpx
import pytest

from app.shopify.errors import ShopifyGraphQLError
from app.shopify.models import ProductVariantInfo
from tests.test_client_graphql import grant_or, make_client, seed


def _variant_node(vid: str, size: str, qty: int | None, tracked: bool = True,
                  price: str = "1099.00", available: bool = True) -> dict:
    return {"id": vid, "title": size, "price": price, "availableForSale": available,
            "inventoryQuantity": qty, "inventoryItem": {"tracked": tracked},
            "selectedOptions": [{"name": "Size", "value": size}]}


async def test_get_product_variants_parses_stock_options_and_price(settings, master_key) -> None:
    captured: dict = {}

    def gql(request: httpx.Request) -> httpx.Response:
        captured.update(json.loads(request.content))
        return httpx.Response(200, json={"data": {"product": {
            "id": "gid://shopify/Product/1",
            "variants": {"pageInfo": {"hasNextPage": False}, "nodes": [
                _variant_node("gid://shopify/ProductVariant/1", "M", 3),
                _variant_node("gid://shopify/ProductVariant/2", "L", 0),
            ]}}}})

    client, config = make_client(settings, master_key, grant_or(gql))
    await seed(config)
    variants = await client.get_product_variants("gid://shopify/Product/1")
    assert captured["variables"] == {"id": "gid://shopify/Product/1"}
    assert variants[0] == ProductVariantInfo(
        gid="gid://shopify/ProductVariant/1", title="M", price="1099.00",
        selected_options=(("Size", "M"),), inventory_quantity=3, tracked=True,
        available_for_sale=True,
    )
    assert variants[1].inventory_quantity == 0


async def test_get_product_variants_unknown_product_is_empty(settings, master_key) -> None:
    def gql(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": {"product": None}})

    client, config = make_client(settings, master_key, grant_or(gql))
    await seed(config)
    assert await client.get_product_variants("gid://shopify/Product/9") == []


async def test_get_product_variants_truncated_list_raises(settings, master_key) -> None:
    def gql(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": {"product": {
            "id": "gid://shopify/Product/1",
            "variants": {"pageInfo": {"hasNextPage": True}, "nodes": []}}}})

    client, config = make_client(settings, master_key, grant_or(gql))
    await seed(config)
    with pytest.raises(ShopifyGraphQLError):
        await client.get_product_variants("gid://shopify/Product/1")
```
- [ ] **Step 2:** `python -m pytest tests/test_client_order_edit.py -q`. Expected: FAIL (`AttributeError: ... get_product_variants`).
- [ ] **Step 3: Implement** in `ShopifyClient`:

```python
    async def get_product_variants(self, product_gid: str) -> list[ProductVariantInfo]:
        data = await self._graphql(
            "query($id: ID!) { product(id: $id) { id variants(first: 100) { "
            "pageInfo { hasNextPage } nodes { id title price availableForSale "
            "inventoryQuantity inventoryItem { tracked } "
            "selectedOptions { name value } } } } }",
            {"id": product_gid},
        )
        product = data.get("product")
        if not product:
            return []
        variants = product.get("variants") or {}
        if (variants.get("pageInfo") or {}).get("hasNextPage"):
            raise ShopifyGraphQLError(["variants truncated"])
        return [_variant_from_node(n) for n in variants.get("nodes") or []]
```
with a module-level parser next to `_product_from_node`:

```python
def _variant_from_node(node: dict[str, Any]) -> ProductVariantInfo:
    return ProductVariantInfo(
        gid=str(node["id"]),
        title=str(node.get("title", "")),
        price=str(node.get("price", "")),
        selected_options=tuple(
            (str(o.get("name", "")), str(o.get("value", "")))
            for o in node.get("selectedOptions") or []
        ),
        inventory_quantity=node.get("inventoryQuantity"),
        tracked=bool((node.get("inventoryItem") or {}).get("tracked")),
        available_for_sale=bool(node.get("availableForSale")),
    )
```
and import `ProductVariantInfo`.
- [ ] **Step 4:** `python -m pytest tests/test_client_order_edit.py -q`, `ruff check . && mypy app`. Expected: PASS.
- [ ] **Step 5:** Commit `feat(shopify): read a product's variants with price, options and stock` (trailer as above) adding `backend/app/shopify/client.py backend/tests/test_client_order_edit.py`.

---

### Task 8: Pure size-change eligibility (`core/size_change.py`)

**Files:**
- Create: `backend/app/core/size_change.py`
- Test: `backend/tests/core/test_size_change.py`

**Interfaces:**
- Consumes: `Order`, `LineItem`, `ProductVariantInfo`, `Money`.
- Produces:

```python
SIZE_CHANGED_TAG = "size-changed"
SIZE_CHANGE_ACTION = "size_change_requested"

@dataclass(frozen=True)
class SizeChangeFacts:                  # what the exchange agent reports (facts only)
    order_gid: str
    line: int | None                    # 1-based position among the order's live lines, or None
    size: str                           # requested size, stripped, 1..20 chars

SizeChangeReason = Literal[
    "ok", "cancelled", "dispatched", "already_changed", "line_unknown",
    "no_size_option", "same_size", "size_unavailable", "out_of_stock", "price_differs",
]
Disposition = Literal["offer", "case", "too_late", "cancelled", "same_size"]

@dataclass(frozen=True)
class SizeChangeDecision:
    reason: SizeChangeReason
    old_size: str | None = None
    target: ProductVariantInfo | None = None
    @property
    def ok(self) -> bool: ...          # reason == "ok"

def size_of_variant(variant: ProductVariantInfo) -> str | None
def variant_in_stock(variant: ProductVariantInfo) -> bool
def decide_size_change(order: Order, line: LineItem, requested_size: str,
                       variants: Sequence[ProductVariantInfo], prior_edit: bool) -> SizeChangeDecision
def disposition_for(reason: SizeChangeReason) -> Disposition
def live_lines(order: Order) -> list[LineItem]        # lines with quantity >= 1 (order preserved)

@dataclass(frozen=True)
class SizePayload:
    order_gid: str
    line_gid: str
    size: str
def encode_size_payload(order_gid: str, line_gid: str, size: str) -> str
def decode_size_payload(payload: str) -> SizePayload | None
```
- Rules (these ARE the spec's eligibility list; implement exactly):
  - Size option = an option whose name, `casefold()` and stripped, is in `{"size", "sizes", "साइज़", "साइज", "સાઇઝ"}`; if the variant has none of those but exactly ONE option, that option is the size. Otherwise `size_of_variant` returns `None`.
  - Size comparison is `casefold()` + stripped; no alias table (Open item 4).
  - In stock: tracked -> `inventory_quantity` is not None and > 0; untracked -> `available_for_sale`. A variant that sells past zero (policy CONTINUE) with quantity 0 is treated as OUT of stock (conservative for an automated edit).
  - Dispatched: `order.fulfillment_status` upper-cased not in `{None, "UNFULFILLED"}` (same set the cancel flow uses; any other state, including `ON_HOLD`, is treated as not editable).
  - Same price: `Decimal(line.price.amount) == Decimal(variant.price)`; a missing line price or an unparsable amount is `price_differs`.
  - Check order: cancelled, dispatched, already_changed (`prior_edit` or `SIZE_CHANGED_TAG` in `order.tags`, case-insensitive), line_unknown (`line.quantity < 1` or `variant_gid` is None), old variant not in `variants` or no size option -> `no_size_option`, requested size not found -> `size_unavailable`, target is the line's current variant or its size equals the old size -> `same_size`, `out_of_stock`, `price_differs`, `ok`.
  - Dispositions: `ok` -> `offer`; `cancelled` -> `cancelled`; `dispatched` -> `too_late`; `same_size` -> `same_size`; every other reason -> `case`.
  - Payload: `order:size:confirm:{order_gid}|{line_gid}|{size}`; `decode` returns `None` unless it starts with that prefix, splits into exactly three `|` parts, the first two start with `gid://`, and `size` is 1..20 chars with no `|`. `encode` raises `ValueError` for a size containing `|` or longer than 20 (callers only encode sizes already validated by `_validated_size_change`). Total length stays well under WhatsApp's 256-char button id limit; `encode` also raises if the result exceeds 256.

- [ ] **Step 1: Failing tests.** Create `tests/core/test_size_change.py`:

```python
import pytest

from app.core.size_change import (
    SIZE_CHANGED_TAG,
    decide_size_change,
    decode_size_payload,
    disposition_for,
    encode_size_payload,
    live_lines,
    variant_in_stock,
)
from app.shopify.models import LineItem, Money, Order, ProductVariantInfo

OLD = "gid://shopify/ProductVariant/1"


def _variant(vid: str, size: str, qty: int | None = 5, *, price: str = "1099.00",
             tracked: bool = True, available: bool = True,
             option: str = "Size") -> ProductVariantInfo:
    return ProductVariantInfo(vid, size, price, ((option, size),), qty, tracked, available)


def _line(**kw: object) -> LineItem:
    base = dict(title="Kurta", quantity=1, variant_title="M", price=Money("1099.00", "INR"),
                gid="gid://shopify/LineItem/10", variant_gid=OLD,
                product_gid="gid://shopify/Product/5")
    base.update(kw)
    return LineItem(**base)  # type: ignore[arg-type]


def _order(**kw: object) -> Order:
    base = dict(gid="gid://shopify/Order/1", name="tavas6220", email=None, phone="+919999999999",
                shipping_phone=None, billing_phone=None, financial_status="PENDING",
                fulfillment_status="UNFULFILLED", cancelled_at=None, tags=(),
                payment_gateway_names=("Cash on Delivery",), total=Money("1099.00", "INR"),
                customer_locale=None, line_items=(_line(),))
    base.update(kw)
    return Order(**base)  # type: ignore[arg-type]


VARIANTS = [_variant(OLD, "M"), _variant("gid://shopify/ProductVariant/2", "L"),
            _variant("gid://shopify/ProductVariant/3", "XL", 0)]


def _decide(order: Order | None = None, line: LineItem | None = None, size: str = "L",
            variants: list[ProductVariantInfo] | None = None, prior: bool = False):
    o = order or _order()
    return decide_size_change(o, line or o.line_items[0], size, variants or VARIANTS, prior)


def test_eligible_change_returns_the_target_variant() -> None:
    d = _decide()
    assert d.ok and d.reason == "ok" and d.old_size == "M"
    assert d.target is not None and d.target.gid == "gid://shopify/ProductVariant/2"


@pytest.mark.parametrize("kwargs,reason", [
    ({"order": _order(cancelled_at="2026-12-10T00:00:00Z")}, "cancelled"),
    ({"order": _order(fulfillment_status="FULFILLED")}, "dispatched"),
    ({"order": _order(fulfillment_status="PARTIALLY_FULFILLED")}, "dispatched"),
    ({"order": _order(fulfillment_status="ON_HOLD")}, "dispatched"),
    ({"prior": True}, "already_changed"),
    ({"order": _order(tags=("Size-Changed",))}, "already_changed"),
    ({"line": _line(quantity=0)}, "line_unknown"),
    ({"line": _line(variant_gid=None)}, "line_unknown"),
    ({"size": "XXL"}, "size_unavailable"),
    ({"size": "m"}, "same_size"),
    ({"size": "xl"}, "out_of_stock"),
    ({"variants": [_variant(OLD, "M"), _variant("gid://shopify/ProductVariant/2", "L", price="1199.00")]},
     "price_differs"),
    ({"line": _line(price=None)}, "price_differs"),
    ({"variants": [_variant("gid://shopify/ProductVariant/9", "L")]}, "no_size_option"),
])
def test_decide_reasons(kwargs: dict, reason: str) -> None:
    assert _decide(**kwargs).reason == reason


def test_requested_size_is_matched_case_insensitively() -> None:
    assert _decide(size=" l ").ok


def test_option_name_in_other_scripts_and_single_option_fallback() -> None:
    hindi = [_variant(OLD, "M", option="साइज़"), _variant("gid://shopify/ProductVariant/2", "L", option="साइज़")]
    assert _decide(variants=hindi).ok
    odd = [_variant(OLD, "M", option="Fit"), _variant("gid://shopify/ProductVariant/2", "L", option="Fit")]
    assert _decide(variants=odd).ok  # exactly one option -> treated as the size


def test_two_unrelated_options_with_no_size_option_is_no_size_option() -> None:
    two = ProductVariantInfo(OLD, "x", "1099.00", (("Colour", "Red"), ("Fit", "Slim")), 5, True, True)
    other = ProductVariantInfo("gid://shopify/ProductVariant/2", "y", "1099.00",
                               (("Colour", "Red"), ("Fit", "Loose")), 5, True, True)
    assert _decide(variants=[two, other], size="Loose").reason == "no_size_option"


@pytest.mark.parametrize("variant,expected", [
    (_variant("v", "M", 3), True),
    (_variant("v", "M", 0), False),
    (_variant("v", "M", None), False),
    (_variant("v", "M", None, tracked=False, available=True), True),
    (_variant("v", "M", None, tracked=False, available=False), False),
])
def test_variant_in_stock(variant: ProductVariantInfo, expected: bool) -> None:
    assert variant_in_stock(variant) is expected


def test_dispositions() -> None:
    assert disposition_for("ok") == "offer"
    assert disposition_for("dispatched") == "too_late"
    assert disposition_for("cancelled") == "cancelled"
    assert disposition_for("same_size") == "same_size"
    for r in ("already_changed", "line_unknown", "no_size_option", "size_unavailable",
              "out_of_stock", "price_differs"):
        assert disposition_for(r) == "case"


def test_live_lines_skips_zero_quantity_lines_and_keeps_order() -> None:
    lines = (_line(title="A"), _line(title="B", quantity=0), _line(title="C"))
    assert [ln.title for ln in live_lines(_order(line_items=lines))] == ["A", "C"]


def test_payload_round_trip_and_rejections() -> None:
    p = encode_size_payload("gid://shopify/Order/1", "gid://shopify/LineItem/10", "XL")
    assert p == "order:size:confirm:gid://shopify/Order/1|gid://shopify/LineItem/10|XL"
    got = decode_size_payload(p)
    assert got is not None and (got.order_gid, got.line_gid, got.size) == (
        "gid://shopify/Order/1", "gid://shopify/LineItem/10", "XL")
    assert decode_size_payload("order:size:confirm:gid://x|gid://y") is None
    assert decode_size_payload("order:size:confirm:nope|gid://y|XL") is None
    assert decode_size_payload("order:confirm:gid://x") is None
    with pytest.raises(ValueError):
        encode_size_payload("gid://o", "gid://l", "a|b")
    with pytest.raises(ValueError):
        encode_size_payload("gid://o", "gid://l", "x" * 21)


def test_the_tag_constant() -> None:
    assert SIZE_CHANGED_TAG == "size-changed"
```
- [ ] **Step 2:** `python -m pytest tests/core/test_size_change.py -q`. Expected: FAIL (`ModuleNotFoundError: app.core.size_change`).
- [ ] **Step 3: Implement** `backend/app/core/size_change.py` implementing every rule listed in Interfaces above (pure functions, `Decimal` for price, `InvalidOperation` caught and mapped to `price_differs`). Module docstring: "Deterministic pre-dispatch size-change eligibility. A pure function of (live Order, line, requested size, live variants, prior-edit flag); the LLM only supplies the requested size and never decides eligibility."
- [ ] **Step 4:** `python -m pytest tests/core/test_size_change.py -q`, `ruff check . && mypy app`, compliance grep. Expected: PASS, clean.
- [ ] **Step 5:** Commit `feat(core): add deterministic pre-dispatch size-change eligibility` (files `backend/app/core/size_change.py backend/tests/core/test_size_change.py`).

---

### Task 9: `ShopifyClient.edit_order_variant` (the mutation adapter)

**Files:**
- Modify: `backend/app/shopify/errors.py` (new `SizeEditError`)
- Modify: `backend/app/shopify/client.py` (new method after `cancel_order`)
- Test: `backend/tests/test_client_order_edit.py` (append)

**Interfaces:**
- Consumes: Task 5's verified signatures; `AuthorizedOrder` (the ADR-004 mutation gate: the method takes `auth`, never a bare gid).
- Produces:

```python
class SizeEditError(ShopifyError):
    def __init__(self, reason: str) -> None: ...   # reason in {"line_not_found","ambiguous_line","total_changed","missing_ids"}; self.reason

async def edit_order_variant(
    self, auth: AuthorizedOrder, *, old_variant_gid: str, new_variant_gid: str,
    quantity: int, expected_total: Money,
) -> None
```
- Behaviour, in order:
  1. `orderEditBegin(id: auth.order.gid)`; userErrors -> `ShopifyGraphQLError`. Find the calculated line whose `variant.id == old_variant_gid` and `quantity >= 1`. Zero matches -> `SizeEditError("line_not_found")`; more than one -> `SizeEditError("ambiguous_line")`. (The session is simply abandoned; an uncommitted session changes nothing.)
  2. `orderEditAddVariant(id: calc_id, variantId: new_variant_gid, quantity: quantity, allowDuplicates: true)`.
  3. `orderEditSetQuantity(id: calc_id, lineItemId: <calculated line id>, quantity: 0, restock: true)`; read `calculatedOrder.totalPriceSet.shopMoney`.
  4. If the calculated total amount (Decimal) or currency differs from `expected_total` -> `SizeEditError("total_changed")` WITHOUT committing.
  5. `orderEditCommit(id: calc_id, notifyCustomer: false, staffNote: "Size change confirmed by the customer on WhatsApp")`; userErrors -> `ShopifyGraphQLError`.
  Any userErrors from steps 1-3 raise `ShopifyGraphQLError` with the messages (same shape as `add_tags`). Each mutation uses the existing `_graphql` (explicit timeout and typed errors already there).

- [ ] **Step 1: Failing tests.** Append to `tests/test_client_order_edit.py` (reuse `grant_or`, `make_client`, `seed`; build the AUTH like `tests/test_client_mutations.py`):

```python
from app.shopify.errors import SizeEditError
from app.shopify.models import AuthorizedOrder, Money
from tests.test_models import make_order

AUTH = AuthorizedOrder(order=make_order(phone="+919999999999"), verified_phone="+919999999999")
OLD, NEW = "gid://shopify/ProductVariant/1", "gid://shopify/ProductVariant/2"


class _Edit:
    """Scripted Shopify responding to the four order-edit mutations; records each call."""

    def __init__(self, *, total: str = "1099.00", begin_lines: list[dict] | None = None,
                 add_errors: list[dict] | None = None, commit_errors: list[dict] | None = None) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.total = total
        self.begin_lines = begin_lines if begin_lines is not None else [
            {"id": "gid://shopify/CalculatedLineItem/7", "quantity": 1, "variant": {"id": OLD}}]
        self.add_errors = add_errors or []
        self.commit_errors = commit_errors or []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        q = body["query"]
        name = next(n for n in ("orderEditBegin", "orderEditAddVariant", "orderEditSetQuantity",
                                "orderEditCommit") if n in q)
        self.calls.append((name, body["variables"]))
        if name == "orderEditBegin":
            data = {"orderEditBegin": {"calculatedOrder": {"id": "gid://shopify/CalculatedOrder/1",
                    "lineItems": {"nodes": self.begin_lines}}, "userErrors": []}}
        elif name == "orderEditAddVariant":
            data = {"orderEditAddVariant": {"userErrors": self.add_errors}}
        elif name == "orderEditSetQuantity":
            data = {"orderEditSetQuantity": {"calculatedOrder": {"totalPriceSet": {"shopMoney": {
                    "amount": self.total, "currencyCode": "INR"}}}, "userErrors": []}}
        else:
            data = {"orderEditCommit": {"order": {"id": AUTH.order.gid}, "userErrors": self.commit_errors}}
        return httpx.Response(200, json={"data": data})


async def _client(settings, master_key, edit: _Edit):
    client, config = make_client(settings, master_key, grant_or(edit))
    await seed(config)
    return client


async def test_edit_runs_begin_add_set_zero_restock_commit_in_order(settings, master_key) -> None:
    edit = _Edit()
    client = await _client(settings, master_key, edit)
    await client.edit_order_variant(AUTH, old_variant_gid=OLD, new_variant_gid=NEW, quantity=2,
                                    expected_total=Money("1099.00", "INR"))
    assert [n for n, _ in edit.calls] == ["orderEditBegin", "orderEditAddVariant",
                                          "orderEditSetQuantity", "orderEditCommit"]
    v = dict(edit.calls)
    assert v["orderEditBegin"] == {"id": AUTH.order.gid}
    assert v["orderEditAddVariant"] == {"id": "gid://shopify/CalculatedOrder/1",
                                        "variantId": NEW, "quantity": 2}
    assert v["orderEditSetQuantity"] == {"id": "gid://shopify/CalculatedOrder/1",
        "lineItemId": "gid://shopify/CalculatedLineItem/7", "quantity": 0, "restock": True}
    assert v["orderEditCommit"]["notify"] is False


async def test_total_change_aborts_before_commit(settings, master_key) -> None:
    edit = _Edit(total="1199.00")
    client = await _client(settings, master_key, edit)
    with pytest.raises(SizeEditError) as err:
        await client.edit_order_variant(AUTH, old_variant_gid=OLD, new_variant_gid=NEW, quantity=1,
                                        expected_total=Money("1099.00", "INR"))
    assert err.value.reason == "total_changed"
    assert "orderEditCommit" not in [n for n, _ in edit.calls]


async def test_unknown_old_variant_is_line_not_found_and_nothing_is_added(settings, master_key) -> None:
    edit = _Edit(begin_lines=[{"id": "gid://shopify/CalculatedLineItem/7", "quantity": 1,
                               "variant": {"id": "gid://shopify/ProductVariant/99"}}])
    client = await _client(settings, master_key, edit)
    with pytest.raises(SizeEditError) as err:
        await client.edit_order_variant(AUTH, old_variant_gid=OLD, new_variant_gid=NEW, quantity=1,
                                        expected_total=Money("1099.00", "INR"))
    assert err.value.reason == "line_not_found"
    assert [n for n, _ in edit.calls] == ["orderEditBegin"]


async def test_two_lines_with_the_same_variant_are_ambiguous(settings, master_key) -> None:
    line = {"id": "gid://shopify/CalculatedLineItem/7", "quantity": 1, "variant": {"id": OLD}}
    edit = _Edit(begin_lines=[line, {**line, "id": "gid://shopify/CalculatedLineItem/8"}])
    client = await _client(settings, master_key, edit)
    with pytest.raises(SizeEditError) as err:
        await client.edit_order_variant(AUTH, old_variant_gid=OLD, new_variant_gid=NEW, quantity=1,
                                        expected_total=Money("1099.00", "INR"))
    assert err.value.reason == "ambiguous_line"


async def test_user_errors_raise_graphql_error_and_stop(settings, master_key) -> None:
    edit = _Edit(add_errors=[{"message": "Variant is out of stock"}])
    client = await _client(settings, master_key, edit)
    with pytest.raises(ShopifyGraphQLError):
        await client.edit_order_variant(AUTH, old_variant_gid=OLD, new_variant_gid=NEW, quantity=1,
                                        expected_total=Money("1099.00", "INR"))
    assert [n for n, _ in edit.calls] == ["orderEditBegin", "orderEditAddVariant"]


async def test_commit_user_errors_raise(settings, master_key) -> None:
    edit = _Edit(commit_errors=[{"message": "Cannot edit a fulfilled order"}])
    client = await _client(settings, master_key, edit)
    with pytest.raises(ShopifyGraphQLError):
        await client.edit_order_variant(AUTH, old_variant_gid=OLD, new_variant_gid=NEW, quantity=1,
                                        expected_total=Money("1099.00", "INR"))
```
The commit mutation text MUST bind the notify flag as the variable name `notify` (`$notify: Boolean!`) so the `["notify"] is False` assertion above holds.
- [ ] **Step 2:** `python -m pytest tests/test_client_order_edit.py -q`. Expected: the new tests FAIL (`AttributeError ... edit_order_variant`, `ImportError SizeEditError`).
- [ ] **Step 3: Implement.** `errors.py`:

```python
class SizeEditError(ShopifyError):
    """A size edit was refused by our own pre-commit checks; nothing was committed."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason
```
`client.py`: implement `edit_order_variant` with four `_graphql` calls using these exact documents (variables are camelCase GraphQL variables; the commit one is named `$notify`):

```python
_EDIT_BEGIN = (
    "mutation($id: ID!) { orderEditBegin(id: $id) { calculatedOrder { id "
    "lineItems(first: 50) { nodes { id quantity variant { id } } } } "
    "userErrors { message } } }"
)
_EDIT_ADD = (
    "mutation($id: ID!, $variantId: ID!, $quantity: Int!) { orderEditAddVariant("
    "id: $id, variantId: $variantId, quantity: $quantity, allowDuplicates: true) "
    "{ userErrors { message } } }"
)
_EDIT_SET_QTY = (
    "mutation($id: ID!, $lineItemId: ID!, $quantity: Int!, $restock: Boolean!) { "
    "orderEditSetQuantity(id: $id, lineItemId: $lineItemId, quantity: $quantity, "
    "restock: $restock) { calculatedOrder { totalPriceSet { shopMoney { amount currencyCode } } } "
    "userErrors { message } } }"
)
_EDIT_COMMIT = (
    "mutation($id: ID!, $notify: Boolean!, $note: String) { orderEditCommit(id: $id, "
    "notifyCustomer: $notify, staffNote: $note) { order { id } userErrors { message } } }"
)
```
The add call sends `{"id", "variantId", "quantity"}` only (as asserted); the commit call sends `{"id", "notify": False, "note": "Size change confirmed by the customer on WhatsApp"}`. Add a private helper `_raise_on_user_errors(node: dict[str, Any]) -> None` that raises `ShopifyGraphQLError([...messages])` (the same pattern as `add_tags`; reuse it only inside this method, do not refactor `add_tags`). Compare totals with `Decimal` and the currency string.
- [ ] **Step 4:** `python -m pytest tests/test_client_order_edit.py -q`, `ruff check . && mypy app`, compliance grep. Expected: PASS, clean.
- [ ] **Step 5:** Commit `feat(shopify): add an order-edit adapter that swaps one variant for another` (files: `backend/app/shopify/errors.py backend/app/shopify/client.py backend/tests/test_client_order_edit.py`).

---

### Task 10: Fixed copy (four languages)

**Files:**
- Modify: `backend/app/channels/copy.py` (`_COPY`, append after the intake keys the intake plan added)
- Modify: `backend/tests/test_copy.py`

**Interfaces:** Produces copy keys (placeholders in braces, filled with `str.format`):
`size_change_ask` ({order} {product} {old} {new}), `size_change_confirm_title`, `size_change_keep_title`, `size_change_done` ({order} {product} {new}), `size_change_kept`, `size_change_failed`, `size_change_unavailable` ({new}), `size_change_not_possible`, `size_change_too_late`, `size_change_already`, `size_change_same` ({new}), `size_change_ask_which` ({items}).

- [ ] **Step 1: Failing tests.** In `tests/test_copy.py` add:

```python
SIZE_KEYS = (
    "size_change_ask", "size_change_confirm_title", "size_change_keep_title", "size_change_done",
    "size_change_kept", "size_change_failed", "size_change_unavailable",
    "size_change_not_possible", "size_change_too_late", "size_change_already",
    "size_change_same", "size_change_ask_which",
)
```
add `+ SIZE_KEYS` to `ALL_KEYS` and append:

```python
from app.channels.whatsapp_sender import MAX_BUTTON_TITLE_LEN


@pytest.mark.parametrize("key", ("size_change_confirm_title", "size_change_keep_title"))
def test_size_change_button_titles_fit_whatsapp(key: str) -> None:
    for language in SUPPORTED_LANGUAGES:
        assert len(copy_for(key, language)) <= MAX_BUTTON_TITLE_LEN, (key, language)


def test_size_change_placeholders_fill_in_every_language() -> None:
    for language in SUPPORTED_LANGUAGES:
        ask = copy_for("size_change_ask", language).format(
            order="tavas6220", product="Kurta", old="M", new="L")
        assert "tavas6220" in ask and "Kurta" in ask and "{" not in ask
        done = copy_for("size_change_done", language).format(
            order="tavas6220", product="Kurta", new="L")
        assert "L" in done and "{" not in done
        assert "{" not in copy_for("size_change_unavailable", language).format(new="L")
        assert "{" not in copy_for("size_change_same", language).format(new="L")
        assert "{" not in copy_for("size_change_ask_which", language).format(items="1. A")


def test_size_change_failure_copy_promises_the_48_hour_reply() -> None:
    for key in ("size_change_failed", "size_change_unavailable", "size_change_not_possible"):
        for language in ("en", "hinglish"):
            assert "48" in copy_for(key, language).format(new="L"), (key, language)


def test_size_change_ask_which_ends_with_a_question_near_the_end() -> None:
    for language in SUPPORTED_LANGUAGES:
        assert "?" in copy_for("size_change_ask_which", language).format(items="1. A")[-120:]


def test_size_change_copy_has_no_emoji() -> None:
    for key in SIZE_KEYS:
        for language in SUPPORTED_LANGUAGES:
            text = copy_for(key, language)
            assert all(ord(ch) < 0x1F000 for ch in text), (key, language)
```
(The suite's existing parametrised tests over `ALL_KEYS` already assert every language is present and non-empty.)
- [ ] **Step 2:** `python -m pytest tests/test_copy.py -q`. Expected: FAIL (`KeyError: 'size_change_ask'`).
- [ ] **Step 3: Implement.** Append to `_COPY`:

```python
    # --- Pre-dispatch size change (2026-12-10): fixed copy, never LLM-written. Button titles
    # are at most 20 characters (WhatsApp limit).
    "size_change_ask": {
        "en": (
            "Change {product} in order {order} from size {old} to size {new}? "
            "Your order has not shipped yet, so we can do this now."
        ),
        "hi": (
            "ऑर्डर {order} में {product} का साइज़ {old} से बदलकर {new} करें? "
            "आपका ऑर्डर अभी भेजा नहीं गया है, इसलिए हम यह अभी कर सकते हैं।"
        ),
        "hinglish": (
            "Order {order} mein {product} ka size {old} se badalkar {new} karein? "
            "Aapka order abhi ship nahi hua hai, isliye hum yeh abhi kar sakte hain."
        ),
        "gu": (
            "ઓર્ડર {order} માં {product} નો સાઇઝ {old} થી બદલીને {new} કરીએ? "
            "તમારો ઓર્ડર હજી મોકલાયો નથી, તેથી અમે આ હમણાં કરી શકીએ છીએ."
        ),
    },
    "size_change_confirm_title": {
        "en": "Confirm change", "hi": "बदलाव करें", "hinglish": "Change karein",
        "gu": "બદલો",
    },
    "size_change_keep_title": {
        "en": "Keep as it is", "hi": "जैसा है रहने दें", "hinglish": "Jaisa hai rehne do",
        "gu": "જેમ છે તેમ રાખો",
    },
    "size_change_done": {
        "en": "Done. {product} in order {order} is now size {new}. It will be dispatched as usual.",
        "hi": "हो गया। ऑर्डर {order} में {product} अब साइज़ {new} है। इसे सामान्य रूप से भेजा जाएगा।",
        "hinglish": (
            "Ho gaya. Order {order} mein {product} ab size {new} hai. "
            "Ise normal tarah se bheja jayega."
        ),
        "gu": "થઈ ગયું. ઓર્ડર {order} માં {product} હવે સાઇઝ {new} છે. તે સામાન્ય રીતે મોકલાશે.",
    },
    "size_change_kept": {
        "en": "No problem, your order stays exactly as it is.",
        "hi": "कोई बात नहीं, आपका ऑर्डर जैसा है वैसा ही रहेगा।",
        "hinglish": "Koi baat nahi, aapka order jaisa hai waisa hi rahega.",
        "gu": "કોઈ વાંધો નથી, તમારો ઓર્ડર જેમ છે તેમ જ રહેશે.",
    },
    "size_change_failed": {
        "en": (
            "We could not change the size automatically. Our team has been informed and "
            "will reply here within 48 hours."
        ),
        "hi": (
            "हम साइज़ अपने आप नहीं बदल पाए। हमारी टीम को बता दिया गया है और वह 48 घंटे के "
            "अंदर यहीं जवाब देगी।"
        ),
        "hinglish": (
            "Hum size apne aap nahi badal paye. Hamari team ko bata diya gaya hai aur woh "
            "48 ghante ke andar yahin reply karegi."
        ),
        "gu": (
            "અમે સાઇઝ આપમેળે બદલી શક્યા નથી. અમારી ટીમને જાણ કરી દેવામાં આવી છે અને તે "
            "48 કલાકમાં અહીં જ જવાબ આપશે."
        ),
    },
    "size_change_unavailable": {
        "en": (
            "Size {new} is not available for this item right now. We have passed this to our "
            "team and they will reply here within 48 hours."
        ),
        "hi": (
            "साइज़ {new} अभी इस आइटम के लिए उपलब्ध नहीं है। हमने यह हमारी टीम को दे दिया है और "
            "वह 48 घंटे के अंदर यहीं जवाब देगी।"
        ),
        "hinglish": (
            "Size {new} abhi is item ke liye available nahi hai. Humne yeh apni team ko de "
            "diya hai aur woh 48 ghante ke andar yahin reply karegi."
        ),
        "gu": (
            "સાઇઝ {new} અત્યારે આ આઇટમ માટે ઉપલબ્ધ નથી. અમે આ અમારી ટીમને આપી દીધું છે અને તે "
            "48 કલાકમાં અહીં જ જવાબ આપશે."
        ),
    },
    "size_change_not_possible": {
        "en": (
            "We cannot change this one automatically. We have passed it to our team and "
            "they will reply here within 48 hours."
        ),
        "hi": (
            "हम इसे अपने आप नहीं बदल सकते। हमने यह हमारी टीम को दे दिया है और वह 48 घंटे के "
            "अंदर यहीं जवाब देगी।"
        ),
        "hinglish": (
            "Hum ise apne aap nahi badal sakte. Humne yeh apni team ko de diya hai aur woh "
            "48 ghante ke andar yahin reply karegi."
        ),
        "gu": (
            "અમે આને આપમેળે બદલી શકતા નથી. અમે આ અમારી ટીમને આપી દીધું છે અને તે 48 કલાકમાં "
            "અહીં જ જવાબ આપશે."
        ),
    },
    "size_change_too_late": {
        "en": (
            "Your order has already been dispatched, so the size can no longer be changed "
            "here. Once it is delivered you can ask for a size exchange within 48 hours of "
            "delivery."
        ),
        "hi": (
            "आपका ऑर्डर भेजा जा चुका है, इसलिए अब यहाँ साइज़ नहीं बदला जा सकता। डिलीवरी के बाद "
            "48 घंटे के अंदर आप साइज़ एक्सचेंज माँग सकते हैं।"
        ),
        "hinglish": (
            "Aapka order dispatch ho chuka hai, isliye ab yahan size nahi badla ja sakta. "
            "Delivery ke baad 48 ghante ke andar aap size exchange maang sakte hain."
        ),
        "gu": (
            "તમારો ઓર્ડર મોકલાઈ ગયો છે, તેથી હવે અહીં સાઇઝ બદલી શકાતો નથી. ડિલિવરી પછી 48 "
            "કલાકમાં તમે સાઇઝ એક્સચેન્જ માંગી શકો છો."
        ),
    },
    "size_change_already": {
        "en": "The size on this order has already been changed once.",
        "hi": "इस ऑर्डर का साइज़ पहले ही एक बार बदला जा चुका है।",
        "hinglish": "Is order ka size pehle hi ek baar badla ja chuka hai.",
        "gu": "આ ઓર્ડરનો સાઇઝ પહેલેથી એક વાર બદલાઈ ચૂક્યો છે.",
    },
    "size_change_same": {
        "en": "That item is already size {new}, so nothing needs to change.",
        "hi": "यह आइटम पहले से ही साइज़ {new} है, इसलिए कुछ बदलने की ज़रूरत नहीं है।",
        "hinglish": "Yeh item pehle se hi size {new} hai, isliye kuch badalne ki zarurat nahi hai.",
        "gu": "આ આઇટમ પહેલેથી જ સાઇઝ {new} છે, તેથી કંઈ બદલવાની જરૂર નથી.",
    },
    "size_change_ask_which": {
        "en": "Your order has more than one item:\n{items}\nWhich item number do you want to change?",
        "hi": "आपके ऑर्डर में एक से ज़्यादा आइटम हैं:\n{items}\nआप किस नंबर का आइटम बदलना चाहते हैं?",
        "hinglish": (
            "Aapke order mein ek se zyada item hain:\n{items}\n"
            "Aap kis number ka item badalna chahte hain?"
        ),
        "gu": "તમારા ઓર્ડરમાં એક કરતાં વધુ આઇટમ છે:\n{items}\nતમે કયા નંબરની આઇટમ બદલવા માંગો છો?",
    },
```
- [ ] **Step 4:** `python -m pytest tests/test_copy.py -q`, `ruff check .`. Expected: PASS (line lengths: keep within the repo's ruff limit, wrap as shown).
- [ ] **Step 5:** Commit `feat(channels): add fixed copy for the pre-dispatch size change` (files `backend/app/channels/copy.py backend/tests/test_copy.py`).

---

### Task 11: Case hand-over helper (reusable by the tap handler)

**Files:**
- Modify: `backend/app/core/conversation.py` (rename `_alert_owner` -> `alert_owner`, `_send_owner_text` -> `send_owner_text`; update every call site and docstring mention in that file only)
- Create: `backend/app/core/case_handover.py`
- Test: `backend/tests/core/test_case_handover.py`

**Interfaces:**
- Consumes: `open_conversation`, `apply_complaint`, `ComplaintDecision`, `decide_complaint`, `alert_owner` / `send_owner_text` (renamed), `fallback_alert_text`, `HANDOFF_PAUSE_WINDOW`, `normalize_phone`, `Container`.
- Produces:

```python
async def hand_over_to_team(
    c: Container, wa_cfg: WhatsAppConfig, controls: AdminControls, wa_id: str, language: str,
) -> bool
```
Returns True when a case was opened or already open (owner alerted for a newly opened one only), False when the case store failed and the legacy 24 h pause fallback was used. It sends NOTHING to the customer (the caller sends its own fixed copy), never raises, and uses category `other` / urgency `normal` for a new case.

- [ ] **Step 1: Mechanical rename.** In `conversation.py` rename the two functions and every reference (`grep -n "_alert_owner\|_send_owner_text" app/core/conversation.py`). Do NOT touch `core/delivery_retry.py` (its own `_alert_owner_retry_exhausted` is unrelated). Run `python -m pytest tests/core tests/test_whatsapp_webhook.py -q`. Expected: PASS (pure rename; if the intake plan's `_alert_owner(..., text=None)` signature exists it is kept as is).
- [ ] **Step 2: Failing tests.** Create `tests/core/test_case_handover.py` using the shared `h` fixture:

```python
from app.admin.controls import AdminControls, save_controls
from app.channels.whatsapp_config import load_whatsapp_config
from app.core.case_handover import hand_over_to_team
from tests.core.harness import PHONE, Harness

OWNER = "+919925491610"
WA_ID = "919999999999"


async def _ctx(h: Harness):
    await save_controls(h.c.config, AdminControls(send_mode="live", owner_alert_number=OWNER))
    from app.admin.controls import load_controls
    return await load_whatsapp_config(h.c.config), await load_controls(h.c.config)


async def test_opens_an_other_category_case_and_alerts_the_owner_once(h: Harness) -> None:
    cfg, controls = await _ctx(h)
    assert await hand_over_to_team(h.c, cfg, controls, WA_ID, "en") is True
    cid = await h.c.conversations.get_or_create(PHONE)
    case = await h.c.cases.get_open(cid)
    assert case is not None and case.category == "other" and case.urgency == "normal"
    assert len(h.ops_alerts) == 1 and h.ops_alerts[0][0] == OWNER
    # A second hand-over while the case is open re-uses it and does not page again.
    assert await hand_over_to_team(h.c, cfg, controls, WA_ID, "en") is True
    assert len(h.ops_alerts) == 1
    assert await h.c.cases.get_open(cid) is not None


async def test_case_store_failure_falls_back_to_the_pause_and_a_fallback_alert(
    h: Harness, monkeypatch
) -> None:
    cfg, controls = await _ctx(h)

    async def boom(*a: object, **k: object) -> None:
        raise RuntimeError("db down")

    monkeypatch.setattr(h.c.cases, "open_case", boom)
    assert await hand_over_to_team(h.c, cfg, controls, WA_ID, "en") is False
    cid = await h.c.conversations.get_or_create(PHONE)
    assert await h.c.conversations.get_paused_until(cid) is not None
    assert len(h.ops_alerts) == 1


async def test_never_sends_anything_to_the_customer(h: Harness) -> None:
    cfg, controls = await _ctx(h)
    await hand_over_to_team(h.c, cfg, controls, WA_ID, "en")
    assert h.sent == []
```
- [ ] **Step 3:** `python -m pytest tests/core/test_case_handover.py -q`. Expected: FAIL (`ModuleNotFoundError: app.core.case_handover`).
- [ ] **Step 4: Implement** `backend/app/core/case_handover.py`:

```python
"""Hand a customer to the team from outside a conversation turn (a failed button-tap action).

Reuses the case machinery of the conversation engine (open_conversation, apply_complaint,
owner alert) but sends nothing to the customer: the caller sends its own fixed copy.
Never raises; a case-store failure degrades to the legacy 24 h pause plus a fallback owner text,
exactly as core/conversation.py does, so a failed automated action can never silently drop a
customer.
"""

import logging
from datetime import UTC, datetime

from app.admin.controls import AdminControls
from app.channels.whatsapp_config import WhatsAppConfig
from app.core.case_alerts import fallback_alert_text
from app.core.case_flow import ComplaintDecision, apply_complaint, decide_complaint
from app.core.conversation import HANDOFF_PAUSE_WINDOW, alert_owner, send_owner_text
from app.core.memory import open_conversation
from app.core.phone import normalize_phone
from app.channels.copy import copy_for
from app.deps import Container

logger = logging.getLogger("app.core.case_handover")


async def hand_over_to_team(
    c: Container, wa_cfg: WhatsAppConfig, controls: AdminControls, wa_id: str, language: str,
) -> bool:
    phone = normalize_phone(wa_id) or wa_id
    now = datetime.now(UTC)
    try:
        conversation_id = await open_conversation(c.conversations, phone)
        existing = await c.cases.get_open(conversation_id)
        decision = (
            ComplaintDecision("open", copy_for("case_opened", language), "other", "normal")
            if existing is None
            else decide_complaint(existing, now, language, "")
        )
        recorded = await apply_complaint(c.cases, decision, existing, conversation_id, phone, now)
    except Exception as exc:
        logger.warning("size-change hand-over: case store failed type=%s", type(exc).__name__)
        await _fallback(c, wa_cfg, controls, phone)
        return False
    case, newly_opened = recorded
    if newly_opened:
        await alert_owner(c, wa_cfg, controls.owner_alert_number, case)
    return True


async def _fallback(
    c: Container, wa_cfg: WhatsAppConfig, controls: AdminControls, phone: str
) -> None:
    try:
        conversation_id = await open_conversation(c.conversations, phone)
        await c.conversations.pause_until(
            conversation_id, datetime.now(UTC) + HANDOFF_PAUSE_WINDOW
        )
    except Exception as exc:
        logger.warning("size-change hand-over: fallback pause failed type=%s", type(exc).__name__)
    await send_owner_text(c, wa_cfg, controls.owner_alert_number, fallback_alert_text(phone))
```
(Sort imports to satisfy ruff; if intake changed `apply_complaint`'s return, use the type it now returns: `tuple[SupportCase, bool]`.)
- [ ] **Step 5:** `python -m pytest tests/core -q`, `ruff check . && mypy app`, compliance grep. Commit:

```bash
git add backend/app/core/conversation.py backend/app/core/case_handover.py backend/tests/core/test_case_handover.py
git commit -m "feat(core): add a case hand-over helper reusable outside the conversation turn" -m "Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

---

### Task 12: Exchange agent reports size-change FACTS

**Files:**
- Modify: `backend/app/agents/base.py` (`AgentReply` gains `size_change`, `buttons`)
- Modify: `backend/app/agents/exchange.py` (prompt, order context, `_validated_size_change`, `run`)
- Test: `backend/tests/agents/test_exchange_size_change.py`

**Interfaces:**
- Consumes: `SizeChangeFacts` (Task 8), `live_lines`.
- Produces:

```python
@dataclass(frozen=True)
class AgentReply:                      # existing fields (text, handoff, complaint_kind from intake) unchanged
    text: str
    handoff: bool = False
    complaint_kind: ComplaintKind | None = None   # (already added by the intake plan)
    size_change: SizeChangeFacts | None = None
    buttons: tuple[tuple[str, str], ...] | None = None   # (button id, title); set by conversation, never by an agent

def _validated_size_change(data: dict[str, object] | None, orders: list[AuthorizedOrder]) -> SizeChangeFacts | None
```
- Validation: `size_change` must be a dict; `order_gid` a string that matches one of the sender's already-resolved `orders`; `size` a string, stripped, 1..20 chars and containing no `|`; `line` an int >= 1, or null; anything else returns `None` (logged with the reason, no data from the model beyond ids/size). Facts are dropped on a turn whose reply is the fallback, mirroring the `create_exchange` rule. When facts are valid, `create_exchange` is ignored for the turn.
- Prompt changes in `_SYSTEM_TEMPLATE` (new paragraph before "Once you know BOTH ..."): for an order whose context line says `"not dispatched yet"`, the customer MAY ask for a different SIZE of the same item before it ships; do not say this is impossible and do not promise anything; once you know which order and the exact size, reply with one short sentence (for example "Let me check that size for you.") and set `"size_change": {"order_gid": "<gid>", "line": <the item number the customer chose, or null>, "size": "<size>"}`. The system checks stock and asks the customer to confirm with a button. Never set both `create_exchange` and `size_change`; never set `size_change` for an order not marked "not dispatched yet". The JSON contract line gains `"size_change": {...} or null`.
- `_order_context_line` adds, for an order that is not cancelled and whose `fulfillment_status` is `None`/`UNFULFILLED` and has no delivery: ` -- not dispatched yet: a size change before dispatch is possible (use size_change, never create_exchange).`

- [ ] **Step 1: Failing tests.** Create `tests/agents/test_exchange_size_change.py`. It imports the helpers `_FakeExchangeStore`, `_CapturingProvider`, `_context` and `_order` from `tests/agents/test_exchange.py` and builds its own unfulfilled order:

```python
import json
from dataclasses import replace

import pytest

from app.agents.exchange import run
from app.core.size_change import SizeChangeFacts
from app.shopify.models import AuthorizedOrder
from tests.agents.test_exchange import _CapturingProvider, _FakeExchangeStore, _context
from tests.agents.test_exchange import _order as _delivered_order

GID = "gid://o/1"
PHONE = "+919999999999"


def _unfulfilled(**changes: object) -> AuthorizedOrder:
    order = replace(
        _delivered_order(gid=GID, fulfillments=()), fulfillment_status="UNFULFILLED", **changes
    )
    return AuthorizedOrder(order=order, verified_phone=PHONE)


def _reply(size_change: object, reply: str = "Let me check that size for you.",
           create_exchange: object = None) -> str:
    return json.dumps({"reply": reply, "handoff": False, "create_exchange": create_exchange,
                       "size_change": size_change})


async def _run(raw: str, orders: list[AuthorizedOrder] | None = None):
    provider = _CapturingProvider(raw)
    store = _FakeExchangeStore()
    reply = await run(_context(provider, "Size m karnii haii", orders or [_unfulfilled()]), store)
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


@pytest.mark.parametrize("raw", [
    {"order_gid": GID, "line": 0, "size": "L"},          # line must be >= 1
    {"order_gid": GID, "line": "1", "size": "L"},        # line must be an int or null
    {"order_gid": GID, "line": True, "size": "L"},       # a bool is not a line number
    {"order_gid": GID, "line": None, "size": "   "},     # blank size
    {"order_gid": GID, "line": None, "size": "x" * 21},  # too long
    {"order_gid": GID, "line": None, "size": "L|XL"},    # payload delimiter
    {"order_gid": GID, "line": None, "size": 5},         # not a string
    {"order_gid": 5, "line": None, "size": "L"},         # gid not a string
    "L",                                                 # not an object
])
async def test_malformed_facts_are_dropped(raw: object) -> None:
    reply, _, _ = await _run(_reply(raw))
    assert reply.size_change is None


async def test_facts_are_ignored_when_the_reply_is_the_fallback() -> None:
    reply, _, _ = await _run(_reply({"order_gid": GID, "line": None, "size": "L"}, reply=""))
    assert reply.size_change is None


async def test_size_change_wins_over_create_exchange_and_writes_nothing() -> None:
    reply, _, store = await _run(_reply(
        {"order_gid": GID, "line": None, "size": "L"},
        create_exchange={"order_gid": GID, "size": "L"},
    ))
    assert reply.size_change is not None
    assert store.created == []


async def test_prompt_marks_only_an_unfulfilled_undelivered_order_not_dispatched_yet() -> None:
    _, provider, _ = await _run(_reply(None), [_unfulfilled()])
    assert provider.captured_messages is not None
    assert "not dispatched yet" in provider.captured_messages[0].content

    for blocked in (
        AuthorizedOrder(order=_delivered_order(gid=GID), verified_phone=PHONE),  # delivered
        _unfulfilled(cancelled_at="2026-12-10T00:00:00Z"),
        _unfulfilled(fulfillment_status="FULFILLED"),
    ):
        _, provider, _ = await _run(_reply(None), [blocked])
        assert provider.captured_messages is not None
        assert "not dispatched yet" not in provider.captured_messages[0].content
```
- [ ] **Step 2:** `python -m pytest tests/agents/test_exchange_size_change.py -q`. Expected: FAIL (`TypeError ... size_change`).
- [ ] **Step 3: Implement** as specified. `run()` flow: parse JSON; compute `reply_text`; if `reply_text != fallback`: `facts = _validated_size_change(data, context.orders)`; if `facts is not None` return `AgentReply(text=reply_text, handoff=False, size_change=facts)` BEFORE the `create_exchange` branch (so `exchanges.create` is never reached on a size-change turn); otherwise continue unchanged.
- [ ] **Step 4:** `python -m pytest tests/agents -q`, `ruff check . && mypy app`, compliance grep. Expected: PASS.
- [ ] **Step 5:** Commit `feat(agents): exchange agent reports size-change facts for unshipped orders` (files `backend/app/agents/base.py backend/app/agents/exchange.py backend/tests/agents/test_exchange_size_change.py`).

---

### Task 13: Offer step (`core/size_change_flow.py`)

**Files:**
- Create: `backend/app/core/size_change_flow.py`
- Test: `backend/tests/core/test_size_change_flow.py`

**Interfaces:**
- Consumes: `SizeChangeFacts`, `decide_size_change`, `disposition_for`, `live_lines`, `encode_size_payload`, `SIZE_CHANGE_ACTION`, `resolve_by_gid`, `copy_for`, `ProductVariantInfo`.
- Produces:

```python
@dataclass(frozen=True)
class SizeOutcome:
    text: str
    handoff: bool = False
    buttons: tuple[tuple[str, str], ...] | None = None

class _Shopify(Protocol):                       # structural, in this module
    async def get_order(self, gid: str) -> Order | None: ...
    async def find_order_by_name(self, raw_name: str) -> Order | None: ...
    async def find_customer_orders_by_phone(self, phone_e164: str) -> list[Order]: ...
    async def get_product_variants(self, product_gid: str) -> list[ProductVariantInfo]: ...

async def evaluate_size_change(
    shopify: _Shopify, ingest: IngestStore, wa_id: str, facts: SizeChangeFacts, language: str,
) -> SizeOutcome
async def prior_size_edit(ingest: IngestStore, wa_id: str, order_gid: str) -> bool   # shared with the tap handler
```
(`IngestStore` is imported only under `TYPE_CHECKING` from `app.store.base`, the same way `order_actions.py` reaches the store through `Container`; if the module already imports the Protocol that way elsewhere in `core`, copy that pattern. `core` must not import `app.store.memory`/`postgres`.)
- Behaviour:
  1. `auth = await resolve_by_gid(shopify, wa_id, facts.order_gid)` (live re-fetch plus ownership). `None` (not owned or missing) must reveal nothing and open nothing: return `SizeOutcome(copy_for("not_found", language))` (existing key), `handoff=False`.
  2. `lines = live_lines(auth.order)`. If `facts.line is None`: one live line -> use it; several -> `SizeOutcome(copy_for("size_change_ask_which", language).format(items="\n".join(f"{i}. {ln.title} ({ln.variant_title})" ...)))` with no buttons and no handoff; zero lines -> case outcome (`size_change_not_possible`, `handoff=True`). If `facts.line` is given and out of range -> same "ask which" outcome.
  3. `variants = await shopify.get_product_variants(line.product_gid)` (a `None` product gid -> case outcome). Any `ShopifyError` (or `SizeEditError`-free read error) -> case outcome `size_change_failed`, `handoff=True`, logged with the exception type name only.
  4. `prior = await prior_size_edit(ingest, wa_id, gid)`: true when `find_order_actions_by_wa_ids([wa_id, "+" + wa_id.lstrip("+")... ])` (candidate ids `[wa_id, wa_id.lstrip("+")]`, the same raw-id convention `order_actions` writes) contains an entry with `order_gid == gid`, `action == SIZE_CHANGE_ACTION` and `result in {"started", "ok"}`. A store failure counts as `prior=True` (fail closed: no edit when the audit trail cannot be read) and is logged by type name.
  5. `decision = decide_size_change(...)`, `disposition_for(decision.reason)`:
     - `offer` -> `SizeOutcome(text=copy_for("size_change_ask", language).format(order=name, product=line.title, old=decision.old_size, new=decision.target.title-or-size), buttons=((encode_size_payload(gid, line.gid, requested_size), copy_for("size_change_confirm_title", language)), (f"order:size:keep:{gid}", copy_for("size_change_keep_title", language))))`. `new` is the size value of the target (`size_of_variant`), `old` the decision's `old_size`.
     - `too_late` -> `SizeOutcome(copy_for("size_change_too_late", language))` (no handoff).
     - `cancelled` -> `SizeOutcome(copy_for("already_cancelled", language))`.
     - `same_size` -> `SizeOutcome(copy_for("size_change_same", language).format(new=requested))`.
     - `case`: reasons `size_unavailable` and `out_of_stock` -> `size_change_unavailable` (`.format(new=requested)`), every other case reason -> `size_change_not_possible`; both `handoff=True`.
- Spec step "Multi-line orders ask which item first, by number" is the `ask which` branch.

- [ ] **Step 1: Failing tests.** Create `tests/core/test_size_change_flow.py` with fakes (`_FakeShopify` implementing the protocol: `get_order` returns a stored order if gid matches, `get_product_variants` returns a scripted list or raises `ShopifyUnavailable`; use `InMemoryIngestStore` for `ingest`; seed `record_order_action`). Orders built like Task 8's `_order()` (copy those helpers; the order phone is `+919999999999`, `wa_id` `"919999999999"`). Tests (write every body in full):
  - eligible -> `buttons` has exactly two entries, first id equals `encode_size_payload(order_gid, line_gid, "L")` and title `copy_for("size_change_confirm_title","en")`, second id `order:size:keep:<gid>`; text contains order name, product, old size M, new size L; `handoff is False`.
  - the order is re-fetched live: `_FakeShopify.get_calls == [order_gid]`.
  - foreign order (order phone differs) -> text equals `copy_for("not_found","en")`, no buttons, `handoff False`, `get_product_variants` never called.
  - fulfilled order -> `size_change_too_late`, `handoff False`, no buttons.
  - cancelled order -> `already_cancelled` copy.
  - out of stock requested size -> `size_change_unavailable` filled with the size, `handoff True`.
  - unknown size, price differs, product gid None -> case outcomes (`handoff True`).
  - same size -> `size_change_same`, no handoff.
  - prior `size_change_requested` `ok` row for the order -> `size_change_not_possible`, `handoff True`; a prior row with result `error` does NOT block (offer still made).
  - two live lines and `facts.line=None` -> ask-which text with `1.` and `2.` rows, no buttons, no handoff; `facts.line=2` -> offer for the second line (payload carries its line gid); `facts.line=3` -> ask-which.
  - `get_product_variants` raising `ShopifyUnavailable` -> `size_change_failed`, `handoff True`.
  - `ingest.find_order_actions_by_wa_ids` raising -> treated as prior edit (`size_change_not_possible`, `handoff True`).
  - language `hinglish` yields the hinglish copy.
- [ ] **Step 2:** `python -m pytest tests/core/test_size_change_flow.py -q`. Expected: FAIL (`ModuleNotFoundError`).
- [ ] **Step 3: Implement** per the behaviour above. Keep the module free of provider/DB imports other than the Protocol types.
- [ ] **Step 4:** `python -m pytest tests/core/test_size_change_flow.py -q`, `ruff check . && mypy app`, compliance grep. Expected: PASS.
- [ ] **Step 5:** Commit `feat(core): add the pre-dispatch size-change offer step` (files `backend/app/core/size_change_flow.py backend/tests/core/test_size_change_flow.py`).

---

### Task 14: Wire the offer into the conversation (buttons instead of text)

**Files:**
- Modify: `backend/app/core/conversation.py` (`_agent_reply`, `_ReplyPlan`, `_deliver`, imports)
- Test: `backend/tests/core/test_size_change_wiring.py`

**Interfaces:**
- Consumes: `evaluate_size_change`, `SizeOutcome`, `AgentReply.size_change`/`buttons`, intake's `_ReplyPlan` / `_deliver` / `_agent_reply -> AgentReply`.
- Produces: `_ReplyPlan.buttons: tuple[tuple[str, str], ...] | None = None`; `_agent_reply` returns the agent's `AgentReply` with `text`, `handoff`, `buttons` replaced by the `SizeOutcome` whenever the agent returned `size_change` facts (and `size_change` cleared).

- [ ] **Step 1: Failing tests.** Create `tests/core/test_size_change_wiring.py` using the shared `h` fixture. Monkeypatch the container Shopify with a fake exposing `get_order`, `find_order_by_name`, `find_customer_orders_by_phone` (returns the owned unfulfilled order so `resolve_by_phone` finds it), and `get_product_variants`; monkeypatch `conv.send_buttons` (import it into `conversation.py` from `app.channels.whatsapp_sender` alongside `send_text`) to record `(to, body, buttons)`; make `h.replies` return `AgentReply(text="Let me check that size for you.", size_change=SizeChangeFacts(GID, None, "L"))`; set `conv.classify_intent` to return `"exchange"` (the `h` fixture patches it to customer_support; override with `monkeypatch.setattr(conv, "classify_intent", ...)`). Tests:
  - eligible: `run_turn(h.c, event("Size m karnii haii", "wamid.s1"))` -> the recorded button send has body containing the order name, exactly two buttons, `h.sent == []` (no plain text), and the persisted assistant message equals the button body (admin thread shows it).
  - not eligible, out of stock: plain text is the case-opened ack (`copy_for("case_opened","en")`, the existing handoff ack replaces the flow text; see Open items 3), a case is open with category `other`, no buttons, one ops alert.
  - fulfilled order: text is `size_change_too_late`, no case, no buttons.
  - shadow mode (`save_controls(... send_mode="shadow")`): nothing sent (no buttons, no text), no case, but the batch is marked answered and the offer text is persisted (same as any shadow draft).
  - no mutation ever happens: the fake Shopify's `edit_order_variant` / `add_tags` raise `AssertionError` if called.
- [ ] **Step 2:** `python -m pytest tests/core/test_size_change_wiring.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.**
  - `_agent_reply`, immediately after `agent_reply = await _run_agent(context, intent, c)`:

```python
    if agent_reply.size_change is not None:
        outcome = await evaluate_size_change(
            c.shopify, c.ingest, event.wa_id, agent_reply.size_change, controls.default_language
        )
        agent_reply = replace(
            agent_reply, text=outcome.text, handoff=outcome.handoff,
            buttons=outcome.buttons, size_change=None,
        )
```
  (`replace` from `dataclasses`; the later `strip_markdown(agent_reply.text)` stays, and `buttons` rides on the returned `AgentReply`.) Wrap the call so a raised exception degrades to `error_fallback` copy with `handoff=False` (the existing `except Exception` in `_answer_batch` already covers it; do not add a second handler).
  - In `_answer_batch` where the intake plan builds the `_ReplyPlan`, pass `buttons=agent.buttons`; clear it when the handoff `decision.reply_text` replaces the text (`buttons=None` if `decision is not None and decision.reply_text is not None`).
  - In `_deliver`, replace the single `send_text(...)` call with: `if plan.buttons: result = await send_buttons(c.http, wa_cfg, event.wa_id, plan.reply_text, list(plan.buttons)) else: result = await send_text(...)`. Keep wamid recording, health events and the owner-alert logic unchanged. Add `send_buttons` to the `from app.channels.whatsapp_sender import ...` line.
- [ ] **Step 4:** `python -m pytest tests/core tests/agents tests/test_whatsapp_webhook.py -q`, `ruff check . && mypy app`, compliance grep. Expected: PASS, no regressions.
- [ ] **Step 5:** Commit `feat(core): send the size-change Confirm button instead of a text reply` (files `backend/app/core/conversation.py backend/tests/core/test_size_change_wiring.py`).

---

### Task 15: The Confirm / Keep tap handler (the mutation point)

**Files:**
- Modify: `backend/app/core/order_actions.py`
- Test: `backend/tests/core/test_size_tap.py`

**Interfaces:**
- Consumes: Tasks 8, 9, 11, 13 (`decode_size_payload`, `decide_size_change`, `disposition_for`, `live_lines`, `prior_size_edit`, `SIZE_CHANGE_ACTION`, `SIZE_CHANGED_TAG`, `edit_order_variant`, `get_product_variants`, `hand_over_to_team`).
- Produces: payload handling in `_parse_payload` (`order:size:keep:<gid>` -> `("size_keep", gid)`, a valid `order:size:confirm:...` -> `("size_confirm", order_gid)`; everything else unchanged), `_MUTATION_AUDIT_ACTION["size_confirm"] = SIZE_CHANGE_ACTION`, and `_handle_size_confirm`.
- Behaviour of `_handle_size_confirm(c, cfg, event, auth, controls, lang, gid)` (the order in `auth` is the live re-fetch `resolve_by_gid` already did):
  1. Decode the payload again from the event (`decode_size_payload(_payload_of(event))`); a mismatch between its `order_gid` and `gid` -> `error_fallback`, no mutation.
  2. Cancelled -> `already_cancelled` copy, nothing else.
  3. Tag `size-changed` present on the live order -> `size_change_already` copy (an idempotent re-tap; no case, no mutation).
  4. Find the line: `next(ln for ln in live_lines(order) if ln.gid == payload.line_gid)`; not found (already swapped out, quantity 0) -> `size_change_already`.
  5. `variants = await c.shopify.get_product_variants(line.product_gid)`; `prior = await prior_size_edit(...)`; `decision = decide_size_change(order, line, payload.size, variants, prior)`.
     - `too_late` -> `size_change_too_late`; `cancelled` -> `already_cancelled`; `same_size` -> `size_change_already`.
     - `case` dispositions (stock gone, price changed, prior edit, size vanished) -> record `size_change_requested` result `error` with detail `{"reason": "<reason>"}`; `hand_over_to_team`; send `size_change_unavailable` (reasons `size_unavailable`/`out_of_stock`, formatted with the size) or `size_change_failed`. Never claim the edit happened.
  6. Eligible: record `size_change_requested` result `started` BEFORE the mutation; `await c.shopify.edit_order_variant(auth, old_variant_gid=line.variant_gid, new_variant_gid=decision.target.gid, quantity=line.quantity, expected_total=order.total)`; (when `order.total is None` skip the mutation and go to the failure path: the total guard cannot be proven).
  7. On `SizeEditError` or any `ShopifyError`: record result `error` with the secret-free detail (`_shopify_error_detail`, or `{"reason": err.reason}` for `SizeEditError`), `hand_over_to_team`, send `size_change_failed`. The existing outer `except ShopifyError` in `dispatch_button` is NOT relied on for this path (it would skip the hand-over); catch inside the handler and return.
  8. On success: record `size_change_requested` result `ok`; `await _add_tags_best_effort(c, auth, [SIZE_CHANGED_TAG])` (a tag failure only warns, the edit is already committed); do NOT touch the mapping status (not in the spec). Send `size_change_done` formatted with order name, the line title and the new size.
  9. `size_keep`: send `size_change_kept`; no resolve side effects beyond the ownership check already done; nothing is recorded.
- Kill switch, ownership and the never-raises contract come for free from `dispatch_button` (the size actions use the same `resolve_by_gid` gate before `_handle_size_confirm`); do not add a second resolve.

- [ ] **Step 1: Failing tests.** Create `tests/core/test_size_tap.py`. Import the shared fakes: `from tests.core.test_button_dispatch import GID, OWNER, OWNER_E164, FakeShopify, Sends, _button, _container, _order, sends  # noqa: F401`. Extend with a subclass:

```python
class SizeShopify(FakeShopify):
    def __init__(self, order, variants, *, edit_raises=None, **kw):
        super().__init__(order, **kw)
        self.variants = variants
        self.edit_raises = edit_raises
        self.edit_calls: list[dict] = []
        self.variant_reads: list[str] = []

    async def get_product_variants(self, product_gid):
        self.variant_reads.append(product_gid)
        return self.variants

    async def edit_order_variant(self, auth, *, old_variant_gid, new_variant_gid, quantity, expected_total):
        self.edit_calls.append(dict(order=auth.order.gid, old=old_variant_gid, new=new_variant_gid,
                                    quantity=quantity, total=expected_total))
        if self.edit_raises:
            raise self.edit_raises
```
and monkeypatch `order_actions.hand_over_to_team` with a recorder (`handovers: list[str]`) in a fixture. Build the order with `dataclasses.replace(_order(...), line_items=(line,), total=Money("1099.00","INR"), fulfillment_status="UNFULFILLED", payment_gateway_names=("Cash on Delivery",))` using the Task 8 `_line`/`VARIANTS` fixtures (duplicate the small builders in this file). The confirm payload is `encode_size_payload(GID, LINE_GID, "L")`. Tests (full bodies):
  - confirm on an eligible order: exactly one `edit_calls` entry with old/new variant gids, `quantity == 1`, `total == Money("1099.00","INR")`; `add_tags_calls == [(GID, ["size-changed"])]`; `order_actions` rows (read via `c.ingest.find_order_actions_by_wa_ids([OWNER])`) are `started` then `ok` for action `size_change_requested`; reply equals `copy_for("size_change_done","en").format(order_name...)` (use the placeholders `order`, `product`, `new`); `handovers == []`.
  - order live-refetched: `shopify.get_calls == [GID]`.
  - non-owner tapper: refusal `not_found`, `edit_calls == []`, `variant_reads == []` (resolve gate).
  - tag already present (idempotent re-tap): `size_change_already`, `edit_calls == []`, no new audit row.
  - double tap race: `asyncio.gather` of two confirm taps with the same payload; `len(edit_calls) <= 1` (the second tap sees the `started`/`ok` row or the tag).
  - order fulfilled between offer and tap: `size_change_too_late`, no edit, no hand-over, no audit.
  - order cancelled in between: `already_cancelled`, no edit.
  - stock gone (variant qty 0): hand-over recorded once, text `size_change_unavailable`, audit row `error` with detail containing `out_of_stock`, no edit.
  - price changed on the target variant: hand-over, `size_change_failed`... (reason `price_differs` -> `size_change_failed`), audit `error`, no edit.
  - `edit_order_variant` raising `SizeEditError("total_changed")`: hand-over once, `size_change_failed`, audit `error` detail `{"reason": "total_changed"}`, **no** `add_tags`.
  - `edit_order_variant` raising `ShopifyGraphQLError(["Cannot edit"], ("X",))`: hand-over, `size_change_failed`, audit `error` with the structured messages/codes JSON.
  - `edit_order_variant` raising `ShopifyUnavailable`: hand-over, `size_change_failed`, audit `error` with `None` detail.
  - `add_tags` raising after a successful edit: reply is still `size_change_done`, audit row `ok`, no hand-over.
  - order total missing (`total=None`): no edit, hand-over, `size_change_failed`.
  - keep tap (`order:size:keep:<GID>`): `size_change_kept`, no edit, no audit row, no hand-over.
  - malformed confirm payloads (`order:size:confirm:gid://x|gid://y`, payload order gid different from the tap's resolved gid) -> `error_fallback` or the generic safe reply, no edit.
  - shadow mode and allowlist miss: no edit, no reply (existing kill-switch parametrisation pattern from `test_button_dispatch.py`).
  - no secret in logs: use `caplog` at DEBUG over a failing edit and assert the access-token string `"tok"`-bearing config values and any `shpat_` never appear (and that `caplog.text` contains the exception type name only).
- [ ] **Step 2:** `python -m pytest tests/core/test_size_tap.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement** in `order_actions.py`: extend `_parse_payload` (put the two size checks FIRST so the shorter `order:confirm:` / `order:cancel:` prefixes can never shadow them), extend `_MUTATION_AUDIT_ACTION`, add the two dispatch branches in `dispatch_button`, and write `_handle_size_confirm` as specified. Import `decode_size_payload`, `decide_size_change`, `disposition_for`, `live_lines`, `size_of_variant`, `SIZE_CHANGE_ACTION`, `SIZE_CHANGED_TAG` from `app.core.size_change`, `prior_size_edit` from `app.core.size_change_flow`, `hand_over_to_team` from `app.core.case_handover`, `SizeEditError` from `app.shopify.errors`. Update the module docstring's first paragraph to mention the size-change tap.
- [ ] **Step 4:** `python -m pytest tests/core tests/agents tests/test_client_order_edit.py -q`, `ruff check . && mypy app`, compliance grep. Expected: PASS; the pre-existing `test_button_dispatch.py` is unchanged and green.
- [ ] **Step 5:** Commit `feat(core): apply a confirmed size change on the button tap with a fresh re-check` (files `backend/app/core/order_actions.py backend/tests/core/test_size_tap.py`).

---

### Task 16: Replay of the two live chats (regression)

**Files:**
- Create: `backend/tests/core/test_size_change_screenshots.py`

**Interfaces:** consumes the harness only; no app change expected (if a bug is found here, fix it in the owning module under its own TDD cycle and commit separately).

- [ ] **Step 1:** Write two end-to-end tests with the shared `h` fixture, a fake Shopify (owned COD order `tavas6220`, unfulfilled, total 1099 INR, one line Kurta size M, variants M/L/XL with L in stock, XL out of stock), `conv.classify_intent` patched per turn, `conv.send_buttons` recorded:
  1. **Amount chat.** Controls `reveal_fields` include `amount` (`save_controls(... reveal_fields=[... "amount"])`); intent `order_tracking`; the REAL `order_tracking` agent with a fake provider that echoes the "Order total" line it was given (provider callable returns `{"reply": <the system prompt line starting with "  - Order total">, "handoff": false}`); assert the sent text contains `₹1099` and `amount to pay on delivery`. A second turn with `amount` NOT enabled: the provider prompt contains no `1099` and no "Order total".
  2. **Size chat ("Size m karnii haii").** Intent `exchange`; scripted `AgentReply` with `SizeChangeFacts(GID, None, "L")`; assert a Confirm/Keep button message was sent (not text). Then dispatch the Confirm tap through `dispatch_button` (build a container exposing `config`, `http`, `shopify`, `ingest`, `conversations`, `cases` from `h.c` with the same fake Shopify); assert one edit with the L variant, the `size-changed` tag, a `size_change_requested` `ok` audit row, and the `size_change_done` reply. A third step re-sends the same Confirm tap: no second edit, reply `size_change_already`.
  3. **Out of stock** variant of chat 2 (`XL`): a case is open, one owner alert, the customer message is the case-opened ack, no button.
- [ ] **Step 2:** `python -m pytest tests/core/test_size_change_screenshots.py -q`. Expected: PASS (all behaviour already built). If anything fails, fix at the owning layer, then re-run.
- [ ] **Step 3:** Commit `test(core): replay the two flagged chats for amount and size change` (file `backend/tests/core/test_size_change_screenshots.py`).

---

### Task 17: Verification and doc-updater

**Files:** `docs/memory/component_registry.md`, `docs/memory/api_registry.md`, `docs/FR/_pipeline_status.md`, `docs/memory/error_learnings.md` (only if something non-obvious was found), the spec (deviation notes).

- [ ] **Step 1:** Invoke `superpowers:verification-before-completion`. From `backend/` run and record the output of: `python -m pytest -q`, `ruff check .`, `mypy app`, and the compliance grep over every new/modified `app/` file (must be empty). Also grep that no LLM-reachable path mutates: `grep -n "edit_order_variant\|add_tags" app/agents/*.py app/core/size_change_flow.py app/core/conversation.py` must return nothing (the only caller of `edit_order_variant` is `core/order_actions.py`).
- [ ] **Step 2:** Run the `doc-updater` agent: register `core/size_change.py`, `core/size_change_flow.py`, `core/case_handover.py`, `ShopifyClient.get_product_variants` / `edit_order_variant`, the new copy keys, the `order:size:*` button payloads, the `size_change_requested` audit label and `size-changed` tag, the `amount` reveal option; update `_pipeline_status.md` (current task, pending OWNER GATES: Task 4, Task 18); fold the deviations below into the spec.
- [ ] **Step 3:** Commit docs only: `docs: register size change and amount disclosure` (trailer as above).

---

### Task 18: OWNER GATE - live drill on a disposable order, then push and deploy

NOT executed by the developer. Nothing in the preceding tasks touched production data.

- [ ] **Step 1 (owner):** Create a disposable real order on the Thetavas store (one cheap in-stock product, COD, delivery to the owner's own number), leave it UNFULFILLED. Note its name.
- [ ] **Step 2 (owner, before any push):** With the local app pointed at the store (or with the Shopify MCP `graphql_mutation` tool on that single order) exercise `orderEditBegin` -> `orderEditAddVariant` -> `orderEditSetQuantity(quantity: 0, restock: true)` -> `orderEditCommit(notifyCustomer: false)` once. Verify in the Shopify admin: the line swapped, the order total unchanged, the old size's inventory went back up by one and the new size's went down by one, no customer email was sent, and `tagsAdd size-changed` shows. Record each observation in `docs/phase0-verification-results.md`. If any step behaves differently from Task 5's record, STOP and send the plan back for amendment.
- [ ] **Step 3 (owner approval):** Push only on explicit approval (rule 7). No schema or migration is involved; deploy is the normal Vercel auto-deploy from `main`.
- [ ] **Step 4 (owner, after deploy, from an allowlisted number that owns a second disposable order):** (a) "Size m karnii haii" -> button message arrives; tap Keep -> "stays as it is", nothing changes in Shopify. (b) Ask again, tap Confirm -> new size on the order, tag `size-changed`, one `size_change_requested` `ok` audit row visible in the admin chat view, the warehouse sees the tag. (c) Ask for a third size on the same order -> the bot opens a case (second edit refused). (d) Ask for an out-of-stock size on a fresh order -> case opened straight away, owner alert received. (e) Fulfil a test order, ask for a size change -> the post-delivery exchange explanation, no case. Log each result in `docs/FR/_pipeline_status.md`.
- [ ] **Step 5 (owner):** Confirm the admin `amount` tick from Task 4 is still set; if Task 4 was already done earlier this step is a no-op.

---

## Deviations from the spec and open items (owner to confirm; none block Tasks 1-8)

1. **Amount format.** The spec example says "Order total: ₹1099.00"; the existing `_format_money` strips a trailing ".00" ("₹1099") and is reused to stay consistent with the item price lines. Say so if you want the decimals kept.
2. **COD helper choice.** The amount line is gated on `is_cod()` (gateway name or the `cod` tag) AND the financial status not being paid/refunded. `is_cod()` is the display-only helper (the tag arm is app-writable); for a pure display line this is acceptable, unlike cancel which uses `is_cod_by_gateway()`. Confirm that a stray `cod` tag on a prepaid unpaid order showing "amount to pay on delivery" is acceptable, or switch the helper to `is_cod_by_gateway()`.
3. **Customer sees the generic case-opened acknowledgement, not a size-specific sentence, when the offer step opens a case.** In `_answer_batch` the handoff ack (`case_opened`) replaces the reply text, so out-of-stock / not-possible outcomes shown by the flow (`size_change_unavailable`, `size_change_not_possible`) are replaced by the standard 48-hour ack. In the tap path (Task 15) the specific text IS sent because the handler sends it itself. Option if wanted: send flow text first and the ack second (an extra message). Recommended: keep as is for v1 (one message, the ack already promises 48 hours); say if you want the reason shown.
4. **Size matching is exact (case-insensitive).** "XL" matches "XL"; "extra large", "2XL" versus "XXL", numeric sizes ("32" vs "32 inch") are not aliased and fall to `size_unavailable` -> a case. Alias table deferred (YAGNI) until the first real miss; Task 5's catalog observations decide whether it is needed on day one.
5. **Size option identification.** Name match against `Size / Sizes / साइज़ / साइज / સાઇઝ`, else a product with exactly one option is read as the size. A product with several options and none named size goes to a case (`no_size_option`). Task 5 records the real option names on the store.
6. **"Has stock" is conservative.** Tracked variants need `inventoryQuantity > 0`; a variant that oversells (policy CONTINUE) at 0 is treated as out of stock; untracked variants use `availableForSale`. Multi-location stock is read from the aggregate `inventoryQuantity` only.
7. **"Same price" uses the line's `originalUnitPriceSet` (pre-discount) against the variant's current `price`, plus a hard guard that the calculated order total must equal the original total before commit.** A discounted line, or a product repriced since the order, therefore fails safe to a case. Currency is compared on the total (shop currency); variant `price` carries no currency, so it is assumed to be the shop currency.
8. **Partial fulfilment, on hold, scheduled and any other non-unfulfilled state are treated as dispatched** (`too_late` message, no case), mirroring the cancel flow's conservative set. A partially fulfilled order therefore points to the exchange policy even though part of it has not shipped.
9. **Quantity.** A line with quantity above one is swapped as a whole (new variant added with the same quantity). Splitting a multi-quantity line across two sizes is out of scope and goes to the team if the customer asks.
10. **One edit per order** is enforced three ways (live `size-changed` tag, `order_actions` `started`/`ok` row, and the old line no longer having quantity). A crash between `started` and the result leaves a `started` row that blocks further automatic edits on that order and routes the customer to the team; this is deliberate (fail closed).
11. **`order_actions.result` vocabulary.** The spec says "result"; this plan uses `started`, `ok`, `error` for the `size_change_requested` action. No schema change; existing readers (`cancel_source`, admin chat view) ignore unknown actions, but confirm the admin chat view renders an unknown action label acceptably (check once in the Task 18 drill).
12. **Tag is a constant (`size-changed`), not an admin-editable tag list**, unlike confirm/cancel tags (YAGNI; spec fixes the tag name).
13. **Language of the tap-time replies** follows the order's `customer_locale` (existing cancel-tap behaviour), while the offer message follows `controls.default_language` (existing engine behaviour); a customer whose Shopify locale differs from the admin default can see the two in different languages. Existing behaviour, not changed here.
14. **Sequencing risk.** `_agent_reply`'s return type, `_ReplyPlan`/`_deliver` and `AgentReply.complaint_kind` come from the intake plan (Tasks 8, 9). If the intake plan's final shape differs from what Task 0 greps, Task 14 is the only task that needs re-planning (Tasks 6-13 and 15 are independent of the intake shape).
