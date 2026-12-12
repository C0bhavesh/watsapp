# Phase 0 — Live API Verification Results (2026-07-28)

> Run against the live store `thetavas.myshopify.com` on API version **2026-07**, using the
> client-credentials app. Read-only queries + schema-validation mutations on a NON-EXISTENT
> order id (nothing on the store was modified; no real order was tagged or cancelled).
> Customer personal data is masked in this doc. Credentials live only in the session
> scratchpad — never in this repo.

## Results

| # | Test | Result |
|---|---|---|
| 1 | Token grant (client credentials) | ✅ `shpat_…` issued, `expires_in 86399` (24h) — matches design. |
| 2 | `shop` + `currentAppInstallation.accessScopes` (2026-07) | ✅ Works. Store INR. Scopes: `read_orders`, `write_orders`, `read_all_orders`, `write_order_edits`, `read_returns` + many more (products, inventory, discounts…). ❌ **`read_customers`/`write_customers` NOT granted.** |
| 3 | Latest order full read (protected fields) | ✅ Order-level PII **returned**: `email`, `phone` (+91, already E.164), `shippingAddress` (incl. phone), `billingAddress.phone` → **protected-customer-data access effectively ON at order level**. ❌ `customer { … }` sub-object = ACCESS_DENIED (needs `read_customers`). |
| 4 | Order search `name:tavas3733` | ✅ Works, returns the exact order. Note: order names carry **no `#` prefix** (Shopflo/store format `tavasNNNN`). |
| 5 | Customer search by phone | ❌ ACCESS_DENIED — blocked by the missing `read_customers` scope. The fallback resolution path (phone→customer→orders) is unavailable until the scope is added. |
| 6 | `webhookSubscriptions` list | ✅ Empty — clean slate for this app (other apps' subscriptions are invisible by design). |
| 7 | `tagsAdd` schema+permission validation (bogus id) | ✅ Reached business logic: `userErrors: "Order does not exist"` → mutation callable, `write_orders` sufficient. |
| 8 | `orderCancel` schema+permission validation (bogus id) | ✅ Same: `orderCancelUserErrors: "Order does not exist"` → callable on 2026-07 with `(orderId, reason, restock)`. |
| 9 | Old version `2025-07` check | ⚠️ Confirmed dead: Shopify silently serves it as **2025-10** (`x-shopify-api-version: 2025-10` + deprecation-warning header). Validates the decision to pin **2026-07** explicitly. |

## The real order shape (Shopflo) — field mapping for the webhook handler

From the latest live order (`gid://shopify/Order/12187547894128`, `tavas3733`, masked):

```
sourceName:            "Created by Shopflo"        ← Shopflo confirmed as order creator
tags:                  ["COD", "COD pending", "HIGH_RISK", "Shopflo"]
paymentGatewayNames:   ["Cash on Delivery (COD)"]  ← primary COD marker
displayFinancialStatus PENDING (COD unpaid) · displayFulfillmentStatus UNFULFILLED
email:                 b•••a@gmail.com             ← present at ORDER level
phone:                 +9196•••••413               ← present at ORDER level, E.164 with +91
shippingAddress:       name / phone (+91…) / address1 / city / province / zip / country — all present
customAttributes:      Shopflo session ids, utm_* attribution, customer_type=NEW,
                       gateway="Cash on Delivery (COD)" (duplicate COD marker)
```

**Implications locked into the design:**
1. **COD detection** = `paymentGatewayNames` contains "Cash on Delivery" (customAttribute `gateway` as secondary).
2. **Phone extraction** = `order.phone` → fallback `shippingAddress.phone` → `billingAddress.phone`; already E.164 (+91) — normalization is nearly free.
3. **Ownership check works without `read_customers`** — compare the WhatsApp sender's number to the order-level phones.
4. **`tags: ["COD pending", …]` is strong evidence the current confirm/cancel tool is Shopflo's COD-confirmation flow** (it stamps `Shopflo` + `COD pending` at creation). Presumably flips on confirm/cancel — verify on an older confirmed order + still ask client Q7.
5. Order numbers have no `#` prefix — Q&A flow should accept `tavas3733`, `3733`, and `#…` variants and normalize.

## Actions arising

| Action | Owner | Status |
|---|---|---|
| Add `read_customers` scope to the app config + re-grant (enables fallback path + customer object) | us + client's Dev Dashboard access | OPEN |
| App-org ownership (Phase 0 item b) | — | ✅ **CLOSED by behavior**: Shopify only issues client-credentials tokens to own-org apps; the grant succeeds. |
| Protected-data toggle (item c) | — | ✅ order-level verified (item 3). Re-verify `customer` object after scope add. |
| 2026-07 re-test (item d) | — | ✅ DONE (tests 2–8). |
| Real order JSON inspected (item e) | — | ✅ DONE (shape above). |
| Rotate the client secret once creds move into Fernet-encrypted `app_config` (it was shared in plaintext during setup) | owner | RECOMMENDED |

## Order edit mutations (Admin API 2026-07), verified 2026-12-12

Read-only verification for the size-change feature (`docs/superpowers/plans/2026-12-10-order-amount-and-size-edit.md`, Task 5). **The mutations were NOT exercised on a live order; see the Task 18 owner drill.** Schema looked up with the Shopify MCP `graphql_schema` tool against the connected store `thetavas` (thetavas.com, INR, IST); one read-only `graphql_query` against the product catalog.

### Mutation signatures (all four match the plan)

| Mutation | Arguments | Returns |
|---|---|---|
| `orderEditBegin` | `id: ID!` (the ORDER gid) | `calculatedOrder`, `orderEditSession`, `userErrors` |
| `orderEditAddVariant` | `id: ID!` (calculated order or edit-session id), `variantId: ID!`, `quantity: Int!` (positive), `allowDuplicates: Boolean`, `locationId: ID` | `calculatedLineItem`, `calculatedOrder`, `orderEditSession`, `userErrors` |
| `orderEditSetQuantity` | `id: ID!` (calculated order), `lineItemId: ID!` (the CALCULATED line item id, not the order's LineItem gid), `quantity: Int!` (not negative), `restock: Boolean` | `calculatedLineItem`, `calculatedOrder`, `orderEditSession`, `userErrors` |
| `orderEditCommit` | `id: ID!`, `notifyCustomer: Boolean`, `staffNote: String` | `order`, `successMessages`, `userErrors` |

Only unfulfilled line items can be edited. `CalculatedOrder` has `id`, `lineItems`, `addedLineItems`, `totalPriceSet`, `totalOutstandingSet`, `subtotalPriceSet`, `originalOrder`. `CalculatedLineItem` has `id`, `quantity`, `variant`, `originalUnitPriceSet`, `discountedUnitPriceSet`, `editableQuantity`, `restockable`, `title`, `variantTitle`.

### Variant read shape (parses against 2026-07)

`product(id) { options { name } variants(first: 100) { pageInfo { hasNextPage } nodes { id title price availableForSale inventoryQuantity inventoryPolicy inventoryItem { tracked } selectedOptions { name value } } } }`

### Catalog observations (41 active products, 2026-12-12)

- Option names are English only: `Color` + `Size` on almost every product; a few products have a single option `Title` with one variant (no sizes). No non-English option names found.
- Size values seen: `S`, `M`, `L`, `XL`, `2XL`. Customers will say `XXL`; the plan needs a size alias normaliser.
- Products have Color x Size variants (e.g. 15 variants: Black / Red / White x S, M, L, XL, 2XL). Variant matching must keep the colour fixed and change only the size.
- **Stock is not tracked in Shopify.** Every variant sampled has `inventoryItem.tracked = false`, `inventoryPolicy = DENY`, `availableForSale = true`, and `inventoryQuantity` of 0 or negative (-3, -2, 0). A stock check from Shopify data is impossible. Owner decision 2026-12-12: no stock check; a stock-out is handled by the team afterwards.
- Variant `price` carries no currency (shop currency INR assumed).

### Plan amendments

The owner decisions above are recorded as "Amendments (2026-12-12)" at the top of the plan and override the original Tasks 7-9.
