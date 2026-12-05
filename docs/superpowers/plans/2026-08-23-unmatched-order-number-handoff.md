# Unmatched Order Number Handoff Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** When a customer gives a well-formed order number that doesn't resolve to an order they own, the bot must recognize it (instead of collapsing it into "no order number given at all") and respond correctly without improvising a confusing reply or burning an unnecessary 24-hour human handoff.

**Architecture:** `app/core/conversation.py::_recover_order_by_name` already returns a `(orders, format_hint)` pair, and the existing `format_hint` channel already threads unmodified into `app/agents/order_tracking.py`'s system prompt via `context.order_number_format_hint` — no new field, no new plumbing. Only the `order is None` branch's return value changes.

**Tech Stack:** Python 3.12, pytest (async via pytest-asyncio).

## Global Constraints

- The non-enumerable refusal design is untouched: the new hint must never imply whether the order exists under a different phone versus not existing at all — it stays worded so both cases read identically to the customer (Critical Rule 3).
- The hint gives the LLM substance to convey in its own words (matching this codebase's existing convention — see the wrong-digit-shape hint already in this function, and `exchange.py`'s "describe in your own words, not copied verbatim" pattern) — not a verbatim script, so multi-language (hi/en/hinglish/gu) replies stay natural.
- No new deterministic auto-handoff gate — the LLM decides `handoff` itself from prompt guidance, unchanged from every other agent in this codebase.
- `order_resolver.py::resolve_by_order_name` and the digit-shape validation branch (the wrong-length hint) are out of scope — do not touch either.

---

### Task 1: Distinguish "unresolved" from "no candidate" in `_recover_order_by_name`

**Files:**
- Modify: `backend/app/core/conversation.py:280-322` (`_recover_order_by_name`)
- Test: `backend/tests/core/test_conversation.py`

