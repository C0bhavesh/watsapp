# Prepaid Order Cancel Restriction Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A prepaid order can never be cancelled — not via the bot's conversational flow, and not via the deterministic button-tap mutation gate — regardless of dispatch status. Only Cash on Delivery orders remain cancellable, and only before dispatch (unchanged).

**Architecture:** `Order.is_cod()` already exists (`app/shopify/models.py:102`). Add an `is_cod()` check in three places that currently gate cancel eligibility on dispatch status alone: the LLM-facing eligibility flag (`order_tracking.py`), and BOTH the first-tap and confirm-tap handlers in the deterministic mutation gate (`order_actions.py`) — the confirm-tap handler is the one that actually calls `cancel_order()`, so it independently re-verifies rather than trusting that the first tap already refused (same defense-in-depth already used for the dispatched check, which is duplicated in both handlers today).

**Tech Stack:** Python 3.12, pytest (async via `asyncio.run` / pytest-asyncio), existing 4-language copy system (`app/channels/copy.py`).

## Global Constraints

- Only `is_cod()` orders remain cancellable, and only before dispatch — this plan changes NOTHING about COD cancel behavior, only adds the prepaid exclusion.
- No change to `app/channels/shopify_webhook.py` or `app/admin/router.py` — their template-level button gating already excludes prepaid orders for an unrelated reason (WABA template approval) and needs no touching (`docs/superpowers/specs/2026-08-21-prepaid-cancel-restriction-design.md`).
- New copy key text (all four languages) is fixed by the design spec — use it verbatim, do not rephrase.
- `_handle_cancel_confirm` in `order_actions.py` is the actual mutation point (calls `c.shopify.cancel_order`) — the prepaid check there is the safety-critical one; the `_handle_cancel_request` check is a first-tap UX nicety on top of it. Both are required.

---

### Task 1: Add the new refusal copy

**Files:**
- Modify: `backend/app/channels/copy.py`
- Test: `backend/tests/test_copy.py`

**Interfaces:**
- Produces: a new copy key `"cancel_not_available_prepaid"`, callable as `copy_for("cancel_not_available_prepaid", lang)` for `lang` in `SUPPORTED_LANGUAGES` (`"en"`, `"hi"`, `"hinglish"`, `"gu"`). Tasks 2 and 3 call this key.

- [ ] **Step 1: Write the failing test**

In `backend/tests/test_copy.py`, add `"cancel_not_available_prepaid"` to the `PHASE5_KEYS` tuple (line 15-27), right after `"cancel_too_late"` and `"already_cancelled"` (its natural neighbors — same refusal-reply family):

```python
PHASE5_KEYS = (
    "confirm_success",
    "already_confirmed",
    "cancel_are_you_sure",
    "cancel_yes_title",
    "cancel_no_title",
    "cancel_requested",
    "cancel_kept",
    "cancel_too_late",
    "already_cancelled",
    "cancel_not_available_prepaid",
    "cancel_failed",
    "not_found",
)
```

This one change makes the new key automatically covered by the existing parametrized `test_every_key_has_every_language` and `test_no_emojis_in_any_copy` tests (both iterate `ALL_KEYS = KEYS + PHASE5_KEYS`) — no new test function needed.

- [ ] **Step 2: Run test to verify it fails**

