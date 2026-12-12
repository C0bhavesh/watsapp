# Order amount disclosure and pre-dispatch size change — Design

Date: 2026-12-10. Owner-directed (Bhavesh, sole decision-maker; no client gate). Source: two live chats the owner flagged (order tavas6220).

## Problem

1. A COD customer asked "Kitna payment karna hai cod mai" (how much must I pay). The bot said the amount appears at checkout. The order total (1099 INR) is stored and shown in the admin panel, but no agent reads it: `_order_line` in `agents/order_tracking.py` never renders `order.total`, and the `reveal_fields` control (`admin/controls.py`) cannot express an amount (allowed values: order_number, email, status, items, tracking; max 5). The question was probably routed to the `policy` agent, which receives no order data (`core/conversation.py` resolves orders only for `order_tracking` and `exchange`).
2. The same customer asked "Size m karnii haii" on an order that had not shipped. `check_exchange_eligibility` returns "this order has not been delivered yet" for any order with no `delivered_at`, and the exchange prompt forbids offering anything for an ineligible order. There is no pre-dispatch path and no code that can edit an order line. The customer then tapped Cancel Order and the order was cancelled: a lost sale.

## Decisions (owner, 2026-12-10)

1. Amount: add an `amount` disclosure option to the admin reveal-fields list. When enabled the bot states the order total (for a COD order, as the amount to pay on delivery). Payment and amount questions about the customer's own order route to `order_tracking`.
2. Size change: build the automated edit with a Confirm button. Scope is size only: another size of the SAME product at the SAME price. Anything else (different product, price difference, quantity change) goes to the team as a case.
3. Out of stock or no matching variant: open a case for the team straight away; the bot does not list alternatives.
4. Timing: allowed while Shopify shows the order unfulfilled and not cancelled. The edit adds a tag so the warehouse can see it.

## 1. Amount disclosure

- `REVEAL_ALLOWED` gains `amount`; `DEFAULT_REVEAL_FIELDS` and the `max_length` cap are updated to match; the admin UI checkbox list gains the option.
- `order_tracking._order_line` renders the total only when `amount` is enabled: "Order total: ₹1099.00" and, when the payment method is COD and the order is unpaid, "amount to pay on delivery". Currency from the order's own `Money` value.
- The production setting is stored as five values; after deploy the owner ticks `amount` in the admin panel (the default does not overwrite the stored value). OWNER GATE.
- Router prompt: an order-specific payment or amount question ("how much do I pay", "my COD amount") goes to `order_tracking`; general COD policy stays with `policy`.
- Disclosure stays behind the existing ownership check (the sender's phone must match the order).

## 2. Pre-dispatch size change

### 2.1 Flow
1. The customer asks for a different size on an order they own. The exchange agent reports FACTS only (which line if several, the requested size) through the existing agent JSON; the LLM never decides eligibility and never mutates.
2. Deterministic eligibility, on a fresh order re-fetched from Shopify: owned by the sender, not cancelled, `fulfillment_status` unfulfilled, no earlier size change on this order (one edit per order, from `order_actions`), the product has a variant for the requested size, that variant has stock, and its price equals the current line's price. Multi-line orders ask which item first, by number (fixed copy).
3. If eligible, the bot sends a button message: "Change <order> <product> from <old size> to <new size>? Confirm change / Keep as it is", fixed copy in en/hi/hinglish/gu.
4. Only the Confirm tap mutates (`orderEditBegin`, add the new variant, set the old line quantity to 0 with restock, `orderEditCommit` without notifying the customer, then `tagsAdd` `size-changed`). Before committing, the order is re-fetched again and re-checked (fulfilled in the meantime, cancelled, stock gone, price changed). The action is recorded in `order_actions` (`size_change_requested`, result, source wamid) and is idempotent per tap.
5. Success: the bot confirms the new size. Any failure or a failed re-check: the bot says it could not make the change automatically, opens a case for the team (existing `apply_complaint` path, category `other`) and never claims the edit happened.
6. Keep as it is: nothing changes.
7. Not eligible for a reason other than stock (already fulfilled, price differs, second edit, different product): the bot explains briefly and opens a case, except an order already fulfilled, where it points to the existing post-delivery exchange policy.
8. Out of stock or no such variant: open a case straight away.

### 2.2 Components (isolated)
- `core/size_change.py`: pure eligibility and variant matching (`decide_size_change`), table-driven tests.
- `shopify/client.py`: order-edit mutations behind a small adapter (`edit_order_variant`), typed errors, explicit timeout.
- `core/order_actions.py`: new action kind and the confirm-tap handler, following the existing cancel-tap pattern.
- `agents/exchange.py`: facts only (line and requested size); pre-dispatch branch hands to the flow above.
- Fixed copy keys in four languages.
- No schema change: `order_actions` already records actions by kind.

### 2.3 Safety (unchanged rules)
- The LLM never triggers a mutation; the Confirm tap does, after a fresh re-fetch.
- Ownership check before anything is revealed or edited.
- Shadow and allowlist modes: no button is sent and no edit happens when sends are off.
- The Shopify app already has `write_order_edits` (Phase 0 verification, docs/phase0-verification-results.md).
- No secret is logged; logs carry ids and exception type names only.

## Build order
1. Amount disclosure (small, no schema, ships alone).
2. Size change.

## Out of scope
Price-difference sizes, prepaid refunds or extra payment, quantity changes, a different product, address change, an edit window in hours.

## Open points for the plan
- Verify the order-edit mutation names and input shapes on Admin API 2026-07 (add variant, set quantity, commit) against the Shopify docs, then once on a TEST order before production (OWNER GATE: needs a disposable real order).
- How to compare "same price" robustly (money amount and currency) and how to read variant stock (inventory quantity and tracking policy).
- How to identify the "size" option on a product (option name variants such as Size / साइज़).
- Whether the order mirror holds enough to answer eligibility, or a live fetch is required (the spec requires a live fetch before the button and before commit).

## Deviations as built (Part B Tasks 11-17, 2026-12-12)
- **No stock check** — the catalog does not track stock in Shopify; the only availability gate is `availableForSale` (owner decision 2026-12-12). `out_of_stock` was dropped from the reasons.
- **Identify by unique Shopify gids** — the Confirm button payload carries 4 gids (order, line, old variant, new variant), no size; the tap derives the requested size from the target variant and re-runs `decide_size_change`, aborting unless the line still holds the old variant gid and the resolved target still equals the payload's new variant gid.
- **Target match** — the target keeps every option except Size (colour fixed, casefold+strip compare); XXL/2XL etc. normalised via `normalize_size`. The offer text folds the colour into `{product}` ("Kurta (Black)").
- **SAFETY switch `AdminControls.size_change` (off by default)** — not in the original plan. While off the exchange agent behaves exactly as before (no offer/button/edit/audit row) and the Confirm tap refuses to mutate. Re-checked at tap time. The owner ticks it only after the Task 18 live drill.
- **Offer-step case vs tap-time failure copy** — a case opened by the OFFER step shows the generic `case_opened` ack (the conversation's handoff ack replaces the flow text, one message); a failure at the TAP shows the specific `size_change_*` copy (the tap handler sends it itself).
- **Not run against real Shopify** — `edit_order_variant` is exercised only against mocked transports/fakes; the Task 18 owner drill is the first live mutation.
