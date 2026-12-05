# Policy FAQ Content Gap Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Close the two genuine gaps between the store's 6 policy documents and the bot's current knowledge — a courier-delay disclaimer and the full data-sharing scope — by adding two FAQ entries and extending one existing sentence, so the bot can answer these questions instead of falling back to "not certain, email us."

**Architecture:** Content-only change to two existing, already-wired-in JSON seed files (`backend/app/knowledge/seeds/faq.json`, `backend/app/knowledge/seeds/business.json`). No new knowledge kind, no loader/admin-panel/router changes — both files already flow into `app/agents/policy.py`'s system prompt via `{faq}`/`{business}`.

**Tech Stack:** Python 3.12, pytest (async), JSON seed files.

## Global Constraints

- Content style: condensed, customer-friendly wording — not verbatim legal/policy-document language (owner decision, 2026-08-21).
- Do not add a "wrong shipping address" FAQ entry, and do not add the Terms & Conditions' internal-enforcement clauses ("fraudulent claims may be rejected," "reserves the right to refuse service") — both explicitly out of scope per the approved design (`docs/superpowers/specs/2026-08-21-policy-faq-content-gap-design.md`).
- No new knowledge kind, no changes to `app/knowledge/loader.py`, `app/admin/router.py`, `app/admin/knowledge_models.py`, or any admin-panel static file — both `faq` and `business` are already fully admin-editable and already injected into the prompt.
- Full type hints / ruff / mypy clean is not applicable here (JSON content + test-only Python changes), but the standard compliance grep for secrets still applies to any file touched.

---

### Task 1: Add courier-delay and data-sharing FAQ entries

**Files:**
- Modify: `backend/app/knowledge/seeds/faq.json`
- Test: `backend/tests/knowledge/test_loader.py`

**Interfaces:**
- Consumes: nothing new — `faq.json` is a flat JSON list of `{"q": str, "a": str}` objects, already loaded by `KnowledgeLoader.get("faq")` / `assemble_all()` (`backend/app/knowledge/loader.py`) with no schema change.
- Produces: two new entries in the list that `app/agents/policy.py` injects verbatim into its system prompt as `{faq}`. Later tasks don't depend on this task's output (Task 2 is independent).

- [ ] **Step 1: Write the failing test**

Add this test to `backend/tests/knowledge/test_loader.py` (append after the existing `test_cod_faq_reflects_pin_code_restriction`, same file, same `json`/`SEEDS_DIR` imports already present at the top):

```python
def test_faq_covers_courier_delay_and_data_sharing() -> None:
    """New knowledge-gap entries requested 2026-08-21: courier delay disclaimer (from Terms &
    Conditions) and data-sharing scope (from Privacy Policy) were missing from the FAQ the bot
    answers policy questions from. Guards both entries exist with the right substance."""
    faq = json.loads((SEEDS_DIR / "faq.json").read_text(encoding="utf-8"))

    delay_entries = [item for item in faq if "delay" in item["q"].lower()]
    assert delay_entries, "expected a delivery-delay FAQ entry"
    delay_answer = delay_entries[0]["a"].lower()
    assert "courier" in delay_answer
    assert "weather" in delay_answer
    assert "strikes" in delay_answer

    sharing_entries = [item for item in faq if "share" in item["q"].lower()]
    assert sharing_entries, "expected a data-sharing FAQ entry"
    sharing_answer = sharing_entries[0]["a"].lower()
    assert "payment gateway" in sharing_answer
    assert "courier partner" in sharing_answer
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd backend && python -m pytest tests/knowledge/test_loader.py::test_faq_covers_courier_delay_and_data_sharing -v`
Expected: FAIL — `delay_entries` (and/or `sharing_entries`) is empty, `AssertionError: expected a delivery-delay FAQ entry`.

- [ ] **Step 3: Add the two entries to the seed file**

Replace the full contents of `backend/app/knowledge/seeds/faq.json` with (adds two entries at the end, entries 1-8 unchanged):