Run: `cd backend && python -m pytest tests/test_copy.py -k cancel_not_available_prepaid -v`
Expected: FAIL — `KeyError: 'cancel_not_available_prepaid'` (the key doesn't exist in `copy.py` yet).

- [ ] **Step 3: Add the copy key**

In `backend/app/channels/copy.py`, add a new entry immediately after the existing `"already_cancelled"` entry (currently lines 135-140, right before `"cancel_failed"` at line 141):

```python
    "cancel_not_available_prepaid": {
        "en": (
            "This order was prepaid, so it can't be cancelled once placed. "
            "Please contact our support team for help."
        ),
        "hi": (
            "यह ऑर्डर प्रीपेड था, इसलिए इसे ऑर्डर देने के बाद कैंसल नहीं किया जा सकता। "
            "कृपया सहायता के लिए हमारी टीम से संपर्क करें।"
        ),
        "hinglish": (
            "Yeh order prepaid tha, isliye order place hone ke baad ise cancel nahi kar sakte. "
            "Please help ke liye hamari team se baat karein."
        ),
        "gu": (
            "આ ઓર્ડર પ્રીપેડ હતો, તેથી ઓર્ડર આપ્યા પછી તેને કેન્સલ કરી શકાતો નથી. "
            "કૃપા કરીને મદદ માટે અમારી ટીમનો સંપર્ક કરો."
        ),
    },
```

- [ ] **Step 4: Run test to verify it passes**

Run: `cd backend && python -m pytest tests/test_copy.py -v`
Expected: all PASS, including the new key across all 4 languages and the no-emoji check.

- [ ] **Step 5: Compliance grep**

Run: `grep -nE "sk-[A-Za-z0-9]{20,}|AIza[0-9A-Za-z_-]{30,}|shpat_[A-Za-z0-9]{16,}|shpss_[A-Za-z0-9]{16,}|EAA[A-Za-z0-9]{40,}|api[_-]?key\s*=\s*['\"][^'\"]+" backend/app/channels/copy.py backend/tests/test_copy.py`
Expected: no output (empty match).

- [ ] **Step 6: Commit**

```bash
git add backend/app/channels/copy.py backend/tests/test_copy.py
git commit -m "feat(copy): add prepaid-order cancel refusal message"
```

---

### Task 2: Stop the bot telling prepaid customers cancellation is possible

**Files:**
- Modify: `backend/app/agents/order_tracking.py:26-28` (system prompt) and `:86-99` (`_is_cancel_eligible`)
- Test: `backend/tests/agents/test_order_tracking.py`

**Interfaces:**
- Consumes: `Order.is_cod() -> bool` (already exists, `app/shopify/models.py:102`).
- Produces: `_is_cancel_eligible(order: AuthorizedOrder) -> bool` now also requires `order.order.is_cod()`. No signature change — same name, same parameter, same return type. Nothing outside this file calls `_is_cancel_eligible` directly (it's used internally by `_order_line`), so no other file needs updating.

- [ ] **Step 1: Fix the test helper's default so existing tests keep testing what they intend**

`backend/tests/agents/test_order_tracking.py`'s `_order()` helper (lines 9-28) currently defaults `payment_gateway_names: tuple[str, ...] = ()`, which makes every order built by this helper prepaid under the new `is_cod()`-aware eligibility check UNLESS a test explicitly overrides it. Several existing tests rely on the *implicit* default order being cancel-eligible when undispatched (they were written before payment method mattered) — fix this at the helper level so none of those call sites need touching individually. Change line 15 from:

```python
    payment_gateway_names: tuple[str, ...] = (),
```

to:

```python
    payment_gateway_names: tuple[str, ...] = ("Cash on Delivery",),
```

This makes every `_order(...)` call in this file COD by default (matching `Order.is_cod()`'s case-insensitive `"cash on delivery" in g.lower()` check), so `test_unfulfilled_order_is_cancel_eligible` (asserts True for an undispatched default order) and `test_reveal_fields_without_order_number_withholds_the_order_name` (asserts True for an undispatched default order) keep passing for the right reason. Tests that already pass an explicit `payment_gateway_names=(...)` override (e.g. around line 395, `payment_gateway_names=("Cash on Delivery (COD)",)`) are unaffected. Tests asserting `False` for dispatched/cancelled orders (`test_fulfilled_order_is_not_cancel_eligible`, `test_already_cancelled_order_is_not_eligible`) also keep passing — now unambiguously testing dispatch/cancellation gating rather than being confounded by an implicitly-prepaid default order.

- [ ] **Step 2: Write the failing test for the new prepaid-ineligibility behavior**

Add this test to `backend/tests/agents/test_order_tracking.py`, placed after `test_unfulfilled_order_is_cancel_eligible` (around line 128, before `test_fulfilled_order_is_not_cancel_eligible`):

```python
async def test_prepaid_undispatched_order_is_not_cancel_eligible() -> None:
    """A prepaid order must never read as cancel-eligible, even undispatched -- only COD orders
    are cancellable (owner decision, 2026-08-21)."""
    provider = _CapturingProvider(text='{"reply": "Let me check."}')
    order = AuthorizedOrder(
        order=_order(
            "tavas1", "+919999999999", fulfillment_status="UNFULFILLED",
            payment_gateway_names=(),  # prepaid: no COD gateway, no "cod" tag
        ),
        verified_phone="+919999999999",
    )
    await run(_context(provider, "can i cancel my order", [order]))

    assert provider.captured_messages is not None
    system_msg = next((m for m in provider.captured_messages if m.role == "system"), None)
    assert system_msg is not None
    assert "cancel eligible: False" in system_msg.content
```

- [ ] **Step 3: Run test to verify it fails**

Run: `cd backend && python -m pytest tests/agents/test_order_tracking.py -k test_prepaid_undispatched_order_is_not_cancel_eligible -v`
Expected: FAIL — `assert "cancel eligible: False" in system_msg.content` fails because `_is_cancel_eligible` doesn't check `is_cod()` yet, so an undispatched order still reads True regardless of payment method.

- [ ] **Step 4: Implement the eligibility check**

In `backend/app/agents/order_tracking.py`, change `_is_cancel_eligible` (currently lines 86-99):

```python
def _is_cancel_eligible(order: AuthorizedOrder) -> bool:
    """Check if an order is eligible for cancellation.

    An order is cancel-eligible only if it is a Cash on Delivery order, is not already
    cancelled, AND has not yet been dispatched. Prepaid orders are never cancel-eligible,
    regardless of dispatch status (owner decision, 2026-08-21) -- COD is the only payment
    method this store allows a customer to cancel. fulfillment_status is the closest
    available signal to "has this shipped" without a live courier integration --
    UNFULFILLED/unset = not yet dispatched (cancel-eligible), anything else is treated
    as dispatched (not cancel-eligible).
    """
    if not order.order.is_cod():
        return False
    if order.order.is_cancelled():
        return False
    return order.order.fulfillment_status in (None, "UNFULFILLED")
```

Also update the system prompt's cancellation-policy paragraph (currently lines 26-28):

```python
Store cancellation policy: orders can only be cancelled BEFORE they are dispatched. Once
dispatched, cancellation is not possible -- if the customer asks to cancel a dispatched order,
tell them clearly and do not offer a cancel option for it.
```

Replace with:

```python
Store cancellation policy: only Cash on Delivery orders can be cancelled, and only BEFORE
they are dispatched. Prepaid orders can never be cancelled, even if not yet dispatched --
if the customer asks to cancel a prepaid order, tell them clearly that prepaid orders can't
be cancelled once placed and do not offer a cancel option for it. Once a COD order is
dispatched, cancellation is not possible either -- if the customer asks to cancel a dispatched
order, tell them clearly and do not offer a cancel option for it.
```

- [ ] **Step 5: Run test to verify it passes**

Run: `cd backend && python -m pytest tests/agents/test_order_tracking.py -v`
Expected: all PASS, including the new test and every existing test in this file (the helper default fix from Step 1 keeps them green).

- [ ] **Step 6: Compliance grep**

Run: `grep -nE "sk-[A-Za-z0-9]{20,}|AIza[0-9A-Za-z_-]{30,}|shpat_[A-Za-z0-9]{16,}|shpss_[A-Za-z0-9]{16,}|EAA[A-Za-z0-9]{40,}|api[_-]?key\s*=\s*['\"][^'\"]+" backend/app/agents/order_tracking.py backend/tests/agents/test_order_tracking.py`
Expected: no output (empty match).

- [ ] **Step 7: Commit**

```bash
git add backend/app/agents/order_tracking.py backend/tests/agents/test_order_tracking.py
git commit -m "fix(agents): prepaid orders are never cancel-eligible"
```

---

### Task 3: Harden the deterministic mutation gate against a prepaid cancel

**Files:**
- Modify: `backend/app/core/order_actions.py:193-211` (`_handle_cancel_request`) and `:214-224` (the start of `_handle_cancel_confirm`, up to and including the existing dispatched check)
- Test: `backend/tests/core/test_button_dispatch.py`

**Interfaces:**
- Consumes: `Order.is_cod() -> bool` (`app/shopify/models.py:102`); `copy_for("cancel_not_available_prepaid", lang)` (produced by Task 1).
- Produces: nothing new consumed by other tasks — this is the safety-critical mutation-gate hardening.

- [ ] **Step 1: Fix the test helper's default, same reasoning as Task 2**

`backend/tests/core/test_button_dispatch.py`'s `_order()` helper (lines 31-44) hardcodes `payment_gateway_names=()` directly in the `Order(...)` construction (line 42) with no parameter for it at all. Add a `payment_gateway_names` parameter defaulting to COD, so every existing `_order(...)` call site in this file (there are ~15) stays cancel-eligible-by-default exactly as before, with zero changes needed to any of those call sites. Change the helper (currently lines 31-44):

```python
def _order(
    gid: str = GID,
    phone: str = OWNER_E164,
    tags: tuple[str, ...] = (),
    cancelled_at: str | None = None,
    fulfillment_status: str | None = None,
    locale: str | None = None,
) -> Order:
    return Order(
        gid=gid, name="tavas1", email=None, phone=phone, shipping_phone=None,
        billing_phone=None, financial_status=None, fulfillment_status=fulfillment_status,
        cancelled_at=cancelled_at, tags=tags, payment_gateway_names=(), total=None,
        customer_locale=locale,
    )
```

to:

```python
def _order(
    gid: str = GID,
    phone: str = OWNER_E164,
    tags: tuple[str, ...] = (),
    cancelled_at: str | None = None,
    fulfillment_status: str | None = None,
    locale: str | None = None,
    payment_gateway_names: tuple[str, ...] = ("Cash on Delivery",),
) -> Order:
    return Order(
        gid=gid, name="tavas1", email=None, phone=phone, shipping_phone=None,
        billing_phone=None, financial_status=None, fulfillment_status=fulfillment_status,
        cancelled_at=cancelled_at, tags=tags, payment_gateway_names=payment_gateway_names,
        total=None, customer_locale=locale,
    )
```

- [ ] **Step 2: Write the failing tests for both handlers**

Add these two tests to `backend/tests/core/test_button_dispatch.py`, placed after `test_cancel_refused_when_dispatched` (around line 325, before `test_cancel_confirm_cancels_tags_and_status`):

```python
async def test_cancel_refused_when_prepaid(master_key: str, sends: Sends) -> None:
    shopify = FakeShopify(order=_order(payment_gateway_names=()))  # prepaid, undispatched
    c = await _container(master_key, shopify)
    await dispatch_button(c, _button(f"order:cancel:{GID}"))
    assert shopify.cancel_calls == []
    assert sends.buttons == []  # never offers the "are you sure?" Confirm/Cancel buttons
    assert sends.last_text == copy_for("cancel_not_available_prepaid", "en")


async def test_cancel_confirm_refused_when_prepaid(master_key: str, sends: Sends) -> None:
    # Simulates a confirm-tap payload reaching the handler directly, even though the first-tap
    # handler would already refuse -- the confirm handler must independently refuse too (the
    # same defense-in-depth already used for the dispatched check).
    shopify = FakeShopify(order=_order(payment_gateway_names=()))  # prepaid, undispatched
    c = await _container(master_key, shopify)
    await dispatch_button(c, _interactive(f"order:cancel:confirm:{GID}"))
    assert shopify.cancel_calls == []
    assert shopify.add_tags_calls == []
    assert sends.last_text == copy_for("cancel_not_available_prepaid", "en")
```

- [ ] **Step 3: Run tests to verify they fail**

Run: `cd backend && python -m pytest tests/core/test_button_dispatch.py -k "test_cancel_refused_when_prepaid or test_cancel_confirm_refused_when_prepaid" -v`
Expected: both FAIL. `test_cancel_refused_when_prepaid` fails because `sends.buttons` is non-empty (the "are you sure?" buttons still get sent today) and/or `sends.last_text` doesn't match. `test_cancel_confirm_refused_when_prepaid` fails because `shopify.cancel_calls` is `[GID]` (the mutation still fires today) rather than `[]`.

- [ ] **Step 4: Implement the check in `_handle_cancel_request`**

In `backend/app/core/order_actions.py`, change `_handle_cancel_request` (currently lines 193-211):

```python
async def _handle_cancel_request(
    c: Container, cfg: WhatsAppConfig, event: Event, auth: AuthorizedOrder, lang: str, gid: str,
) -> None:
    order = auth.order
    if order.is_cancelled():
        await _safe_send_text(c, cfg, event.wa_id, copy_for("already_cancelled", lang))
        return
    if _is_dispatched(order):
        # Cancel-before-dispatch only: a shipped order cannot be cancelled here (handoff).
        await _safe_send_text(c, cfg, event.wa_id, copy_for("cancel_too_late", lang))
        return
    # Two-phase: the first tap ONLY asks. No mutation until the confirm tap.
    await _safe_send_buttons(
        c, cfg, event.wa_id, copy_for("cancel_are_you_sure", lang),
        [
            (f"order:cancel:confirm:{gid}", copy_for("cancel_yes_title", lang)),
            (f"order:cancel:abort:{gid}", copy_for("cancel_no_title", lang)),
        ],
    )
```

to:

```python
async def _handle_cancel_request(
    c: Container, cfg: WhatsAppConfig, event: Event, auth: AuthorizedOrder, lang: str, gid: str,
) -> None:
    order = auth.order
    if order.is_cancelled():
        await _safe_send_text(c, cfg, event.wa_id, copy_for("already_cancelled", lang))
        return
    if not order.is_cod():
        # Only Cash on Delivery orders are cancellable at all -- a prepaid order refuses here
        # regardless of dispatch status (owner decision, 2026-08-21).
        await _safe_send_text(c, cfg, event.wa_id, copy_for("cancel_not_available_prepaid", lang))
        return
    if _is_dispatched(order):
        # Cancel-before-dispatch only: a shipped order cannot be cancelled here (handoff).
        await _safe_send_text(c, cfg, event.wa_id, copy_for("cancel_too_late", lang))
        return
    # Two-phase: the first tap ONLY asks. No mutation until the confirm tap.
    await _safe_send_buttons(
        c, cfg, event.wa_id, copy_for("cancel_are_you_sure", lang),
        [
            (f"order:cancel:confirm:{gid}", copy_for("cancel_yes_title", lang)),
            (f"order:cancel:abort:{gid}", copy_for("cancel_no_title", lang)),
        ],
    )
```

- [ ] **Step 5: Implement the check in `_handle_cancel_confirm`**

In the same file, `_handle_cancel_confirm` currently starts (lines 214-224):

```python
async def _handle_cancel_confirm(
    c: Container, cfg: WhatsAppConfig, event: Event, auth: AuthorizedOrder,
    controls: AdminControls, lang: str, gid: str,
) -> None:
    order = auth.order
    if order.is_cancelled():
        await _safe_send_text(c, cfg, event.wa_id, copy_for("already_cancelled", lang))
        return
    if _is_dispatched(order):
        await _safe_send_text(c, cfg, event.wa_id, copy_for("cancel_too_late", lang))
        return
```

Change to:

```python
async def _handle_cancel_confirm(
    c: Container, cfg: WhatsAppConfig, event: Event, auth: AuthorizedOrder,
    controls: AdminControls, lang: str, gid: str,
) -> None:
    order = auth.order
    if order.is_cancelled():
        await _safe_send_text(c, cfg, event.wa_id, copy_for("already_cancelled", lang))
        return
    if not order.is_cod():
        # Independent re-check, same as _handle_cancel_request: a prepaid order must never be
        # cancelled even if a confirm-tap payload somehow reached this handler directly (owner
        # decision, 2026-08-21). This is the actual mutation gate -- the check here is the one
        # that matters most.
        await _safe_send_text(c, cfg, event.wa_id, copy_for("cancel_not_available_prepaid", lang))
        return
    if _is_dispatched(order):
        await _safe_send_text(c, cfg, event.wa_id, copy_for("cancel_too_late", lang))
        return
```

(The rest of `_handle_cancel_confirm`, from the `_has_any_tag` idempotency check onward, is unchanged.)

- [ ] **Step 6: Run tests to verify they pass**

Run: `cd backend && python -m pytest tests/core/test_button_dispatch.py -v`
Expected: all PASS, including both new tests and every existing test in this file (the helper default fix from Step 1 keeps them green).

Also run the full agents + core test suites to catch any cross-file regression:
Run: `cd backend && python -m pytest tests/core/ tests/agents/ -v`
Expected: all PASS.

- [ ] **Step 7: Compliance grep**

Run: `grep -nE "sk-[A-Za-z0-9]{20,}|AIza[0-9A-Za-z_-]{30,}|shpat_[A-Za-z0-9]{16,}|shpss_[A-Za-z0-9]{16,}|EAA[A-Za-z0-9]{40,}|api[_-]?key\s*=\s*['\"][^'\"]+" backend/app/core/order_actions.py backend/tests/core/test_button_dispatch.py`
Expected: no output (empty match).

- [ ] **Step 8: Commit**

```bash
git add backend/app/core/order_actions.py backend/tests/core/test_button_dispatch.py
git commit -m "fix(core): refuse to cancel a prepaid order at the mutation gate"
```

---

### Task 4: Full-suite validation and doc registry update

**Files:**
- Read only: `backend/app/agents/order_tracking.py`, `backend/app/core/order_actions.py`, `backend/app/channels/copy.py`
- Modify: `docs/memory/component_registry.md`, `docs/memory/error_learnings.md`, `docs/FR/_pipeline_status.md`

**Interfaces:**
- Consumes: the completed Task 1 + Task 2 + Task 3 changes (all already committed).
- Produces: nothing new — final validation and documentation gate.

- [ ] **Step 1: Run the full backend test suite**

Run: `cd backend && python -m pytest -v`
Expected: all tests PASS. This is the most safety-relevant check in this plan — it must show zero regressions in `tests/core/test_button_dispatch.py` (the mutation-safety core's own test file) and `tests/agents/test_order_tracking.py`.

- [ ] **Step 2: Update `docs/memory/error_learnings.md`**

Append a new dated entry recording: cancel eligibility was previously gated ONLY on dispatch/fulfillment status with no payment-method check anywhere in the chain (neither the LLM-facing flag nor the deterministic mutation gate); this is now fixed in three places (`order_tracking.py::_is_cancel_eligible`, `order_actions.py::_handle_cancel_request`, `order_actions.py::_handle_cancel_confirm`) via `Order.is_cod()`. Note for future readers: the initial order-push and admin-resend paths already excluded prepaid orders from ever seeing a cancel button, but for an unrelated reason (WABA template approval, not a deliberate business-rule check) — so this fix closes the ACTUAL business-rule gap, not a redundant one.

- [ ] **Step 3: Update `docs/memory/component_registry.md`**

Add a note under the order-cancellation / `order_actions.py` entry (or `order_tracking.py`'s entry) recording the new `is_cod()` gate in both the eligibility flag and the mutation handlers, dated 2026-08-21, referencing `docs/superpowers/specs/2026-08-21-prepaid-cancel-restriction-design.md`.

- [ ] **Step 4: Update `docs/FR/_pipeline_status.md`**

Add a row noting the prepaid-cancel-restriction fix is DONE, referencing the same design spec.

- [ ] **Step 5: Commit**

```bash
git add docs/memory/error_learnings.md docs/memory/component_registry.md docs/FR/_pipeline_status.md
git commit -m "docs: register prepaid order cancel restriction in registries"
```

---

## Self-Review Notes

- **Spec coverage:** all three named changes from the design (copy key, `order_tracking.py` eligibility flag + prompt, `order_actions.py` mutation gate) are covered. The design named only `_handle_cancel_request` for the `order_actions.py` change; this plan extends that to ALSO cover `_handle_cancel_confirm` (the actual mutation call), because the design's own stated principle — "re-verify at the point of mutation, never trust what triggered it" — logically requires it, and the existing `_is_dispatched` check is already duplicated in both handlers for exactly this reason. This is a faithful, minimal extension of the approved design's own reasoning, not a scope change.
- **Placeholder scan:** none — every step has literal code, exact test code, exact commands.
- **Type consistency:** `_is_cancel_eligible(order: AuthorizedOrder) -> bool` signature unchanged across Task 2. `copy_for("cancel_not_available_prepaid", lang)` used identically in Tasks 2's prompt text (informational) and Task 3's actual handler calls — verified the key string matches Task 1's exactly.
- **Test-helper risk flagged explicitly:** both `_order()` test helpers (`test_order_tracking.py`, `test_button_dispatch.py`) default to prepaid (`payment_gateway_names=()`) today, which would silently break ~10+ existing tests across both files if the production code changed without the helper defaults changing too. Task 2 Step 1 and Task 3 Step 1 fix this at the helper level (default to COD) specifically so no individual existing call site needs touching, and so the fix is applied BEFORE the new failing tests are even written (avoiding a confusing intermediate state where unrelated tests fail for the wrong reason).
- **Scope:** single subsystem (order cancellation eligibility), cleanly split into copy (Task 1), LLM-facing flag (Task 2), and mutation gate (Task 3), each independently testable and committable, plus a validation/docs task.