**Interfaces:**
- Produces: `_recover_order_by_name(shopify, wa_id, text) -> tuple[list[AuthorizedOrder], str | None]` — same signature, but the `format_hint` element is now non-`None` in one more case (a shape-valid candidate that didn't resolve to an owned order). Task 3 relies on this new hint's text reaching the prompt unchanged.

- [ ] **Step 1: Update the existing test that pins the current (buggy) behavior**

`backend/tests/core/test_conversation.py:69-79` currently has:

```python
async def test_recover_order_by_name_unowned_returns_empty() -> None:
    # The order exists but belongs to a different phone -> resolve_by_order_name returns None,
    # so nothing is revealed (and the None is indistinguishable from "no such order").
    shopify = _FakeShopify(
        orders_by_name={"tavas6543": _order("gid://6", "tavas6543", "+911111111111")}
    )

    orders, hint = await _recover_order_by_name(shopify, "919999999999", "where is tavas6543")

    assert orders == []
    assert hint is None
```

Replace it with (the whole point of this fix is that `hint` is no longer `None` here):

```python
async def test_recover_order_by_name_unowned_returns_hint_not_none() -> None:
    # The order exists but belongs to a different phone -> resolve_by_order_name returns None.
    # Nothing about the order is revealed (Critical Rule 3), but the caller must be told a
    # shape-valid candidate WAS given, so it isn't confused with "no order number mentioned at
    # all" (test_recover_order_by_name_no_token_returns_empty, unchanged, right below).
    shopify = _FakeShopify(
        orders_by_name={"tavas6543": _order("gid://6", "tavas6543", "+911111111111")}
    )

    orders, hint = await _recover_order_by_name(shopify, "919999999999", "where is tavas6543")

    assert orders == []
    assert hint is not None
    assert "tavas6543" in hint
    # Must not confirm the order exists -- same wording whether it belongs to someone else
    # or doesn't exist at all.
    assert "belong to a different phone, or may not exist" in hint
```

Leave `test_recover_order_by_name_no_token_returns_empty` (currently lines 82-90) completely unchanged — it must keep asserting `hint is None`, proving the "no candidate at all" case is still distinct from this one.

- [ ] **Step 2: Run tests to verify the updated one fails**

Run: `cd backend && python -m pytest tests/core/test_conversation.py::test_recover_order_by_name_unowned_returns_hint_not_none -v`
Expected: FAIL — `assert hint is not None` fails, since the current code returns `None` in this branch.

Also confirm the untouched sibling test still passes as a baseline:
Run: `cd backend && python -m pytest tests/core/test_conversation.py::test_recover_order_by_name_no_token_returns_empty -v`
Expected: PASS (unaffected by this change).

- [ ] **Step 3: Implement the fix**

In `backend/app/core/conversation.py`, change the final two lines of `_recover_order_by_name` (currently):

```python
    order = await resolve_by_order_name(shopify, wa_id, candidate)
    return ([order] if order is not None else []), None
```

to:

```python
    order = await resolve_by_order_name(shopify, wa_id, candidate)
    if order is not None:
        return [order], None
    return [], (
        f"The customer gave the order number '{candidate}', but it is not linked to this "
        f"WhatsApp number -- it may belong to a different phone, or may not exist at all; "
        f"you cannot tell which, and must not imply either. Tell them, in your own words: "
        f"you could not find that order linked to this WhatsApp number, and ask if they "
        f"used a different phone number when placing the order -- if so, invite them to "
        f"message from that number, or share the order email so you can look into it "
        f"another way. Do not ask them to resend their order number (they already gave a "
        f"valid one), and do not offer to connect them with the team for this reason alone "
        f"unless they explicitly ask to speak with a person."
    )
```

Also update the function's docstring (currently lines 283-298) — the line "Runs on every order_tracking turn... returning None both for 'no such order' AND for 'belongs to a different number'" still correctly describes `resolve_by_order_name`'s behavior, but add one sentence noting that `_recover_order_by_name` itself now surfaces a hint for this case (distinct from the no-candidate-at-all case) so the caller isn't left guessing which happened.

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd backend && python -m pytest tests/core/test_conversation.py -v`
Expected: all PASS, including the updated test and every other existing test in this file (the wrong-digit-shape tests, the owned-order test, the no-token test, and the hostile-input/extraction tests are all unaffected by this change since they exercise different branches).

- [ ] **Step 5: Compliance grep**

Run: `grep -nE "sk-[A-Za-z0-9]{20,}|AIza[0-9A-Za-z_-]{30,}|shpat_[A-Za-z0-9]{16,}|shpss_[A-Za-z0-9]{16,}|EAA[A-Za-z0-9]{40,}|api[_-]?key\s*=\s*['\"][^'\"]+" backend/app/core/conversation.py backend/tests/core/test_conversation.py`
Expected: no output (empty match).

- [ ] **Step 6: Commit**

```bash
git add backend/app/core/conversation.py backend/tests/core/test_conversation.py
git commit -m "fix(core): distinguish an unmatched order number from no order number given"
```

---

### Task 2: Add a documentation-level test proving the new hint reaches the LLM prompt

**Files:**
- Test: `backend/tests/agents/test_order_tracking.py`

**Interfaces:**
- Consumes: `AgentContext.order_number_format_hint: str | None` (existing field, no change) and `run(context) -> AgentReply` (existing, `app/agents/order_tracking.py`).
- Produces: nothing new — this is a regression anchor confirming the exact new hint text (from Task 1) flows unmodified into the system prompt, mirroring the existing `test_order_number_format_hint_is_rendered_into_the_prompt` pattern at lines 346-357. No production code changes in this task — `order_tracking.py` already threads any non-empty `order_number_format_hint` into the prompt unconditionally (lines 181-183), so this test only needs the NEW hint's exact wording to prove the integration, not a code change.

- [ ] **Step 1: Write the test**

Add this test to `backend/tests/agents/test_order_tracking.py`, placed right after `test_order_number_format_hint_is_rendered_into_the_prompt` (currently ending at line 357, before `test_absent_order_number_format_hint_is_not_rendered` at line 360):

```python
async def test_unmatched_order_number_hint_is_rendered_into_the_prompt() -> None:
    """The hint conversation.py's _recover_order_by_name now emits when a shape-valid order
    number doesn't resolve to an owned order (2026-08-23 fix) must reach the prompt exactly
    like the wrong-digit-shape hint already does -- same channel, no new plumbing."""
    provider = _CapturingProvider(text='{"reply": "I could not find that order."}')
    hint = (
        "The customer gave the order number 'tavas6543', but it is not linked to this "
        "WhatsApp number -- it may belong to a different phone, or may not exist at all; "
        "you cannot tell which, and must not imply either."
    )
    context = AgentContext(
        wa_id="919999999999", phone_e164="+919999999999", user_text="where is tavas6543",
        history=[], orders=[], is_vip=False, knowledge={}, provider=provider, model="m",
        api_key="k", extra_params=None, order_number_format_hint=hint,
    )

    await run(context)

    assert hint in _system_prompt(provider)
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd backend && python -m pytest tests/agents/test_order_tracking.py::test_unmatched_order_number_hint_is_rendered_into_the_prompt -v`
Expected: This should actually already PASS with no production code change, since `order_tracking.py` threads ANY `order_number_format_hint` value into the prompt unconditionally — the mechanism was never broken, only the caller (`_recover_order_by_name`, fixed in Task 1) was failing to produce this hint. If it does PASS immediately, that confirms Task 1 alone was sufficient and no `order_tracking.py` change is needed (matching the design doc's "no code change needed" note) — record this as a genuine RED-was-already-GREEN case (the test still adds real regression coverage going forward), not a plan error.

- [ ] **Step 3: Run the full agents test suite**

Run: `cd backend && python -m pytest tests/agents/test_order_tracking.py -v`
Expected: all PASS.

- [ ] **Step 4: Compliance grep**

Run: `grep -nE "sk-[A-Za-z0-9]{20,}|AIza[0-9A-Za-z_-]{30,}|shpat_[A-Za-z0-9]{16,}|shpss_[A-Za-z0-9]{16,}|EAA[A-Za-z0-9]{40,}|api[_-]?key\s*=\s*['\"][^'\"]+" backend/tests/agents/test_order_tracking.py`
Expected: no output (empty match).

- [ ] **Step 5: Commit**

```bash
git add backend/tests/agents/test_order_tracking.py
git commit -m "test(agents): pin the unmatched-order-number hint reaching the prompt"
```

---

### Task 3: Delete the two dead copy keys

**Files:**
- Modify: `backend/app/channels/copy.py:35-51`
- Modify: `backend/tests/test_copy.py`

**Interfaces:**
- Produces: `copy_for("order_not_found", ...)` and `copy_for("refusal_other_order", ...)` now raise `KeyError` (proving genuine removal, not just untested code). No other file references either key (confirmed: `order_tracking.py` never calls `copy_for()` for dynamic order content; `order_actions.py`'s deterministic replies use entirely different keys).

- [ ] **Step 1: Write the failing test**

Add this test to `backend/tests/test_copy.py`, anywhere after the existing `test_unknown_key_raises` test:

```python
@pytest.mark.parametrize("key", ("order_not_found", "refusal_other_order"))
def test_deleted_dead_copy_keys_raise(key: str) -> None:
    """order_not_found / refusal_other_order were dead code -- copy_for() keys with zero call
    sites anywhere in backend/app/ (confirmed 2026-08-23) -- removed as part of the
    unmatched-order-number fix, which needed no copy_for() usage since this reply path is
    LLM-composed for multi-language warmth, not a fixed-string send."""
    with pytest.raises(KeyError):
        copy_for(key, "en")
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd backend && python -m pytest tests/test_copy.py::test_deleted_dead_copy_keys_raise -v`
Expected: FAIL — both keys still exist today, so `copy_for(key, "en")` returns a string instead of raising, and `pytest.raises(KeyError)` fails to catch anything.

- [ ] **Step 3: Delete the keys and their existing test coverage**

In `backend/app/channels/copy.py`, delete the entire `"order_not_found"` and `"refusal_other_order"` entries (currently lines 35-51):

```python
    "order_not_found": {
        "en": (
            "We could not find an order linked to this number. "
            "Could you share your order number?"
        ),
        "hi": "इस नंबर से जुड़ा कोई ऑर्डर नहीं मिला। कृपया अपना ऑर्डर नंबर बताएं।",
        "hinglish": "Is number se koi order nahi mila. Please apna order number bataiye.",
        "gu": "આ નંબર સાથે જોડાયેલો કોઈ ઓર્ડર મળ્યો નથી. કૃપા કરીને તમારો ઓર્ડર નંબર જણાવો.",
    },
    "refusal_other_order": {
        "en": "This order is not linked to your number, so we cannot share its details.",
        "hi": "यह ऑर्डर आपके नंबर से जुड़ा नहीं है, इसलिए हम इसकी जानकारी साझा नहीं कर सकते।",
        "hinglish": (
            "Yeh order aapke number se linked nahi hai, isliye hum details share nahi kar sakte."
        ),
        "gu": "આ ઓર્ડર તમારા નંબર સાથે જોડાયેલો નથી, તેથી અમે તેની વિગતો શેર કરી શકતા નથી.",
    },
```

In `backend/tests/test_copy.py`, remove `"order_not_found"` and `"refusal_other_order"` from the `KEYS` tuple (near the top of the file, currently `("order_confirmed", "cancel_confirm_prompt", "order_cancelled", "order_not_found", "refusal_other_order", "error_fallback")`), leaving:

```python
KEYS = (
    "order_confirmed",
    "cancel_confirm_prompt",
    "order_cancelled",
    "error_fallback",
)
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd backend && python -m pytest tests/test_copy.py -v`
Expected: all PASS, including the new `test_deleted_dead_copy_keys_raise` (both parametrized cases) and every existing test (which now iterates the shortened `KEYS` tuple and never touches the deleted keys).

Also run a repo-wide grep to confirm nothing else referenced these keys (belt-and-braces, since the design doc already established this via `systematic-debugger`'s trace):
Run: `grep -rn "order_not_found\|refusal_other_order" backend/app/ backend/tests/`
Expected: zero matches (the keys are fully gone from both app code and tests).

- [ ] **Step 5: Compliance grep**

Run: `grep -nE "sk-[A-Za-z0-9]{20,}|AIza[0-9A-Za-z_-]{30,}|shpat_[A-Za-z0-9]{16,}|shpss_[A-Za-z0-9]{16,}|EAA[A-Za-z0-9]{40,}|api[_-]?key\s*=\s*['\"][^'\"]+" backend/app/channels/copy.py backend/tests/test_copy.py`
Expected: no output (empty match).

- [ ] **Step 6: Commit**

```bash
git add backend/app/channels/copy.py backend/tests/test_copy.py
git commit -m "chore(copy): remove dead order_not_found/refusal_other_order keys"
```

---

### Task 4: Full-suite validation and doc registry update

**Files:**
- Read only: `backend/app/core/conversation.py`, `backend/app/channels/copy.py`
- Modify: `docs/memory/component_registry.md`, `docs/memory/error_learnings.md`, `docs/FR/_pipeline_status.md`

**Interfaces:**
- Consumes: the completed Task 1 + Task 2 + Task 3 changes (all already committed).
- Produces: nothing new — final validation and documentation gate.

- [ ] **Step 1: Run the full backend test suite**

Run: `cd backend && python -m pytest -v`
Expected: all tests PASS, zero regressions.

- [ ] **Step 2: Update `docs/memory/error_learnings.md`**

Append a new dated entry recording: `_recover_order_by_name` previously collapsed "a shape-valid order number that didn't resolve to an owned order" into the exact same `(empty, None)` return as "no order number was mentioned at all," causing the LLM to be told to ask for an order number the customer had already given, which led it to improvise a confusing reply and unnecessarily escalate (burning a 24h AI-pause handoff) for the common case of a customer messaging from a different phone than the one used at checkout. Fixed by giving this case its own hint via the same `format_hint` channel already used for the wrong-digit-shape case. Note for future readers: two copy.py keys (`order_not_found`, `refusal_other_order`) were found dead (zero call sites) during this investigation and removed rather than wired in, since this reply path is LLM-composed, not a `copy_for()` fixed-string send.

- [ ] **Step 3: Update `docs/memory/component_registry.md`**

Add a note under `_recover_order_by_name` / the order-tracking conversation flow entry recording the new hint behavior, dated 2026-08-23, referencing `docs/superpowers/specs/2026-08-23-unmatched-order-number-handoff-design.md`.

- [ ] **Step 4: Update `docs/FR/_pipeline_status.md`**

Add a row noting the unmatched-order-number handoff fix is DONE, referencing the same design spec.

- [ ] **Step 5: Commit**

```bash
git add docs/memory/error_learnings.md docs/memory/component_registry.md docs/FR/_pipeline_status.md
git commit -m "docs: register unmatched-order-number handoff fix in registries"
```

---

## Self-Review Notes

- **Spec coverage:** the `_recover_order_by_name` fix (Task 1), the prompt-integration regression test (Task 2), and the dead-copy-key cleanup (Task 3) all trace directly to the design doc's four numbered decisions. The "no new auto-handoff gate" decision has no dedicated task because it's an explicit non-change — confirmed by Task 2's finding that no `order_tracking.py` code change was needed at all.
- **Placeholder scan:** none — every step has literal code, exact test code, exact commands.
- **Type consistency:** `_recover_order_by_name`'s signature (`tuple[list[AuthorizedOrder], str | None]`) is unchanged throughout; the hint's exact wording in Task 1's implementation and Task 2's test are kept byte-for-byte identical (Task 2's test literally copies the new hint text) so the regression test actually pins something real, not an approximation.
- **Scope:** single subsystem (order-number recovery + its prompt integration), cleanly split into the core fix, its prompt-level regression anchor, and an unrelated-but-discovered cleanup (dead copy keys), plus a validation/docs task.