```json
[
  {"q": "How long does delivery take?", "a": "Orders are dispatched within 1-3 business days. Estimated delivery is 4-7 business days depending on your PIN code and courier availability."},
  {"q": "Do you offer Cash on Delivery?", "a": "Cash on Delivery (COD) is available in most areas, but only for eligible PIN codes. You will see whether COD is available for your address at checkout."},
  {"q": "Can I cancel my order?", "a": "Orders can be cancelled only before dispatch. Once an order has been dispatched, it cannot be cancelled."},
  {"q": "Can I return a product?", "a": "We do not accept returns once a product has been delivered. The only exceptions are damaged, defective, or incorrect products -- notify us within 24 hours of delivery with a continuous unedited unboxing video and clear photographs showing the issue. Requests submitted after 24 hours or without this proof may be declined."},
  {"q": "Can I exchange a product for a different size?", "a": "Size exchange is allowed within 48 hours of delivery. The product must be unwashed and free from perfume, deodorant, makeup stains, dirt, or any signs of use. Exchange is subject to stock availability, and exchange shipping charges are paid by the customer."},
  {"q": "What if my product is damaged, defective, or incorrect?", "a": "After verification, we provide a replacement subject to stock availability. If a replacement is unavailable, a full refund is issued."},
  {"q": "How do refunds work?", "a": "Refunds are issued only when an approved damaged, defective, or incorrect product cannot be replaced. Refunds are processed to your original payment method within 3-5 business days after approval; bank processing times may vary."},
  {"q": "Do you sell products in this chat?", "a": "I can help you find products and check availability, but all orders are placed on our website."},
  {"q": "Why is my order delayed or taking longer than expected?", "a": "Delivery can sometimes be affected by courier delays, weather, festivals, strikes, or government restrictions beyond our control. If your order is significantly past the estimated delivery window, message us with your order number and we'll look into it."},
  {"q": "Do you share my personal information with anyone?", "a": "We never sell your personal information. We only share what's necessary with trusted payment gateways, courier partners, and service providers to process and deliver your order, or where required by law."}
]
```

- [ ] **Step 4: Run test to verify it passes**

Run: `cd backend && python -m pytest tests/knowledge/test_loader.py::test_faq_covers_courier_delay_and_data_sharing -v`
Expected: PASS

Also run the full existing file to confirm nothing else broke:
Run: `cd backend && python -m pytest tests/knowledge/test_loader.py -v`
Expected: all PASS (including `test_all_seed_files_parse`, which confirms the JSON is still valid, and `test_cod_faq_reflects_pin_code_restriction`, which must still pass unchanged).

- [ ] **Step 5: Compliance grep**

Run: `grep -nE "sk-[A-Za-z0-9]{20,}|AIza[0-9A-Za-z_-]{30,}|shpat_[A-Za-z0-9]{16,}|shpss_[A-Za-z0-9]{16,}|EAA[A-Za-z0-9]{40,}|api[_-]?key\s*=\s*['\"][^'\"]+" backend/app/knowledge/seeds/faq.json backend/tests/knowledge/test_loader.py`
Expected: no output (empty match).

- [ ] **Step 6: Commit**

```bash
git add backend/app/knowledge/seeds/faq.json backend/tests/knowledge/test_loader.py
git commit -m "feat(knowledge): add courier-delay and data-sharing FAQ entries"
```

---

### Task 2: Extend business.json's data-sharing note

**Files:**
- Modify: `backend/app/knowledge/seeds/business.json`
- Test: `backend/tests/knowledge/test_loader.py`

**Interfaces:**
- Consumes: nothing new — `business.json` is a flat JSON object with a `policy_notes: str` field, already loaded by `KnowledgeLoader.get("business")` / `assemble_all()` with no schema change.
- Produces: an extended `policy_notes` string that `app/agents/policy.py` injects verbatim into its system prompt as `{business}`. Independent of Task 1.

- [ ] **Step 1: Write the failing test**

Add this test to `backend/tests/knowledge/test_loader.py` (append after the Task 1 test):

```python
def test_business_policy_notes_covers_data_sharing_partners() -> None:
    """Privacy Policy allows sharing personal information with payment gateways, couriers, and
    service providers as necessary; the seed's policy_notes previously only said data is 'used
    to process orders, provide support, and send order updates' without mentioning partner
    sharing. Guards the completed clause (requested 2026-08-21)."""
    business = json.loads((SEEDS_DIR / "business.json").read_text(encoding="utf-8"))
    notes = business["policy_notes"].lower()
    assert "payment gateway" in notes
    assert "courier partner" in notes
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd backend && python -m pytest tests/knowledge/test_loader.py::test_business_policy_notes_covers_data_sharing_partners -v`
Expected: FAIL — `AssertionError: assert 'payment gateway' in notes` (the current `policy_notes` string does not contain this phrase).

- [ ] **Step 3: Extend the seed file**

Replace the full contents of `backend/app/knowledge/seeds/business.json` with (only `policy_notes` changes — one sentence appended; every other field unchanged):

```json
{
  "store_name": "Thetavas",
  "website": "https://thetavas.myshopify.com",
  "instagram": "",
  "support_phone": "",
  "support_email": "",
  "support_hours": "",
  "note": "Support contact details are filled in by the store team from the admin panel.",
  "policy_notes": "Slight colour variation due to lighting, photography, or screen settings is not a defect. Minor variation in print placement, handwork, embroidery, stitching, or fabric texture is normal, not a manufacturing defect. All exchange/refund requests are subject to quality inspection. We do not sell your personal information; it is used only to process orders, provide support, and send order updates. Personal information may also be shared with trusted payment gateways, courier partners, and service providers as necessary to fulfil an order or comply with legal requirements.",
  "extra": {}
}
```

- [ ] **Step 4: Run test to verify it passes**

Run: `cd backend && python -m pytest tests/knowledge/test_loader.py::test_business_policy_notes_covers_data_sharing_partners -v`
Expected: PASS

Also run the full file plus the policy agent's own tests, since `business.json` feeds `app/agents/policy.py`'s prompt directly:
Run: `cd backend && python -m pytest tests/knowledge/test_loader.py tests/agents/test_policy.py -v`
Expected: all PASS.

- [ ] **Step 5: Compliance grep**

Run: `grep -nE "sk-[A-Za-z0-9]{20,}|AIza[0-9A-Za-z_-]{30,}|shpat_[A-Za-z0-9]{16,}|shpss_[A-Za-z0-9]{16,}|EAA[A-Za-z0-9]{40,}|api[_-]?key\s*=\s*['\"][^'\"]+" backend/app/knowledge/seeds/business.json backend/tests/knowledge/test_loader.py`
Expected: no output (empty match).

- [ ] **Step 6: Commit**

```bash
git add backend/app/knowledge/seeds/business.json backend/tests/knowledge/test_loader.py
git commit -m "feat(knowledge): extend business policy notes with data-sharing scope"
```

---

### Task 3: Full-suite validation and doc registry update

**Files:**
- Read only: `backend/app/knowledge/seeds/faq.json`, `backend/app/knowledge/seeds/business.json`
- Modify: `docs/memory/component_registry.md`, `docs/FR/_pipeline_status.md`

**Interfaces:**
- Consumes: the completed Task 1 + Task 2 changes (both already committed).
- Produces: nothing new consumed by other tasks — this is the final validation + documentation gate.

- [ ] **Step 1: Run the full backend test suite**

Run: `cd backend && python -m pytest -v`
Expected: all tests PASS (no regressions from either content change — this exercises every consumer of `faq.json`/`business.json`, including `app/agents/policy.py`'s tests and `app/knowledge/loader.py`'s `assemble_all`/`get` tests).

- [ ] **Step 2: Update `docs/memory/component_registry.md`**

Find the existing `KnowledgeLoader + Thetavas seeds` entry (the same one updated during today's COD FAQ correction) and append a note recording this addition: the two new FAQ entries (courier delay, data sharing) and the extended `business.json` `policy_notes` clause, dated 2026-08-21, referencing `docs/superpowers/specs/2026-08-21-policy-faq-content-gap-design.md` as the source design.

- [ ] **Step 3: Update `docs/FR/_pipeline_status.md`**

Add a row (or extend the existing Policy/FAQ row from today) noting the courier-delay and data-sharing FAQ additions are DONE, referencing the same design spec.

- [ ] **Step 4: Commit**

```bash
git add docs/memory/component_registry.md docs/FR/_pipeline_status.md
git commit -m "docs: register policy FAQ content gap closure in registries"
```

---

## Self-Review Notes

- **Spec coverage:** both content changes from the design (courier-delay FAQ entry, data-sharing FAQ entry, `policy_notes` extension) are covered — Task 1 (FAQ entries), Task 2 (`policy_notes`). The explicit exclusions (wrong-address entry, internal-enforcement clauses) are called out in Global Constraints so no task accidentally adds them.
- **Placeholder scan:** none — every step has literal file contents, exact test code, and exact commands.
- **Type consistency:** N/A (JSON content + test-only changes, no new functions/types introduced).
- **Scope:** single subsystem (knowledge seed content), no decomposition needed beyond the two independent file changes plus a validation/docs task.
