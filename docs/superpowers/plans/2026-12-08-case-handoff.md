# Case-Based Handoff, Ack-Suppression and Cancel-Reason Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking. Per CLAUDE.md, ALL app code (`backend/app/**`) is written by the `developer` agent, TDD (RED then GREEN).

**Goal:** Stop customers going unanswered during handoffs: replace the blanket 24h AI pause with an "open case" that keeps the AI answering facts, acknowledges complaints once with a 48-hour promise, alerts the owner via an approved template with reminders, suppresses replies to pure acknowledgements, and answers "why was it cancelled" from our own records.

**Architecture:** Phase A adds two pure core modules (`ack_detector`, `cancel_source`) wired into `core/conversation.py` (no schema). Phase B adds a `support_cases` table behind a `CaseStore` Protocol (in-memory + Postgres), a pure decision module (`case_flow`), pure alert text/schedule (`case_alerts`), a `case_reminders` cron job, and small edits to the admin router. Every new store call in the customer turn path is wrapped so a missing table degrades to today's 24h pause, never a silent outage (error_learnings 2026-08-06/2026-08-21/2026-08-24).

**Tech Stack:** Python 3.12, FastAPI, asyncpg/Supabase Postgres, pytest + pytest-asyncio (asyncio_mode auto, as in existing tests), ruff, mypy strict.

**Spec:** `docs/superpowers/specs/2026-12-08-case-handoff-design.md` (committed `7cd7678`). Deviations from the spec, found while reading the code, are listed under "Spec deviations" at the end and must be folded into the spec in Task 14.

## Global Constraints

- The LLM never triggers a mutation. Ack copy is fixed text from `channels/copy.py` (en/hi/hinglish/gu), never LLM-written. (CLAUDE.md rule 2)
- Ownership check before revealing anything stays in `order_resolver`; cancel-reason is only built from orders already resolved for the sender. (rule 3)
- Never log or return secrets; owner alerts carry only category, customer phone and wait time. (rule 1)
- No `print()`, no bare `except:`, full type hints, `mypy` strict clean, `ruff` clean. (python-style.md)
- `app/core` must not import `app/store`, `app/admin` or asyncpg. `CaseStore` Protocol lives in `app/store/base.py`; the dataclass in `app/core/case_models.py`. (fastapi-layering.md)
- Schema change and pg_cron scheduling are OWNER-RUN gates: never apply a migration or create the cron job without asking the owner first. (rule 5)
- **Deploy order gate:** `schema.sql` must be applied to production BEFORE the Phase B code is pushed (Vercel auto-deploys from `main`). Never `git push` without explicit owner approval. (rule 7)
- Customer-facing fixed copy contains no emojis. Promise window is exactly "48 hours". Re-ack interval is exactly 6 hours. Reminder offsets: normal 4h and 36h, urgent 1h, 4h and 36h. Auto-close after 7 days of customer silence.
- Run from `backend/`: `python -m pytest -q`, `ruff check .`, `mypy app`. Compliance grep after each `app/` file: `grep -nE "sk-[A-Za-z0-9]{20,}|AIza[0-9A-Za-z_-]{30,}|shpat_[A-Za-z0-9]{16,}|shpss_[A-Za-z0-9]{16,}|EAA[A-Za-z0-9]{40,}|api[_-]?key\s*=\s*['\"][^'\"]+"` must be empty.

## File Structure

Create:
- `backend/app/core/ack_detector.py` — `is_pure_acknowledgement` (pure).
- `backend/app/core/cancel_source.py` — `CancelSource`, `cancel_source_for`, `cancel_notes_for` (pure).
- `backend/app/core/case_models.py` — `SupportCase`, `CaseCategory`, `CaseUrgency`, `NotifyKind`.
- `backend/app/core/case_triage.py` — `is_threat_language`, `categorize_case` (pure).
- `backend/app/core/case_flow.py` — `decide_complaint`, `apply_complaint`, `ComplaintDecision`, `REACK_AFTER` (pure decision + thin store apply).
- `backend/app/core/case_alerts.py` — `open_alert_text`, `reminder_text`, `fallback_alert_text`, `due_notifications` (pure).
- `backend/app/jobs/case_reminders.py` — `run_case_reminders`.
- `backend/tests/core/harness.py` — shared run_turn test harness (extracted from `test_turn_batching_wiring.py`).
- Tests: `tests/core/test_ack_detector.py`, `tests/core/test_ack_suppression_wiring.py`, `tests/core/test_cancel_source.py`, `tests/core/test_case_triage.py`, `tests/core/test_case_flow.py`, `tests/core/test_case_alerts.py`, `tests/core/test_case_wiring.py`, `tests/store/test_case_store.py`, `tests/test_case_reminders_job.py`.

Modify:
- `backend/app/core/conversation.py` (ack gate, case flow, alert switch to `send_ops_alert`).
- `backend/app/agents/base.py` (`AgentContext.open_case`, `AgentContext.cancel_notes`, `HANDOFF_JSON_CONTRACT`, `CASE_HINT`).
- `backend/app/agents/order_tracking.py` (render `cancel_notes`).
- `backend/app/channels/copy.py` + `backend/tests/test_copy.py` (two new keys).
- `backend/app/store/base.py`, `memory.py`, `postgres.py`, `schema.sql` (CaseStore + support_cases + erasure).
- `backend/app/deps.py` (Container `cases`).
- `backend/app/admin/router.py` + `backend/app/admin/static/chats.js` (manual reply, resume, `case_open`).
- `backend/app/jobs/router.py` (register job).
- `backend/tests/core/test_turn_batching_wiring.py` (use harness; update 5 handoff tests).
- Docs: registries, `docs/FR/_pipeline_status.md`, `docs/memory/error_learnings.md`.

---

## PHASE 0 — Verify the owner alert

### Task 0: Confirm whether the current handoff alert reaches the owner

No code. Purpose: confirm the diagnosis that drives Task 12 (free-text `send_text` to the owner fails outside Meta's 24h window).

- [ ] **Step 1:** Query production logs for the warning emitted by `_alert_owner` (`"owner handoff alert failed"`). Using the Supabase MCP `query_logs` (api/edge logs are not enough: this is Vercel runtime log) OR ask the owner to search Vercel logs for `owner handoff alert failed` over the last 7 days.
- [ ] **Step 2:** Ask the owner: "Did you receive a WhatsApp alert when Anita Peter's chat was handed off on 2026-12-07 ~1:13 pm?" Record the answer (and the Meta error code if the log shows one, expected 131047 "re-engagement message") in the Task 14 error_learnings entry.
- [ ] **Step 3:** Regardless of the answer, proceed: `send_ops_alert` is the correct sender (approved UTILITY template, documented as callable outside the 24h window).

---

## PHASE A — No schema change

### Task 1: Pure acknowledgement detector

**Files:**
- Create: `backend/app/core/ack_detector.py`
- Test: `backend/tests/core/test_ack_detector.py`

**Interfaces:**
- Produces: `is_pure_acknowledgement(text: str, last_assistant_text: str | None = None) -> bool`

- [ ] **Step 1: Write the failing test** `backend/tests/core/test_ack_detector.py`

```python
import pytest

from app.core.ack_detector import is_pure_acknowledgement


@pytest.mark.parametrize(
    "text",
    [
        "Ok didi",
        "ok",
        "Okay",
        "OKK",
        "Hm 😋",
        "hmm",
        "👍",
        "🙏",
        "thanks",
        "Thank you",
        "thank you so much",
        "thx",
        "ok thanks",
        "Ok didi\n👍",
        "theek hai",
        "accha",
        "ठीक है",
        "ओके",
        "धन्यवाद",
        "ઓકે",
        "આભાર",
        "ok.",
        "Ok!!",
    ],
)
def test_pure_acknowledgements_are_detected(text: str) -> None:
    assert is_pure_acknowledgement(text) is True


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   ",
        "ok but where is my order",
        "ok?",
        "thanks, one more thing",
        "tavas1234",
        "123",
        "no",
        "cancel my order",
        "ok I want to cancel",
        "hello",
        "Hi",
    ],
)
def test_real_messages_are_not_acknowledgements(text: str) -> None:
    assert is_pure_acknowledgement(text) is False


def test_ok_answering_a_bot_question_is_not_suppressed() -> None:
    assert is_pure_acknowledgement("ok", "Should I check the status of tavas1234?") is False


def test_ok_after_a_statement_is_suppressed() -> None:
    assert is_pure_acknowledgement("ok", "Your order is shipped. Happy shopping!") is True


def test_question_far_back_in_the_last_bot_message_does_not_count() -> None:
    long_tail = "Did you know? " + ("Your order ships soon. " * 20)
    assert is_pure_acknowledgement("ok", long_tail) is True
```

- [ ] **Step 2: Run to verify it fails**

Run: `python -m pytest tests/core/test_ack_detector.py -q`
Expected: FAIL (`ModuleNotFoundError: app.core.ack_detector`).

- [ ] **Step 3: Write the implementation** `backend/app/core/ack_detector.py`

```python
"""Deterministic detector for pure acknowledgement messages ("ok", "hm", a thumbs-up).

Such messages get no reply: answering them produced the robotic "Take your time... Have a
wonderful day" chains in production (2026-12-08). Runs before the LLM, so a suppressed message
costs nothing. Conservative by design: any "?", any non-ack word or any digit means the message
is real content and goes to the normal pipeline.
"""

import re
import unicodedata

# Words that, on their own or combined, carry no request. Latin (en/hinglish), Devanagari, Gujarati.
_ACK_TOKENS = frozenset(
    {
        "ok", "okay", "okk", "okkk", "okie", "k", "kk", "hm", "hmm", "hmmm", "mm", "mmm",
        "thanks", "thank", "you", "so", "much", "thx", "ty", "tysm", "thankyou", "noted",
        "theek", "thik", "hai", "accha", "acha", "achha", "haan", "han", "ji", "got", "it",
        "done", "fine", "cool", "alright", "sure", "yes", "yep", "yup", "bye",
        "didi", "bhaiya", "bhai", "sir", "madam", "maam", "dear",
        "ठीक", "है", "ओके", "धन्यवाद", "शुक्रिया", "जी", "हाँ", "अच्छा",
        "ઓકે", "આભાર", "ઠીક", "છે", "હા", "સારું",
    }
)
# A message needs at least one of these to count as an acknowledgement ("didi" alone is a greeting).
_CORE_TOKENS = frozenset(
    {
        "ok", "okay", "okk", "okkk", "okie", "k", "kk", "hm", "hmm", "hmmm", "mm", "mmm",
        "thanks", "thank", "thx", "ty", "tysm", "thankyou", "noted", "theek", "thik", "accha",
        "acha", "achha", "haan", "han", "got", "done", "fine", "cool", "alright", "sure",
        "yes", "yep", "yup", "bye",
        "ठीक", "ओके", "धन्यवाद", "शुक्रिया", "अच्छा", "ઓકે", "આભાર", "ઠીક", "સારું",
    }
)
_ACK_EMOJI = frozenset("👍🙏😊😋😀🙂👌❤💖✅🤝😍🥰😄😁🙌💐🌸👏☺✨")
_VARIATION_AND_JOINERS = {"️": "", "‍": "", "​": ""}
_TOKEN_RE = re.compile(r"[a-z0-9ऀ-ॿ઀-૿]+")
# A question counts only when it is near the END of the bot's last message.
_QUESTION_TAIL_CHARS = 120


def _normalise(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).lower()
    for src, dst in _VARIATION_AND_JOINERS.items():
        text = text.replace(src, dst)
    return text


def is_pure_acknowledgement(text: str, last_assistant_text: str | None = None) -> bool:
    """True when ``text`` is only an acknowledgement and needs no reply.

    ``last_assistant_text`` is the bot's previous message: if it ended with a question, a bare
    "ok" is an ANSWER to it and must reach the normal pipeline.
    """
    if not text.strip():
        return False
    if "?" in text or "？" in text:
        return False
    if last_assistant_text is not None and "?" in last_assistant_text[-_QUESTION_TAIL_CHARS:]:
        return False
    normalised = _normalise(text)
    saw_emoji = any(ch in _ACK_EMOJI for ch in normalised)
    stripped = "".join(" " if ch in _ACK_EMOJI else ch for ch in normalised)
    tokens = _TOKEN_RE.findall(stripped)
    leftovers = re.sub(r"[\s.,!~*_\-]+", "", _TOKEN_RE.sub("", stripped))
    if leftovers:
        return False  # some other symbol/emoji we do not recognise: treat as content
    if not tokens:
        return saw_emoji
    if any(tok not in _ACK_TOKENS for tok in tokens):
        return False
    return any(tok in _CORE_TOKENS for tok in tokens) or saw_emoji
```

- [ ] **Step 4: Run to verify it passes**

Run: `python -m pytest tests/core/test_ack_detector.py -q`
Expected: PASS. If a parametrised case fails, adjust the token sets (not the test), keeping every "not acknowledgement" case green.

- [ ] **Step 5: Lint, types, compliance grep, commit**

```bash
ruff check app/core/ack_detector.py tests/core/test_ack_detector.py && mypy app/core/ack_detector.py
git add backend/app/core/ack_detector.py backend/tests/core/test_ack_detector.py
git commit -m "feat(core): add pure acknowledgement detector"
```

---

### Task 2: Extract the shared run_turn harness, then wire ack-suppression

**Files:**
- Create: `backend/tests/core/harness.py`
- Modify: `backend/tests/core/test_turn_batching_wiring.py` (lines 1-115: move constants, `_YieldingTime`, `_Harness`, `h` fixture, `_event` into harness; import them)
- Modify: `backend/app/core/conversation.py` (`_answer_batch`, after the `history_for` call at ~line 386)
- Test: `backend/tests/core/test_ack_suppression_wiring.py`

**Interfaces:**
- Consumes: `is_pure_acknowledgement(text, last_assistant_text)` (Task 1).
- Produces: `tests.core.harness` exporting `Harness` (the dataclass formerly `_Harness`), `event(text, message_id) -> InboundText` (formerly `_event`), `PHONE`, and the pytest fixture `h`. Later tasks import these.

- [ ] **Step 1: Refactor only (no behaviour change).** Create `backend/tests/core/harness.py` by moving lines 4-115 of `test_turn_batching_wiring.py` verbatim, renaming `_Harness` to `Harness` and `_event` to `event` (public names), keeping `PHONE`, `SENT_TS`, `_YieldingTime`, and the `h` fixture. In `test_turn_batching_wiring.py` replace the moved block with:

```python
from tests.core.harness import PHONE, Harness, event, h  # noqa: F401  (h is a fixture)
```
and rename remaining uses of `_Harness`/`_event` in that file to `Harness`/`event` (a mechanical search-and-replace; the `h: _Harness` annotations become `h: Harness`).

- [ ] **Step 2:** Run `python -m pytest tests/core/test_turn_batching_wiring.py -q`. Expected: same pass count as before the refactor. Commit: `git commit -m "test(core): extract shared run_turn harness"`.

- [ ] **Step 3: Write the failing test** `backend/tests/core/test_ack_suppression_wiring.py`

```python
from app.core import conversation as conv
from tests.core.harness import PHONE, Harness, event, h  # noqa: F401


async def test_pure_acknowledgement_gets_no_reply_and_no_agent_call(h: Harness) -> None:
    await conv.run_turn(h.c, event("Ok didi", "wamid.ack1"))
    assert h.sent == []
    assert h.contexts == []
    assert await h.unanswered() == []
    thread = await h.c.conversations.find_messages_by_user_id(PHONE, limit=10)
    assert [(m.role, m.content) for m in thread] == [("user", "Ok didi")]


async def test_emoji_only_message_gets_no_reply(h: Harness) -> None:
    await conv.run_turn(h.c, event("👍", "wamid.ack2"))
    assert h.sent == []
    assert h.contexts == []


async def test_ok_answering_a_bot_question_still_reaches_the_agent(h: Harness) -> None:
    cid = await h.conversation_id()
    await h.c.conversations.append_message(cid, "assistant", "Should I check your order?")
    await conv.run_turn(h.c, event("ok", "wamid.ack3"))
    assert len(h.contexts) == 1
    assert h.sent == ["reply1"]


async def test_real_message_is_not_suppressed(h: Harness) -> None:
    await conv.run_turn(h.c, event("where is my order", "wamid.ack4"))
    assert h.sent == ["reply1"]
```

- [ ] **Step 4:** Run `python -m pytest tests/core/test_ack_suppression_wiring.py -q`. Expected: first two FAIL (a reply is sent).

- [ ] **Step 5: Implement** in `backend/app/core/conversation.py`. Add the import `from app.core.ack_detector import is_pure_acknowledgement` with the other `app.core` imports, then in `_answer_batch` insert immediately after the `history = await history_for(...)` block (the `async with timed("load_history")` statement):

```python
    last_assistant = history[-1].content if history and history[-1].role == "assistant" else None
    if is_pure_acknowledgement(batch.text, last_assistant):
        # "ok" / "hm" / a thumbs-up: stored, marked answered, never replied to and never sent to
        # the LLM. Marked BEFORE returning True, per the coordinator's contract.
        try:
            await c.conversations.mark_answered(batch.ids)
        except Exception as exc:
            logger.warning(
                "ack batch not marked answered: conversation=%s type=%s",
                conversation_id, type(exc).__name__,
            )
            await record_event(c, KIND_TURN_FALLBACK, "batch_mark_failed")
            raise _BatchMarkFailedError from exc
        logger.info("pure acknowledgement not answered: conversation %s", conversation_id)
        return True
```

- [ ] **Step 6:** Run `python -m pytest tests/core -q`. Expected: all PASS. Then `ruff check app tests && mypy app`.
- [ ] **Step 7: Commit**

```bash
git add backend/app/core/conversation.py backend/tests/core/test_ack_suppression_wiring.py
git commit -m "feat(core): do not reply to pure acknowledgements"
```

---

### Task 3: Cancel-reason from our own records

**Files:**
- Create: `backend/app/core/cancel_source.py`
- Test: `backend/tests/core/test_cancel_source.py`
- Modify: `backend/app/agents/base.py` (`AgentContext`: add `cancel_notes`)
- Modify: `backend/app/agents/order_tracking.py` (`_SYSTEM_TEMPLATE`, `run`)
- Modify: `backend/app/core/conversation.py` (`_agent_reply`)
- Test: `backend/tests/agents/test_order_tracking.py` (append), `backend/tests/core/test_conversation.py` (append)

**Interfaces:**
- Consumes: `OrderActionEntry(order_gid, action, result, created_at)` from `app.store.base`; `AuthorizedOrder.order.gid/.name/.is_cancelled()`.
- Produces:
  - `cancel_notes_for(orders: Sequence[AuthorizedOrder], actions: Sequence[OrderActionEntry]) -> str | None`
  - `AgentContext.cancel_notes: str | None = None`

Only the customer's own Cancel-button tap is a known source (`order_actions` row with `action == "cancel_requested"`, `result == "ok"`). Shopify `cancelReason` is deferred (see Spec deviations).

- [ ] **Step 1: Write the failing test** `backend/tests/core/test_cancel_source.py`

```python
from app.core.cancel_source import cancel_notes_for
from app.shopify.models import AuthorizedOrder, Order
from app.store.base import OrderActionEntry

PHONE = "+918861661613"


def _auth(gid: str, name: str, cancelled: bool) -> AuthorizedOrder:
    order = Order(
        gid=gid, name=name, email=None, phone=PHONE, shipping_phone=None, billing_phone=None,
        financial_status="PENDING", fulfillment_status=None,
        cancelled_at="2026-12-06T16:41:00Z" if cancelled else None,
        tags=(), payment_gateway_names=("cash_on_delivery",), total=None, customer_locale=None,
    )
    return AuthorizedOrder(order=order, verified_phone=PHONE)


def _tap(gid: str, created_at: str | None = "2026-12-06T16:41:00+00:00") -> OrderActionEntry:
    return OrderActionEntry(
        order_gid=gid, action="cancel_requested", result="ok", created_at=created_at
    )


def test_customer_button_cancel_is_reported_with_the_date() -> None:
    notes = cancel_notes_for([_auth("g1", "tavas6026", True)], [_tap("g1")])
    assert notes is not None
    assert "tavas6026" in notes
    assert "own request" in notes
    assert "06 Dec 2026" in notes


def test_cancelled_order_with_no_record_says_reason_not_recorded() -> None:
    notes = cancel_notes_for([_auth("g1", "tavas6026", True)], [])
    assert notes is not None
    assert "not recorded" in notes
    assert "own request" not in notes


def test_active_order_gets_no_note() -> None:
    assert cancel_notes_for([_auth("g1", "tavas1111", False)], [_tap("g1")]) is None


def test_tap_for_another_order_is_not_attributed() -> None:
    notes = cancel_notes_for([_auth("g1", "tavas6026", True)], [_tap("g2")])
    assert notes is not None
    assert "own request" not in notes


def test_failed_tap_is_not_a_source() -> None:
    failed = OrderActionEntry(
        order_gid="g1", action="cancel_requested", result="error", created_at=None
    )
    notes = cancel_notes_for([_auth("g1", "tavas6026", True)], [failed])
    assert notes is not None
    assert "own request" not in notes


def test_missing_timestamp_omits_the_date_without_error() -> None:
    notes = cancel_notes_for([_auth("g1", "tavas6026", True)], [_tap("g1", None)])
    assert notes is not None
    assert "own request" in notes
```

- [ ] **Step 2:** Run `python -m pytest tests/core/test_cancel_source.py -q`. Expected: FAIL (`ModuleNotFoundError`).

- [ ] **Step 3: Implement** `backend/app/core/cancel_source.py`

```python
"""Why was this order cancelled? Answered ONLY from our own records, never guessed.

The one known source today is the customer's own Cancel Order button tap, recorded in
``order_actions``. A cancelled order with no such record has an unknown reason (staff/Shopify
cancels are not mirrored with a reason), and the agent is told to say so plainly instead of
handing the customer to a human.
"""

from collections.abc import Sequence
from datetime import datetime

from app.shopify.models import AuthorizedOrder
from app.store.base import OrderActionEntry


def _human_date(created_at: str | None) -> str | None:
    if not created_at:
        return None
    try:
        return datetime.fromisoformat(created_at.replace("Z", "+00:00")).strftime("%d %b %Y")
    except ValueError:
        return None


def _customer_tap_for(gid: str, actions: Sequence[OrderActionEntry]) -> OrderActionEntry | None:
    for action in actions:
        if action.order_gid == gid and action.action == "cancel_requested" and action.result == "ok":
            return action
    return None


def cancel_notes_for(
    orders: Sequence[AuthorizedOrder], actions: Sequence[OrderActionEntry]
) -> str | None:
    """Prompt lines about the cancellation reason of each cancelled order, or None if none."""
    lines: list[str] = []
    for authorized in orders:
        order = authorized.order
        if not order.is_cancelled():
            continue
        tap = _customer_tap_for(order.gid, actions)
        if tap is None:
            lines.append(
                f"- {order.name}: cancelled; the reason is not recorded in our system."
            )
            continue
        date = _human_date(tap.created_at)
        when = f" on {date}" if date else ""
        lines.append(
            f"- {order.name}: cancelled at the customer's own request, using the Cancel Order "
            f"button in this chat{when}."
        )
    if not lines:
        return None
    return "\n".join(lines)
```

- [ ] **Step 4:** Run `python -m pytest tests/core/test_cancel_source.py -q`. Expected: PASS.

- [ ] **Step 5: Context field.** In `backend/app/agents/base.py` add to `AgentContext` (after `exchange_requests`):

```python
    # Authoritative cancellation-reason lines built from our own records (order_tracking only).
    cancel_notes: str | None = None
```

- [ ] **Step 6: Failing agent test** (append to `backend/tests/agents/test_order_tracking.py`; reuse that file's existing helpers for building a context and a fake provider that captures the system prompt: copy the pattern of `test_unmatched_order_number_hint_is_rendered_into_the_prompt` in the same file):

```python
async def test_cancel_notes_are_rendered_into_the_prompt_and_neutralise_handoff() -> None:
    notes = "- tavas6026: cancelled at the customer's own request, using the Cancel Order button in this chat on 06 Dec 2026."
    prompt = await _captured_system_prompt(cancel_notes=notes)
    assert notes in prompt
    assert "keep 'handoff' false" in prompt
```
(`_captured_system_prompt(**context_overrides)` is a small local helper that builds the context exactly like the neighbouring test does and returns the system message passed to the fake provider; write it by extracting the neighbouring test's setup.)

- [ ] **Step 7:** Run it; expected FAIL. Then in `order_tracking.py` add to `_SYSTEM_TEMPLATE` directly after `{format_hint}`:

```
{cancel_notes}
```
and in `run()` build and pass it:

```python
    cancel_block = (
        "\nCancellation records from our own system (authoritative; relay them plainly). If the "
        "customer asks why an order was cancelled, state exactly what is recorded below. A "
        "recorded reason or an unrecorded reason is answering the customer: it is NOT the reply "
        "contract's case of 'genuinely cannot answer or resolve their request', so keep 'handoff' "
        "false for this question alone; only set 'handoff' to true if the customer explicitly asks "
        "to speak with a person. Never guess a reason that is not recorded.\n"
        f"{context.cancel_notes}\n"
        if context.cancel_notes
        else ""
    )
```
and `cancel_notes=cancel_block` in the `.format(...)` call.

- [ ] **Step 8: Wire in `conversation._agent_reply`.** After the `exchange` block, inside the `if intent in ("order_tracking", "exchange"):` branch add (guarded, order_tracking only):

```python
            if intent == "order_tracking" and any(o.order.is_cancelled() for o in orders):
                try:
                    actions = await c.ingest.find_order_actions_by_wa_ids(
                        list({phone or event.wa_id, event.wa_id, event.wa_id.lstrip("+")})
                    )
                    cancel_notes = cancel_notes_for(orders, actions)
                except Exception as exc:
                    logger.warning(
                        "cancel-source lookup failed for message %s: type=%s",
                        event.message_id, type(exc).__name__,
                    )
```
declare `cancel_notes: str | None = None` next to `exchange_requests`, import `from app.core.cancel_source import cancel_notes_for`, and pass `cancel_notes=cancel_notes` to `AgentContext(...)`.

- [ ] **Step 9: Failing integration test** (append to `tests/core/test_conversation.py`, modelled on `test_agent_reply_order_tracking_reads_from_mirror_not_shopify` at line 297 in the same file): a mirrored cancelled order plus `await ingest.record_order_action(gid, "cancel_requested", wa_id, None, "ok", None)`; assert the `AgentContext` captured by a monkeypatched `conv._run_agent` has `cancel_notes` containing `"own request"`. Run: expected FAIL before Step 8's wiring is complete, PASS after.

- [ ] **Step 10:** `python -m pytest -q && ruff check app tests && mypy app`. Commit:

```bash
git add backend/app backend/tests
git commit -m "feat(core): answer cancel reason from our own records"
```

---

## PHASE B — Cases (migration; owner gate before applying)

### Task 4: Fixed copy for the case acknowledgements

**Files:**
- Modify: `backend/app/channels/copy.py` (`_COPY`, append after `error_fallback`)
- Modify: `backend/tests/test_copy.py` (add keys to `ALL_KEYS`)

**Interfaces:** Produces copy keys `"case_opened"` and `"case_still_open"`, used via `copy_for(key, lang)`.

- [ ] **Step 1:** In `tests/test_copy.py` add after `PHASE5_KEYS`:

```python
CASE_KEYS = ("case_opened", "case_still_open")
```
and change `ALL_KEYS = KEYS + PHASE5_KEYS` to `ALL_KEYS = KEYS + PHASE5_KEYS + CASE_KEYS`. Add:

```python
def test_case_opened_promises_48_hours_in_every_language() -> None:
    from app.channels.copy import SUPPORTED_LANGUAGES, copy_for

    for lang in SUPPORTED_LANGUAGES:
        assert "48" in copy_for("case_opened", lang)
```
- [ ] **Step 2:** Run `python -m pytest tests/test_copy.py -q`. Expected: FAIL (`KeyError`).
- [ ] **Step 3:** Add to `_COPY`:

```python
    "case_opened": {
        "en": (
            "We are sorry for the trouble. Your concern has been passed to our support team, "
            "and you will get a reply here in this chat within 48 hours. "
            "Thank you for your patience."
        ),
        "hi": (
            "असुविधा के लिए हमें खेद है। आपकी समस्या हमारी सपोर्ट टीम को भेज दी गई है, "
            "और आपको इसी चैट में 48 घंटे के भीतर जवाब मिल जाएगा। आपके धैर्य के लिए धन्यवाद।"
        ),
        "hinglish": (
            "Hume is takleef ke liye khed hai. Aapki problem hamari support team ko bhej di "
            "gayi hai, aur aapko isi chat mein 48 ghante ke andar reply mil jayega. "
            "Aapke sabr ke liye dhanyawad."
        ),
        "gu": (
            "અસુવિધા માટે અમે દિલગીર છીએ. તમારી સમસ્યા અમારી સપોર્ટ ટીમને મોકલી દેવામાં આવી છે, "
            "અને તમને આ જ ચેટમાં 48 કલાકની અંદર જવાબ મળશે. તમારા ધીરજ બદલ આભાર."
        ),
    },
    "case_still_open": {
        "en": (
            "Your concern is still with our support team. We have not forgotten you and "
            "will reply here as soon as we can."
        ),
        "hi": (
            "आपकी समस्या अभी भी हमारी सपोर्ट टीम के पास है। हम आपको भूले नहीं हैं और "
            "जल्द से जल्द यहीं जवाब देंगे।"
        ),
        "hinglish": (
            "Aapki problem abhi bhi hamari support team ke paas hai. Hum aapko bhule nahi hain "
            "aur jaldi se jaldi yahin reply karenge."
        ),
        "gu": (
            "તમારી સમસ્યા હજી પણ અમારી સપોર્ટ ટીમ પાસે છે. અમે તમને ભૂલ્યા નથી અને "
            "બને તેટલી જલ્દી અહીં જ જવાબ આપીશું."
        ),
    },
```
- [ ] **Step 4:** Run `python -m pytest tests/test_copy.py -q` (PASS), `ruff check`. Commit: `git commit -m "feat(copy): add case acknowledgement copy"`.

---

### Task 5: Case models, triage, decision and alert logic (pure)

**Files:**
- Create: `backend/app/core/case_models.py`, `case_triage.py`, `case_flow.py`, `case_alerts.py`
- Test: `backend/tests/core/test_case_triage.py`, `test_case_flow.py`, `test_case_alerts.py`

**Interfaces (produced, exact):**

```python
# case_models.py
CaseCategory = Literal["damaged", "refund", "angry", "courier", "person_requested", "other", "manual"]
CaseUrgency = Literal["normal", "urgent"]
NotifyKind = Literal["alert", "1h", "4h", "36h"]
@dataclass(frozen=True)
class SupportCase:
    id: int; conversation_id: int; phone_e164: str
    category: CaseCategory; urgency: CaseUrgency; status: Literal["open", "resolved"]
    opened_at: datetime; awaiting_human_since: datetime | None
    last_customer_msg_at: datetime; last_human_reply_at: datetime | None
    last_ack_at: datetime | None; alert_sent_at: datetime | None
    reminder_1h_at: datetime | None; reminder_4h_at: datetime | None; reminder_36h_at: datetime | None
    resolved_at: datetime | None; resolved_by: str | None
# case_triage.py
def is_threat_language(text: str) -> bool
def categorize_case(text: str) -> CaseCategory
# case_flow.py
REACK_AFTER: timedelta = timedelta(hours=6)
@dataclass(frozen=True)
class ComplaintDecision: kind: Literal["open","reack","quiet"]; reply_text: str | None; category: CaseCategory; urgency: CaseUrgency
def decide_complaint(existing: SupportCase | None, now: datetime, language: str, text: str) -> ComplaintDecision
async def apply_complaint(cases: CaseStore, decision: ComplaintDecision, existing: SupportCase | None, conversation_id: int, phone_e164: str, now: datetime) -> SupportCase
# case_alerts.py
def open_alert_text(case: SupportCase) -> str
def reminder_text(case: SupportCase, kind: NotifyKind, now: datetime) -> str
def fallback_alert_text(phone: str) -> str
def due_notifications(case: SupportCase, now: datetime) -> list[NotifyKind]
```

`apply_complaint` depends on the `CaseStore` Protocol defined in Task 6; implement `case_flow.apply_complaint` in Task 6 Step 6 once the Protocol exists (the pure parts first).

- [ ] **Step 1: `case_models.py`** (no test needed; covered by consumers):

```python
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

CaseCategory = Literal[
    "damaged", "refund", "angry", "courier", "person_requested", "other", "manual"
]
CaseUrgency = Literal["normal", "urgent"]
CaseStatus = Literal["open", "resolved"]
NotifyKind = Literal["alert", "1h", "4h", "36h"]


@dataclass(frozen=True)
class SupportCase:
    id: int
    conversation_id: int
    phone_e164: str
    category: CaseCategory
    urgency: CaseUrgency
    status: CaseStatus
    opened_at: datetime
    awaiting_human_since: datetime | None
    last_customer_msg_at: datetime
    last_human_reply_at: datetime | None
    last_ack_at: datetime | None
    alert_sent_at: datetime | None
    reminder_1h_at: datetime | None
    reminder_4h_at: datetime | None
    reminder_36h_at: datetime | None
    resolved_at: datetime | None
    resolved_by: str | None
```

- [ ] **Step 2: Failing test** `tests/core/test_case_triage.py`

```python
import pytest

from app.core.case_triage import categorize_case, is_threat_language


@pytest.mark.parametrize(
    "text",
    [
        "I will not have to put on social media if I don't hear from you",
        "Very unprofessional site yours",
        "I will go to consumer court",
        "this is a scam, you cheated me",
        "Legal action will be taken",
        "dhokha kiya aapne",
    ],
)
def test_threat_language_detected(text: str) -> None:
    assert is_threat_language(text) is True


@pytest.mark.parametrize(
    "text", ["where is my order", "what is your refund policy", "ok thanks", "price?"]
)
def test_normal_messages_are_not_threats(text: str) -> None:
    assert is_threat_language(text) is False


@pytest.mark.parametrize(
    ("text", "category"),
    [
        ("you cheated me, social media pe daalunga", "angry"),
        ("I received a damaged kurta", "damaged"),
        ("the product is torn and defective", "damaged"),
        ("wrong item delivered", "damaged"),
        ("I want my money back, refund not received", "refund"),
        ("charged twice for the same order", "refund"),
        ("courier is not picked up, parcel lost", "courier"),
        ("order returned to origin again", "courier"),
        ("I want to talk to a human", "person_requested"),
        ("some other problem", "other"),
    ],
)
def test_categorize_case(text: str, category: str) -> None:
    assert categorize_case(text) == category
```

- [ ] **Step 3:** Run; expected FAIL. Implement `case_triage.py`:

```python
"""Deterministic keyword triage for support cases (labels + the threat flag).

The LLM decides WHETHER something needs a human (the shared handoff contract); this module only
labels the case and flags threat/abuse language so it can be marked URGENT. Conservative phrase
lists: a miss falls back to category "other", never to a wrong specific label.
"""

import unicodedata

from app.core.case_models import CaseCategory

_THREAT_PHRASES = (
    "social media", "consumer court", "consumer forum", "legal action", "lawyer", "police",
    "cheat", "scam", "fraud", "fake company", "unprofessional", "worst service", "report you",
    "dhokha", "dhokebaaz", "धोखा", "वकील",
)
_DAMAGED = ("damaged", "damage", "broken", "torn", "defective", "wrong item", "wrong product",
            "stained", "kharab", "faata", "फटा", "खराब")
_REFUND = ("refund", "money back", "charged twice", "double charged", "deducted", "paisa wapas",
           "पैसे वापस", "रिफंड")
_COURIER = ("courier", "not picked", "pickup", "pick up", "lost", "rto", "returned to origin",
            "returned to sender", "reship", "stuck", "not delivered", "parcel")
_PERSON = ("human", "real person", "talk to someone", "speak to someone", "agent", "customer care",
           "insaan", "manager")


def _norm(text: str) -> str:
    return unicodedata.normalize("NFKC", text).lower()


def _has(text: str, phrases: tuple[str, ...]) -> bool:
    return any(p in text for p in phrases)


def is_threat_language(text: str) -> bool:
    return _has(_norm(text), _THREAT_PHRASES)


def categorize_case(text: str) -> CaseCategory:
    t = _norm(text)
    if _has(t, _THREAT_PHRASES):
        return "angry"
    if _has(t, _DAMAGED):
        return "damaged"
    if _has(t, _REFUND):
        return "refund"
    if _has(t, _COURIER):
        return "courier"
    if _has(t, _PERSON):
        return "person_requested"
    return "other"
```
Run tests; adjust phrases (not tests) until green. Note "agent" is a substring of "management": acceptable risk, noted by the ordering (only reached on handoff).

- [ ] **Step 4: Failing test** `tests/core/test_case_alerts.py`

```python
from datetime import UTC, datetime, timedelta

from app.core.case_alerts import (
    due_notifications,
    fallback_alert_text,
    open_alert_text,
    reminder_text,
)
from app.core.case_models import SupportCase

T0 = datetime(2026, 12, 8, 10, 0, tzinfo=UTC)


def _case(**overrides: object) -> SupportCase:
    base: dict[str, object] = dict(
        id=1, conversation_id=7, phone_e164="+919821078882", category="courier",
        urgency="normal", status="open", opened_at=T0, awaiting_human_since=T0,
        last_customer_msg_at=T0, last_human_reply_at=None, last_ack_at=T0, alert_sent_at=T0,
        reminder_1h_at=None, reminder_4h_at=None, reminder_36h_at=None, resolved_at=None,
        resolved_by=None,
    )
    base.update(overrides)
    return SupportCase(**base)  # type: ignore[arg-type]


def test_nothing_due_before_four_hours_for_a_normal_case() -> None:
    assert due_notifications(_case(), T0 + timedelta(hours=3, minutes=59)) == []


def test_four_hour_reminder_due_for_a_normal_case() -> None:
    assert due_notifications(_case(), T0 + timedelta(hours=4)) == ["4h"]


def test_urgent_case_gets_a_one_hour_reminder() -> None:
    assert due_notifications(_case(urgency="urgent"), T0 + timedelta(hours=1)) == ["1h"]


def test_overdue_job_returns_every_missed_kind_in_order() -> None:
    assert due_notifications(_case(urgency="urgent"), T0 + timedelta(hours=40)) == [
        "1h", "4h", "36h",
    ]


def test_already_sent_reminders_are_not_due_again() -> None:
    sent = _case(reminder_4h_at=T0 + timedelta(hours=4))
    assert due_notifications(sent, T0 + timedelta(hours=5)) == []
    assert due_notifications(sent, T0 + timedelta(hours=36)) == ["36h"]


def test_no_reminders_once_a_human_replied() -> None:
    answered = _case(awaiting_human_since=None, last_human_reply_at=T0 + timedelta(hours=1))
    assert due_notifications(answered, T0 + timedelta(hours=50)) == []


def test_no_reminders_for_a_resolved_case() -> None:
    assert due_notifications(_case(status="resolved"), T0 + timedelta(hours=50)) == []


def test_open_alert_text_flags_urgent_and_has_no_newlines() -> None:
    text = open_alert_text(_case(urgency="urgent", category="angry"))
    assert text.startswith("URGENT")
    assert "+919821078882" in text
    assert "\n" not in text


def test_reminder_text_states_the_wait() -> None:
    text = reminder_text(_case(), "4h", T0 + timedelta(hours=4, minutes=5))
    assert "4h" in text
    assert "+919821078882" in text
    assert "48" in text


def test_fallback_alert_text_names_the_phone() -> None:
    assert "+919821078882" in fallback_alert_text("+919821078882")
```

- [ ] **Step 5:** Run; expected FAIL. Implement `case_alerts.py`:

```python
"""Pure owner-alert text and reminder schedule for support cases.

Texts go through ``send_ops_alert`` (approved ``ops_alert_v2`` UTILITY template, one body variable):
single line, plain text, no emojis, no customer message content, only category + phone + wait.
"""

from datetime import datetime, timedelta

from app.core.case_models import NotifyKind, SupportCase

PROMISE_HOURS = 48

_CATEGORY_LABEL = {
    "damaged": "damaged or wrong item",
    "refund": "refund or payment issue",
    "angry": "angry or threat language",
    "courier": "courier failure",
    "person_requested": "customer asked for a person",
    "other": "needs a human",
    "manual": "manual follow-up",
}
_NORMAL_SCHEDULE: tuple[tuple[NotifyKind, timedelta], ...] = (
    ("4h", timedelta(hours=4)),
    ("36h", timedelta(hours=36)),
)
_URGENT_SCHEDULE: tuple[tuple[NotifyKind, timedelta], ...] = (
    ("1h", timedelta(hours=1)),
    ("4h", timedelta(hours=4)),
    ("36h", timedelta(hours=36)),
)


def _prefix(case: SupportCase) -> str:
    return "URGENT: " if case.urgency == "urgent" else ""


def open_alert_text(case: SupportCase) -> str:
    return (
        f"{_prefix(case)}New customer case ({_CATEGORY_LABEL[case.category]}) from "
        f"{case.phone_e164}. Please answer them in the admin chat panel; the customer was "
        f"promised a reply within {PROMISE_HOURS} hours."
    )


def reminder_text(case: SupportCase, kind: NotifyKind, now: datetime) -> str:
    return (
        f"{_prefix(case)}Reminder ({kind}): the case from {case.phone_e164} "
        f"({_CATEGORY_LABEL[case.category]}) is still waiting for a human reply. "
        f"The customer was promised a reply within {PROMISE_HOURS} hours."
    )


def fallback_alert_text(phone: str) -> str:
    return (
        f"A customer ({phone}) needs a human reply. Case tracking is unavailable, so the AI "
        f"is paused for this chat for 24 hours. Please answer them in the admin chat panel."
    )


def due_notifications(case: SupportCase, now: datetime) -> list[NotifyKind]:
    """Reminder kinds that are due and not yet sent, in order. Empty once a human replied."""
    if case.status != "open" or case.awaiting_human_since is None:
        return []
    waited = now - case.awaiting_human_since
    schedule = _URGENT_SCHEDULE if case.urgency == "urgent" else _NORMAL_SCHEDULE
    sent = {"1h": case.reminder_1h_at, "4h": case.reminder_4h_at, "36h": case.reminder_36h_at}
    return [kind for kind, after in schedule if waited >= after and sent[kind] is None]
```
Run tests; PASS. Note: `reminder_text`'s `now` argument is unused by design today; remove the parameter if ruff flags `ARG001`, updating the test call.

- [ ] **Step 6: Failing test** `tests/core/test_case_flow.py` (pure decisions only):

```python
from datetime import UTC, datetime, timedelta

from app.core.case_flow import REACK_AFTER, decide_complaint
from app.core.case_models import SupportCase

NOW = datetime(2026, 12, 8, 10, 0, tzinfo=UTC)


def _case(last_ack_at: datetime | None) -> SupportCase:
    return SupportCase(
        id=1, conversation_id=7, phone_e164="+919821078882", category="courier",
        urgency="normal", status="open", opened_at=NOW - timedelta(days=1),
        awaiting_human_since=NOW - timedelta(hours=2), last_customer_msg_at=NOW,
        last_human_reply_at=None, last_ack_at=last_ack_at, alert_sent_at=NOW,
        reminder_1h_at=None, reminder_4h_at=None, reminder_36h_at=None, resolved_at=None,
        resolved_by=None,
    )


def test_first_complaint_opens_a_case_with_the_full_ack() -> None:
    d = decide_complaint(None, NOW, "en", "the courier lost my parcel")
    assert d.kind == "open"
    assert d.category == "courier"
    assert d.urgency == "normal"
    assert d.reply_text is not None and "48 hours" in d.reply_text


def test_threat_language_opens_an_urgent_case() -> None:
    d = decide_complaint(None, NOW, "en", "I will go to social media")
    assert d.urgency == "urgent"
    assert d.category == "angry"


def test_burst_follow_up_inside_six_hours_is_quiet() -> None:
    d = decide_complaint(_case(NOW - timedelta(minutes=10)), NOW, "en", "hello??")
    assert d.kind == "quiet"
    assert d.reply_text is None


def test_follow_up_after_six_hours_gets_the_short_reack() -> None:
    d = decide_complaint(_case(NOW - REACK_AFTER), NOW, "en", "any update")
    assert d.kind == "reack"
    assert d.reply_text is not None and "still with our support team" in d.reply_text


def test_never_acked_open_case_gets_the_reack() -> None:
    d = decide_complaint(_case(None), NOW, "en", "any update")
    assert d.kind == "reack"


def test_reply_language_follows_the_configured_language() -> None:
    d = decide_complaint(None, NOW, "hinglish", "parcel lost")
    assert d.reply_text is not None and "48 ghante" in d.reply_text
```
- [ ] **Step 7:** Run; FAIL. Implement the pure part of `case_flow.py` (add `apply_complaint` in Task 6 Step 5):

```python
"""Decide how the bot responds to a complaint message, then record it on the case.

``decide_complaint`` is pure (no I/O) so the ack rule is unit-testable: one full ack when a case
opens, silence for the rest of a burst, one short re-ack when the customer writes again 6+ hours
after the last ack.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

from app.channels.copy import copy_for
from app.core.case_models import CaseCategory, CaseUrgency, SupportCase
from app.core.case_triage import categorize_case, is_threat_language

REACK_AFTER = timedelta(hours=6)


@dataclass(frozen=True)
class ComplaintDecision:
    kind: Literal["open", "reack", "quiet"]
    reply_text: str | None
    category: CaseCategory
    urgency: CaseUrgency


def decide_complaint(
    existing: SupportCase | None, now: datetime, language: str, text: str
) -> ComplaintDecision:
    if existing is None:
        category = categorize_case(text)
        urgency: CaseUrgency = (
            "urgent" if category == "angry" or is_threat_language(text) else "normal"
        )
        return ComplaintDecision("open", copy_for("case_opened", language), category, urgency)
    if existing.last_ack_at is None or now - existing.last_ack_at >= REACK_AFTER:
        return ComplaintDecision(
            "reack", copy_for("case_still_open", language), existing.category, existing.urgency
        )
    return ComplaintDecision("quiet", None, existing.category, existing.urgency)
```
Run tests; PASS.

- [ ] **Step 8:** `ruff check app tests && mypy app`. Commit:

```bash
git add backend/app/core backend/tests/core
git commit -m "feat(core): add pure case triage, decision and alert logic"
```

---

### Task 6: CaseStore Protocol and in-memory implementation

**Files:**
- Modify: `backend/app/store/base.py` (append Protocol), `backend/app/store/memory.py` (append `InMemoryCaseStore`), `backend/app/deps.py`
- Modify: `backend/app/core/case_flow.py` (add `apply_complaint`)
- Test: `backend/tests/store/test_case_store.py`

**Interfaces (produced, exact):**

```python
class CaseStore(Protocol):
    async def open_case(self, conversation_id: int, phone_e164: str, category: CaseCategory,
                        urgency: CaseUrgency, now: datetime) -> tuple[SupportCase, bool]: ...
    async def get_open(self, conversation_id: int) -> SupportCase | None: ...
    async def touch_customer(self, case_id: int, now: datetime, *, complaint: bool) -> None: ...
    async def mark_acked(self, case_id: int, now: datetime) -> None: ...
    async def record_human_reply(self, conversation_id: int, phone_e164: str, now: datetime) -> None: ...
    async def claim_notification(self, case_id: int, kind: NotifyKind, now: datetime) -> bool: ...
    async def release_notification(self, case_id: int, kind: NotifyKind) -> None: ...
    async def list_open(self) -> list[SupportCase]: ...
    async def resolve(self, case_id: int, now: datetime, by: str) -> None: ...
    async def resolve_open_for_conversation(self, conversation_id: int, now: datetime, by: str) -> bool: ...
    async def delete_by_phone(self, phone_e164: str) -> int: ...
```
Semantics (the store tests pin these, in-memory AND Postgres must match):
- `open_case`: if an open case exists for the conversation, return `(existing, False)`; else create with `awaiting_human_since=now`, `last_customer_msg_at=now`, no ack/alert/reminders, return `(new, True)`.
- `touch_customer(complaint=False)`: only sets `last_customer_msg_at=now`. `complaint=True`: also, if `awaiting_human_since is None`, set it to `now` and clear `reminder_1h/4h/36h_at`. No-op on a resolved/missing case.
- `record_human_reply`: open case exists → `last_human_reply_at=now`, `awaiting_human_since=None`; none exists → create an open case with category `"manual"`, urgency `"normal"`, `last_human_reply_at=now`, `awaiting_human_since=None`, `alert_sent_at=now` (so no alert fires), `last_customer_msg_at=now`.
- `claim_notification`: atomically sets the column for `kind` (`alert`→`alert_sent_at`, `1h`→`reminder_1h_at`, etc.) only if it is NULL and the case is open; returns True iff this call set it. `release_notification` sets it back to NULL.
- `resolve`: status `resolved`, `resolved_at=now`, `resolved_by=by`. `resolve_open_for_conversation` returns True iff an open case was resolved.
- `delete_by_phone`: removes every case for that `phone_e164`, returns the row count.

- [ ] **Step 1: Failing tests** `backend/tests/store/test_case_store.py`, parametrised over implementations so the Postgres variant (Task 7) reuses them:

```python
from datetime import UTC, datetime, timedelta

import pytest

from app.store.memory import InMemoryCaseStore

T0 = datetime(2026, 12, 8, 10, 0, tzinfo=UTC)
PHONE = "+919821078882"


@pytest.fixture
def store() -> InMemoryCaseStore:
    return InMemoryCaseStore()


async def test_open_case_is_idempotent_per_conversation(store: InMemoryCaseStore) -> None:
    first, created1 = await store.open_case(7, PHONE, "courier", "normal", T0)
    second, created2 = await store.open_case(7, PHONE, "angry", "urgent", T0 + timedelta(hours=1))
    assert created1 is True and created2 is False
    assert second.id == first.id
    assert second.category == "courier"


async def test_new_case_awaits_a_human_from_the_moment_it_opens(store: InMemoryCaseStore) -> None:
    case, _ = await store.open_case(7, PHONE, "damaged", "normal", T0)
    assert case.awaiting_human_since == T0
    assert case.last_ack_at is None and case.alert_sent_at is None


async def test_human_reply_stops_awaiting_and_follow_up_complaint_restarts_it(
    store: InMemoryCaseStore,
) -> None:
    case, _ = await store.open_case(7, PHONE, "courier", "normal", T0)
    await store.claim_notification(case.id, "4h", T0 + timedelta(hours=4))
    await store.record_human_reply(7, PHONE, T0 + timedelta(hours=5))
    replied = await store.get_open(7)
    assert replied is not None
    assert replied.awaiting_human_since is None
    assert replied.last_human_reply_at == T0 + timedelta(hours=5)
    await store.touch_customer(case.id, T0 + timedelta(hours=20), complaint=True)
    again = await store.get_open(7)
    assert again is not None
    assert again.awaiting_human_since == T0 + timedelta(hours=20)
    assert again.reminder_4h_at is None  # flags reset for the new wait


async def test_non_complaint_touch_only_moves_last_customer_msg(store: InMemoryCaseStore) -> None:
    case, _ = await store.open_case(7, PHONE, "courier", "normal", T0)
    await store.record_human_reply(7, PHONE, T0 + timedelta(hours=1))
    await store.touch_customer(case.id, T0 + timedelta(hours=2), complaint=False)
    got = await store.get_open(7)
    assert got is not None
    assert got.awaiting_human_since is None
    assert got.last_customer_msg_at == T0 + timedelta(hours=2)


async def test_human_reply_without_a_case_opens_a_manual_case(store: InMemoryCaseStore) -> None:
    await store.record_human_reply(9, PHONE, T0)
    case = await store.get_open(9)
    assert case is not None
    assert case.category == "manual"
    assert case.awaiting_human_since is None
    assert case.alert_sent_at == T0


async def test_claim_notification_is_single_shot_and_releasable(store: InMemoryCaseStore) -> None:
    case, _ = await store.open_case(7, PHONE, "courier", "normal", T0)
    assert await store.claim_notification(case.id, "alert", T0) is True
    assert await store.claim_notification(case.id, "alert", T0) is False
    await store.release_notification(case.id, "alert")
    assert await store.claim_notification(case.id, "alert", T0) is True


async def test_resolve_closes_the_case_and_allows_a_new_one(store: InMemoryCaseStore) -> None:
    case, _ = await store.open_case(7, PHONE, "courier", "normal", T0)
    assert await store.resolve_open_for_conversation(7, T0 + timedelta(hours=2), "admin") is True
    assert await store.get_open(7) is None
    assert await store.claim_notification(case.id, "4h", T0) is False  # resolved: no claims
    _, created = await store.open_case(7, PHONE, "refund", "normal", T0 + timedelta(days=1))
    assert created is True
    assert await store.resolve_open_for_conversation(8, T0, "admin") is False


async def test_list_open_excludes_resolved_and_delete_by_phone_removes_all(
    store: InMemoryCaseStore,
) -> None:
    a, _ = await store.open_case(1, PHONE, "courier", "normal", T0)
    await store.open_case(2, "+910000000000", "refund", "normal", T0)
    await store.resolve(a.id, T0, "auto")
    assert [c.conversation_id for c in await store.list_open()] == [2]
    assert await store.delete_by_phone(PHONE) == 1
    assert await store.delete_by_phone(PHONE) == 0
```
- [ ] **Step 2:** Run; FAIL (`ImportError: InMemoryCaseStore`).
- [ ] **Step 3: Protocol.** Append to `backend/app/store/base.py` (add imports `from app.core.case_models import CaseCategory, CaseUrgency, NotifyKind, SupportCase` alongside the existing `app.core.exchange_models` import) the `CaseStore` Protocol exactly as in "Interfaces" above, preceded by the docstring `"""Open support cases (a customer waiting for a human)."""`.
- [ ] **Step 4: In-memory implementation.** Append `InMemoryCaseStore` to `backend/app/store/memory.py`. State: `self._cases: dict[int, SupportCase]`, `self._next_id = 1`. Use `dataclasses.replace` for every mutation (the dataclass is frozen). Column map:

```python
_NOTIFY_FIELD: dict[str, str] = {
    "alert": "alert_sent_at", "1h": "reminder_1h_at", "4h": "reminder_4h_at",
    "36h": "reminder_36h_at",
}
```
`claim_notification`: look up the case; return False if missing, not `status == "open"`, or the field is already set; else `replace(case, **{field: now})` and return True. `release_notification`: `replace(case, **{field: None})`. `open_case` creates `SupportCase(id=self._next_id, conversation_id=..., phone_e164=..., category=..., urgency=..., status="open", opened_at=now, awaiting_human_since=now, last_customer_msg_at=now, last_human_reply_at=None, last_ack_at=None, alert_sent_at=None, reminder_1h_at=None, reminder_4h_at=None, reminder_36h_at=None, resolved_at=None, resolved_by=None)`. `get_open` scans for `status == "open"` and matching `conversation_id`. Implement every other method per the semantics list. Keep each method small; no I/O.
- [ ] **Step 5: `apply_complaint`.** Append to `backend/app/core/case_flow.py` (add `from app.store.base import CaseStore`? NO: core must not import store. Declare a local Protocol in `case_flow.py` with the three methods it needs: `open_case`, `touch_customer`, `mark_acked`; `CaseStore` satisfies it structurally, same pattern as `TrackingStore` in `order_tracking.py`):

```python
class _ComplaintStore(Protocol):
    async def open_case(self, conversation_id: int, phone_e164: str, category: CaseCategory,
                        urgency: CaseUrgency, now: datetime) -> tuple[SupportCase, bool]: ...
    async def touch_customer(self, case_id: int, now: datetime, *, complaint: bool) -> None: ...
    async def mark_acked(self, case_id: int, now: datetime) -> None: ...


async def apply_complaint(
    cases: _ComplaintStore,
    decision: ComplaintDecision,
    existing: SupportCase | None,
    conversation_id: int,
    phone_e164: str,
    now: datetime,
) -> tuple[SupportCase, bool]:
    """Record the complaint on the case. Returns ``(case, newly_opened)``.

    Called only AFTER the reply was persisted and the batch marked answered, so a failed persist
    never leaves a case open for a conversation the customer never got a reply on.
    """
    if decision.kind == "open":
        case, created = await cases.open_case(
            conversation_id, phone_e164, decision.category, decision.urgency, now
        )
        await cases.mark_acked(case.id, now)
        return case, created
    assert existing is not None  # "reack"/"quiet" are only decided for an existing case
    await cases.touch_customer(existing.id, now, complaint=True)
    if decision.kind == "reack":
        await cases.mark_acked(existing.id, now)
    return existing, False
```
Replace the `assert` with an explicit `if existing is None: raise ValueError("...")` if ruff's `S101` is enabled in this repo's config.
- [ ] **Step 6: Add tests for `apply_complaint`** to `tests/core/test_case_flow.py` using `InMemoryCaseStore`: open path returns `(case, True)` with `last_ack_at == now`; quiet path leaves `last_ack_at` unchanged but moves `awaiting_human_since` after a human reply; reack path updates `last_ack_at`.
- [ ] **Step 7: Container.** In `backend/app/deps.py` add `CaseStore` to the `app.store.base` import, `InMemoryCaseStore` to the memory import, a `cases: CaseStore = field(default_factory=InMemoryCaseStore)` Container field (after `health`), and in `get_container()` leave `cases` as the in-memory default for now; Task 7 swaps in Postgres when `DATABASE_URL` is set.
- [ ] **Step 8:** `python -m pytest -q && ruff check app tests && mypy app`. Commit:

```bash
git add backend/app backend/tests
git commit -m "feat(store): add CaseStore protocol and in-memory implementation"
```

---

### Task 7: Postgres CaseStore, schema, erasure (OWNER GATE before applying)

**Files:**
- Modify: `backend/app/store/schema.sql` (append), `backend/app/store/postgres.py` (append `PostgresCaseStore`; add `support_cases` delete to `PostgresIngestStore.delete_by_phone`), `backend/app/deps.py`
- Test: `backend/tests/store/test_case_store_pg.py` (skips without `TEST_DATABASE_URL`, mirroring `tests/store/test_chat_reads_pg.py`)

**Interfaces:** Consumes `CaseStore` (Task 6). Produces `PostgresCaseStore(pool)`.

- [ ] **Step 1: Schema.** Append to `backend/app/store/schema.sql` (idempotent, like its neighbours):

```sql
-- Support cases (2026-12-08): a customer waiting for a human. Replaces the blanket 24h AI pause
-- for handoffs. One OPEN case per conversation (partial unique index). RLS on, no policies:
-- reached only by the service role, like every sibling table.
CREATE TABLE IF NOT EXISTS support_cases (
    id                   bigserial PRIMARY KEY,
    conversation_id      bigint NOT NULL REFERENCES conversations (id),
    phone_e164           text NOT NULL,
    category             text NOT NULL,
    urgency              text NOT NULL DEFAULT 'normal',
    status               text NOT NULL DEFAULT 'open',
    opened_at            timestamptz NOT NULL,
    awaiting_human_since timestamptz,
    last_customer_msg_at timestamptz NOT NULL,
    last_human_reply_at  timestamptz,
    last_ack_at          timestamptz,
    alert_sent_at        timestamptz,
    reminder_1h_at       timestamptz,
    reminder_4h_at       timestamptz,
    reminder_36h_at      timestamptz,
    resolved_at          timestamptz,
    resolved_by          text
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_support_cases_one_open
    ON support_cases (conversation_id) WHERE status = 'open';
CREATE INDEX IF NOT EXISTS idx_support_cases_open_waiting
    ON support_cases (awaiting_human_since) WHERE status = 'open';
ALTER TABLE support_cases ENABLE ROW LEVEL SECURITY;
```

- [ ] **Step 2: Failing PG tests.** Create `tests/store/test_case_store_pg.py` that re-runs the exact scenarios of `test_case_store.py` against `PostgresCaseStore`. Copy the skip/fixture pattern (pool creation, `TEST_DATABASE_URL` skip, schema apply, per-test cleanup of `support_cases`/`conversations`) from `tests/store/test_chat_reads_pg.py`; each scenario creates its conversation row via `PostgresConversationStore.get_or_create(phone)` because of the FK. Without `TEST_DATABASE_URL` these skip (as the existing 95 PG tests do).

- [ ] **Step 3: Implement `PostgresCaseStore`** (append to `postgres.py`; follow the neighbouring stores' `self._pool.acquire()` pattern). Use a module-level constant mapping for the column names (never interpolate caller input):

```python
_CASE_COLUMNS = (
    "id, conversation_id, phone_e164, category, urgency, status, opened_at, "
    "awaiting_human_since, last_customer_msg_at, last_human_reply_at, last_ack_at, "
    "alert_sent_at, reminder_1h_at, reminder_4h_at, reminder_36h_at, resolved_at, resolved_by"
)
_NOTIFY_COLUMN: dict[str, str] = {
    "alert": "alert_sent_at", "1h": "reminder_1h_at", "4h": "reminder_4h_at",
    "36h": "reminder_36h_at",
}


def _case_from_row(row: asyncpg.Record) -> SupportCase:
    return SupportCase(**{key: row[key] for key in row.keys()})  # columns == dataclass fields
```
Key statements:

```python
# open_case: insert, relying on the partial unique index for idempotency
INSERT INTO support_cases (conversation_id, phone_e164, category, urgency, status, opened_at,
    awaiting_human_since, last_customer_msg_at)
VALUES ($1, $2, $3, $4, 'open', $5, $5, $5)
ON CONFLICT (conversation_id) WHERE status = 'open' DO NOTHING
RETURNING {_CASE_COLUMNS}
-- if no row returned: SELECT {_CASE_COLUMNS} FROM support_cases WHERE conversation_id=$1 AND status='open'
-- return (case, created) with created = row was returned by the INSERT.

# claim_notification (atomic single-shot)
UPDATE support_cases SET {col} = $2 WHERE id = $1 AND status = 'open' AND {col} IS NULL RETURNING id
-- True iff a row came back.

# touch_customer(complaint=True)
UPDATE support_cases SET last_customer_msg_at = $2,
    reminder_1h_at = CASE WHEN awaiting_human_since IS NULL THEN NULL ELSE reminder_1h_at END,
    reminder_4h_at = CASE WHEN awaiting_human_since IS NULL THEN NULL ELSE reminder_4h_at END,
    reminder_36h_at = CASE WHEN awaiting_human_since IS NULL THEN NULL ELSE reminder_36h_at END,
    awaiting_human_since = COALESCE(awaiting_human_since, $2)
WHERE id = $1 AND status = 'open'
-- (complaint=False: only SET last_customer_msg_at = $2)

# record_human_reply: UPDATE ... SET last_human_reply_at=$3, awaiting_human_since=NULL
#   WHERE conversation_id=$1 AND status='open'; if 0 rows updated, INSERT a 'manual' case
#   (category 'manual', urgency 'normal', alert_sent_at=$3, last_human_reply_at=$3,
#    awaiting_human_since NULL, last_customer_msg_at=$3) with the same ON CONFLICT DO NOTHING.
```
(`{col}` is only ever taken from `_NOTIFY_COLUMN`, a closed mapping, so the f-string is injection-safe; add a `KeyError`-style guard if `kind` is not in the mapping.)

- [ ] **Step 4: DPDP erasure.** In `PostgresIngestStore.delete_by_phone`, add inside the existing transaction, BEFORE the `conversations` delete: `DELETE FROM support_cases WHERE phone_e164 = $1` (use the same bound phone variable the neighbouring statements use). Add the count to the existing `DeletionResult` only if that dataclass is extended elsewhere for other tables; otherwise leave counts untouched (YAGNI). Add a test to `tests/store/test_ingest_store.py` or the PG erasure test file that a case row is gone after `delete_by_phone` (skips without PG).
- [ ] **Step 5: Container.** In `deps.get_container()` under `if settings.database_url:` add `cases: CaseStore = PostgresCaseStore(pool)`; in the `else` branch `cases = InMemoryCaseStore()`; pass `cases=cases` to `Container(...)`.
- [ ] **Step 6:** `python -m pytest -q && ruff check app tests && mypy app` (PG tests skip). Commit:

```bash
git add backend/app backend/tests
git commit -m "feat(store): add Postgres support_cases store and schema"
```
- [ ] **Step 7: OWNER GATE (do not skip, do not automate).** STOP and ask the owner to apply the schema to production BEFORE any push: `python -m scripts.apply_schema` (owner-run per error_learnings 2026-08-21), then verify with `SELECT column_name FROM information_schema.columns WHERE table_name='support_cases';` (expect 17 columns). Record the confirmation in `_pipeline_status.md`.

---

### Task 8: Conversation flow: open the case, ack rule, AI keeps answering facts

**Files:**
- Modify: `backend/app/agents/base.py` (`AgentContext.open_case`, `CASE_HINT`, `personality_for`, `HANDOFF_JSON_CONTRACT`)
- Modify: `backend/app/core/conversation.py` (`_answer_batch`, `_agent_reply`, `_alert_owner`, constants)
- Modify: `backend/tests/core/test_turn_batching_wiring.py` (5 handoff tests, listed below)
- Test: `backend/tests/core/test_case_wiring.py`, `backend/tests/agents/test_base.py` (append)

**Interfaces:**
- Consumes: `decide_complaint`/`apply_complaint` (Task 5/6), `CaseStore` via `c.cases`, `open_alert_text`/`fallback_alert_text` (Task 5), `send_ops_alert` from `app.channels.whatsapp_sender`.
- Produces: `AgentContext.open_case: bool = False`; `CASE_HINT: str`.

- [ ] **Step 1: Failing agent-prompt tests** (append to `tests/agents/test_base.py`, or create it if absent, following the existing `personality_for` tests):

```python
def test_personality_adds_the_case_hint_only_when_a_case_is_open() -> None:
    open_ctx = _context(open_case=True)   # reuse the file's existing context builder
    closed_ctx = _context(open_case=False)
    assert "support case is already open" in personality_for(open_ctx)
    assert "support case is already open" not in personality_for(closed_ctx)


def test_handoff_contract_lists_the_always_human_situations() -> None:
    for phrase in ("damaged", "refund", "courier", "legal action"):
        assert phrase in HANDOFF_JSON_CONTRACT
```
- [ ] **Step 2:** Run; FAIL. In `agents/base.py` add the field `open_case: bool = False` to `AgentContext`, the constant, and the personality hook:

```python
CASE_HINT = (
    "A support case is already open for this customer: a human teammate is handling their "
    "complaint and will reply here within 48 hours. Answer factual questions (order tracking, "
    "policies, products, cancellation reason) normally and keep 'handoff' false for them. If the "
    "customer raises or continues the complaint itself, or asks for a refund, replacement or "
    "compensation, do not promise or decide anything: set 'handoff' to true and keep the reply "
    "to one short sentence."
)
```
in `personality_for`, after the VIP hint: `if context.open_case: parts.append(CASE_HINT)`. In `HANDOFF_JSON_CONTRACT` replace the first sentence's two cases with four:

```python
HANDOFF_JSON_CONTRACT = """Only offer to connect the customer with the team in these cases: the \
customer explicitly asks to speak with a human, person, agent, or team member; OR the customer \
reports a damaged, defective or wrong item they received; OR a refund or payment dispute; OR a \
parcel the courier failed to deliver, pick up or return (for example after a reship); OR the \
customer is angry, abusive, or threatens to post publicly or take legal action; OR you genuinely \
cannot answer or resolve their request with what you know. In those cases -- and only those \
-- tell the customer you are connecting them with the team AND set "handoff" to true; that \
promise and this flag must always go together, because the flag is what actually brings a \
teammate into this chat. Do NOT offer to connect them, and do NOT set "handoff" to true, merely \
because one exact detail is missing from an otherwise complete, useful answer. Set "handoff" to \
false on every reply you handle yourself.

Respond with STRICT JSON only, no other text:
{"reply": "<your reply to the customer>", "handoff": <true or false>}"""
```
Run the new tests (PASS) and the whole `tests/agents` suite (existing contract-text assertions in `tests/agents/*` may pin the old sentence; update those assertions to the new wording only, and note it in the commit).

- [ ] **Step 3: Failing flow tests** `backend/tests/core/test_case_wiring.py`:

```python
from datetime import UTC, datetime, timedelta

from app.agents.base import AgentReply
from app.core import conversation as conv
from tests.core.harness import PHONE, Harness, event, h  # noqa: F401
```
Write the file so that each test first monkeypatches `conv.send_ops_alert` to append to a local list (signature `(http, cfg, to, text, timeout=10.0) -> SendResult(ok=True, status_code=200, wamid="wamid.ops", error=None)`) and sets `controls.owner_alert_number="+919925491610"` via `save_controls(h.c.config, AdminControls(send_mode="live", owner_alert_number="+919925491610"))`. Tests (names and assertions are the contract):

1. `test_handoff_opens_a_case_sends_the_fixed_ack_and_alerts_the_owner`: `h.replies=[AgentReply("LLM text", handoff=True)]`; one turn "my courier lost the parcel". Assert `h.sent == [copy_for("case_opened","en")]` (the LLM text is NOT sent); `await h.c.cases.get_open(cid)` is not None with `category=="courier"`, `last_ack_at` set; `get_paused_until(cid) is None` (no blanket pause); exactly one ops alert whose text starts with `"New customer case"`; `alert_sent_at` set.
2. `test_threat_language_opens_an_urgent_case_even_if_the_llm_did_not_hand_off`: `AgentReply("fine", handoff=False)` with text "I will put this on social media"; assert case urgency `"urgent"`, alert text starts with `"URGENT"`.
3. `test_second_complaint_in_a_burst_after_the_ack_is_silent`: open a case via the first turn, then a second turn with `AgentReply("x", handoff=True)`; assert `h.sent` still has exactly 1 message; the second batch is marked answered (`await h.unanswered() == []`); no second assistant row.
4. `test_complaint_six_hours_later_gets_the_short_reack`: open a case, then set `last_ack_at` back 7 hours directly through the in-memory store (`dataclasses.replace` on `h.c.cases._cases[id]`), turn with handoff=True; assert the second sent message equals `copy_for("case_still_open","en")` and no new ops alert.
5. `test_fact_question_during_an_open_case_gets_a_normal_ai_reply`: open case, then `AgentReply("Your parcel is in transit", handoff=False)`; assert it is sent, `h.contexts[-1].open_case is True`, and `last_customer_msg_at` advanced.
6. `test_ai_keeps_answering_after_a_human_reply`: open case, `await h.c.cases.record_human_reply(cid, PHONE, now)`, then a fact question gets a normal reply (no pause).
7. `test_case_store_failure_falls_back_to_the_legacy_24h_pause_and_still_alerts`: monkeypatch `h.c.cases.open_case` to raise `RuntimeError`; with `handoff=True`; assert the agent's own reply is sent, `get_paused_until(cid)` is set about 24h ahead, and the ops alert text equals `fallback_alert_text(PHONE)`.
8. `test_get_open_failure_does_not_break_the_turn`: monkeypatch `h.c.cases.get_open` to raise; a normal message still gets its reply.
9. `test_failed_persist_with_handoff_opens_no_case`: replicate the existing `test_persist_failure_with_handoff_does_not_pause_the_conversation` setup; assert `get_open(cid) is None` and no alert.
10. `test_kill_switch_off_mid_turn_opens_no_case_and_sends_no_alert`: replicate `test_kill_switch_off_mid_turn_does_not_pause_or_alert_on_handoff`.

- [ ] **Step 4:** Run `python -m pytest tests/core/test_case_wiring.py -q`. Expected: FAIL.

- [ ] **Step 5: Implement in `conversation.py`.**
  1. Imports: `from app.channels.whatsapp_sender import send_ops_alert` (alongside `send_text`), `from app.core.case_alerts import fallback_alert_text, open_alert_text`, `from app.core.case_flow import apply_complaint, decide_complaint`, `from app.core.case_models import SupportCase`, `from app.core.case_triage import is_threat_language`.
  2. Delete `OWNER_ALERT_TEMPLATE`. Keep `HANDOFF_PAUSE_WINDOW` (the fallback and the admin pause use it); update its comment to "legacy handoff pause, now only the fallback when case tracking is unavailable".
  3. Add a guarded loader and call it right after the ack gate (Task 2) in `_answer_batch`:

```python
async def _open_case_or_none(c: Container, conversation_id: int) -> SupportCase | None:
    """The conversation's open case. A store failure (including a not-yet-applied migration)
    degrades to 'no case' so a missing table can never silence the live bot."""
    try:
        return await c.cases.get_open(conversation_id)
    except Exception as exc:
        logger.warning(
            "open-case lookup failed for conversation %s: type=%s",
            conversation_id, type(exc).__name__,
        )
        return None
```
  and `existing_case = await _open_case_or_none(c, conversation_id)`.
  4. `_agent_reply(...)` gains a keyword parameter `case_open: bool = False` passed into `AgentContext(open_case=case_open, ...)`; the call in `_answer_batch` passes `case_open=existing_case is not None`.
  5. After the `reply_text` blank-check, before the kill-switch reload, add `handoff = handoff or is_threat_language(batch.text)` and compute:

```python
    decision = (
        decide_complaint(existing_case, now, controls.default_language, batch.text)
        if handoff
        else None
    )
```
  6. After `will_send = _will_send(controls, phone)` (post kill-switch reload) add the quiet path, which skips persisting an assistant row but still marks the batch answered and records the touch:

```python
    if decision is not None and decision.kind == "quiet":
        try:
            await c.conversations.mark_answered(batch.ids)
        except Exception as exc:
            logger.warning("quiet batch not marked answered: conversation=%s type=%s",
                           conversation_id, type(exc).__name__)
            await record_event(c, KIND_TURN_FALLBACK, "batch_mark_failed")
            raise _BatchMarkFailedError from exc
        await _record_complaint(c, decision, existing_case, conversation_id, phone or event.wa_id, now)
        return True
    if decision is not None and decision.reply_text is not None:
        reply_text = decision.reply_text
```
  7. Replace the old `if handoff:` pause block (after persist) with:

```python
    outcome_case: SupportCase | None = None
    newly_opened = False
    fell_back = False
    if decision is not None:
        await c.conversations.mark_handoff_attempted(conversation_id, now)
        recorded = await _record_complaint(
            c, decision, existing_case, conversation_id, phone or event.wa_id, now
        )
        if recorded is None:
            fell_back = True
            await c.conversations.pause_until(conversation_id, now + HANDOFF_PAUSE_WINDOW)
        else:
            outcome_case, newly_opened = recorded
    elif existing_case is not None:
        await _touch_case(c, existing_case, now)
```
  with helpers (guarded; `None` = store failure):

```python
async def _record_complaint(c, decision, existing, conversation_id, phone, now):
    try:
        return await apply_complaint(c.cases, decision, existing, conversation_id, phone, now)
    except Exception as exc:
        logger.warning("recording complaint failed: conversation=%s type=%s",
                       conversation_id, type(exc).__name__)
        await record_event(c, KIND_TURN_FALLBACK, "case_record_failed")
        return None


async def _touch_case(c: Container, case: SupportCase, now: datetime) -> None:
    try:
        await c.cases.touch_customer(case.id, now, complaint=False)
    except Exception as exc:
        logger.warning("case touch failed: case=%s type=%s", case.id, type(exc).__name__)
```
  (add full type hints per python-style; the signatures above are abbreviated.)
  8. Replace the trailing `if handoff: await _alert_owner(...)` with:

```python
    if newly_opened and outcome_case is not None:
        await _alert_owner(c, wa_cfg, controls.owner_alert_number, outcome_case)
    elif fell_back:
        await _send_owner_text(
            c, wa_cfg, controls.owner_alert_number, fallback_alert_text(phone or event.wa_id)
        )
```
  9. Rewrite `_alert_owner` into `_alert_owner(c, wa_cfg, owner_number, case)` that claims `alert` via `c.cases.claim_notification(case.id, "alert", now)` (skip if False; release it if the send fails) then calls the shared `_send_owner_text` which uses `send_ops_alert(c.http, wa_cfg, owner_number, text)`, swallows `WhatsAppSendError` and logs `"owner case alert failed"` (status code only, never the error body beyond the already-redacted `result.error`). Missing `owner_number` degrades silently as today.
- [ ] **Step 6: Update the 5 existing handoff tests in `test_turn_batching_wiring.py`** to the new model (these pinned the old blanket pause): `test_handoff_pauses_and_a_message_that_arrived_meanwhile_gets_no_ai_reply` (line ~210) now asserts a case is open and the second burst message gets no extra reply (quiet); `test_failed_send_with_handoff_still_pauses_and_alerts_the_owner` (~538) asserts the case is open and the alert went out via `send_ops_alert`; `test_persist_failure_with_handoff_does_not_pause_the_conversation` (~634) and `test_kill_switch_off_mid_turn_does_not_pause_or_alert_on_handoff` (~418) assert `await h.c.cases.get_open(cid) is None` in place of `get_paused_until is None`; `test_handoff_pause_is_set_after_a_successful_persist_and_before_the_send` (~649) asserts the case exists at send time. Tests that use `pause_until` directly (~268, ~695: manual admin pause) are unchanged. Where those tests monkeypatch `conv.send_text` to capture the owner alert, also monkeypatch `conv.send_ops_alert`.
- [ ] **Step 7:** `python -m pytest -q && ruff check app tests && mypy app` (all green). Commit:

```bash
git add backend/app backend/tests
git commit -m "feat(core): replace the blanket handoff pause with open support cases"
```

---

### Task 9: Reminder and auto-close job

**Files:**
- Create: `backend/app/jobs/case_reminders.py`
- Modify: `backend/app/jobs/router.py` (register `"case_reminders"`)
- Test: `backend/tests/test_case_reminders_job.py`, `backend/tests/test_jobs_router.py` (append registration assertion)

**Interfaces:**
- Consumes: `due_notifications`, `reminder_text` (Task 5); `c.cases.list_open/claim_notification/release_notification/resolve`; `send_ops_alert`; `load_controls`, `load_whatsapp_config`.
- Produces: `run_case_reminders(c: Container) -> dict[str, Any]` returning `{"sent": int, "auto_closed": int, "alerting": "enabled"|"disabled"}`.

- [ ] **Step 1: Failing tests** `tests/test_case_reminders_job.py` (model on `tests/test_health_check_job.py` for container/config setup and the `send_ops_alert` monkeypatch). Scenarios:
  1. A normal case waiting 4h20m: one reminder sent, text contains `"(4h)"`; the case's `reminder_4h_at` is set; a second run sends nothing (idempotent).
  2. A case waiting 40h with no reminders sent: exactly ONE message (for `"36h"`) is sent, and `1h`/`4h` flags are also claimed (no later burst).
  3. An urgent case waiting 70 minutes: `"(1h)"` reminder.
  4. A case with `awaiting_human_since=None` (human replied): nothing sent.
  5. Send failure (`SendResult(ok=False, ...)`): the claims are released so the next run retries.
  6. A case whose `last_customer_msg_at` is 8 days old: resolved with `resolved_by == "auto"`, no message.
  7. No `owner_alert_number`: returns `alerting == "disabled"`, sends nothing, but auto-close still runs.
  8. One case's failure (monkeypatch `claim_notification` to raise for case id 1) does not stop case id 2.
- [ ] **Step 2:** Run; FAIL. **Step 3: Implement** `case_reminders.py`:

```python
"""Case reminders: nudge the owner about customers still waiting for a human, and auto-close
cases the customer abandoned.

Scheduled every 15 minutes by Supabase pg_cron (owner-created, see Task 12). Idempotent: each
reminder is claimed atomically (``claim_notification``) before sending and released on failure.
When a job run was missed, only the MOST overdue reminder is sent (earlier ones are claimed
silently) so the owner never gets a burst.
"""

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from app.admin.controls import load_controls
from app.channels.whatsapp_config import load_whatsapp_config
from app.channels.whatsapp_sender import WhatsAppSendError, send_ops_alert
from app.config.crypto import VaultError
from app.core.case_alerts import due_notifications, reminder_text
from app.core.case_models import SupportCase
from app.deps import Container

logger = logging.getLogger("app.jobs.case_reminders")

AUTO_CLOSE_AFTER = timedelta(days=7)


async def _remind(c: Container, cfg, owner: str, case: SupportCase, now: datetime) -> int:
    due = due_notifications(case, now)
    claimed = [kind for kind in due if await c.cases.claim_notification(case.id, kind, now)]
    if not claimed:
        return 0
    try:
        result = await send_ops_alert(c.http, cfg, owner, reminder_text(case, claimed[-1], now))
        ok = result.ok
    except WhatsAppSendError:
        ok = False
    if ok:
        return 1
    for kind in claimed:
        await c.cases.release_notification(case.id, kind)
    return 0


async def run_case_reminders(c: Container) -> dict[str, Any]:
    now = datetime.now(UTC)
    controls = await load_controls(c.config)
    try:
        cfg = await load_whatsapp_config(c.config)
    except VaultError:
        cfg = None
    alerting = bool(controls.owner_alert_number) and cfg is not None
    sent = 0
    auto_closed = 0
    for case in await c.cases.list_open():
        try:
            if now - case.last_customer_msg_at >= AUTO_CLOSE_AFTER:
                await c.cases.resolve(case.id, now, "auto")
                auto_closed += 1
                continue
            if alerting:
                sent += await _remind(c, cfg, controls.owner_alert_number, case, now)
        except Exception as exc:  # noqa: BLE001 - one case's failure must not block the others
            logger.warning("case reminder failed: case=%s type=%s", case.id, type(exc).__name__)
    return {"sent": sent, "auto_closed": auto_closed,
            "alerting": "enabled" if alerting else "disabled"}
```
(Add the `WhatsAppConfig` type annotation for `cfg`; mypy needs `cfg` narrowed, so pass it only inside the `alerting` branch via an `assert cfg is not None` replacement: `if alerting and cfg is not None:`.)
- [ ] **Step 4:** In `jobs/router.py` import `run_case_reminders` and add `"case_reminders": run_case_reminders,` to `JOBS`; in `tests/test_jobs_router.py` append `assert "case_reminders" in JOBS`.
- [ ] **Step 5:** `python -m pytest -q && ruff check app tests && mypy app`. Commit:

```bash
git add backend/app backend/tests
git commit -m "feat(jobs): add case reminders and auto-close job"
```

---

### Task 10: Admin: manual reply stamps the case, Resume resolves it, existing UI shows open cases

**Files:**
- Modify: `backend/app/admin/router.py` (`send_manual_reply` ~line 1336, `resume_conversation` ~1256, thread list ~927-946, thread detail ~1119-1133, activity ~1189-1194)
- Modify: `backend/app/admin/static/chats.js` (lines ~654, ~681, ~1011, ~1065-1067)
- Test: `backend/tests/admin/test_views.py` (append) and the existing chats.js static test file if it asserts those lines.

**Interfaces:** Consumes `c.cases.record_human_reply`, `resolve_open_for_conversation`, `get_open`. Produces a boolean `case_open` in the thread list item, thread detail and activity responses.

- [ ] **Step 1: Failing tests** (append to `tests/admin/test_views.py`, using that file's existing authenticated-client fixtures and fake WhatsApp send monkeypatch pattern for the manual-reply tests):
  1. `test_manual_reply_stamps_the_case_and_does_not_pause_the_ai`: thread with an open case → POST `/admin/conversations/{id}/messages` → `get_paused_until` is None, case `last_human_reply_at` set, `awaiting_human_since` None.
  2. `test_manual_reply_without_a_case_opens_a_manual_case`.
  3. `test_manual_reply_falls_back_to_the_24h_pause_when_cases_fail`: monkeypatch `c.cases.record_human_reply` to raise → `get_paused_until` about 24h ahead (old behaviour), response still `{"ok": true}`.
  4. `test_resume_resolves_the_open_case_and_clears_the_pause`.
  5. `test_thread_list_detail_and_activity_report_case_open` (true with an open case, false after resume; and a `cases.get_open` that raises yields `case_open == False`, never a 500).
- [ ] **Step 2:** Run; FAIL.
- [ ] **Step 3: Implement.**
  - `send_manual_reply`: replace the `pause_until(thread_id, now + HANDOFF_PAUSE_WINDOW)` line (after the successful send) with:

```python
    try:
        await c.cases.record_human_reply(thread_id, user_id, datetime.now(UTC))
    except Exception as exc:
        # Case tracking unavailable (e.g. migration not applied): keep the legacy behaviour so the
        # AI never talks over a human who has taken the chat.
        logger.warning("case stamp failed for thread %s: type=%s", thread_id, type(exc).__name__)
        await c.conversations.pause_until(thread_id, datetime.now(UTC) + HANDOFF_PAUSE_WINDOW)
```
  - `resume_conversation`: after `pause_until(thread_id, now)` add a guarded `await c.cases.resolve_open_for_conversation(thread_id, datetime.now(UTC), "admin")` (log-and-continue on exception); update the docstring: "Resume AI also resolves the open support case."
  - Add a small helper in `router.py`:

```python
async def _case_open(c: Container, thread_id: int) -> bool:
    try:
        return await c.cases.get_open(thread_id) is not None
    except Exception as exc:
        logger.warning("case lookup failed for thread %s: type=%s", thread_id, type(exc).__name__)
        return False
```
  and add `"case_open": await _case_open(c, thread_id)` to the thread detail payload and the activity payload. For the thread LIST (N threads): do one query, not N: add `async def open_case_conversation_ids(self) -> set[int]` to `CaseStore` (+ in-memory and Postgres: `SELECT conversation_id FROM support_cases WHERE status = 'open'`), call it once in the list handler inside a try/except (empty set on failure) and set `"case_open": thread_id in open_ids` per item. Extend Task 6/7 tests to cover this method.
  - `chats.js`: line ~654 becomes `const isPaused = (data.paused_until && new Date(data.paused_until) > new Date()) || data.case_open;`; the Human filter predicate (~681) becomes `(t) => !!t.ai_paused || !!t.case_open`; the thread-list signature (~1011) appends `":" + t.case_open`; the activity signature (~1065-1067) appends `"|" + (activity.case_open ? "1" : "0")`. These are the ONLY UI edits; the real UI redesign is a separate brainstorm. Update any chats.js string-pinning test accordingly.
- [ ] **Step 4:** `python -m pytest -q && ruff check app tests && mypy app`. Commit:

```bash
git add backend/app backend/tests
git commit -m "feat(admin): manual replies stamp the case; resume resolves it; surface case_open"
```

---

### Task 11: Regression replay of the five screenshot conversations

**Files:**
- Test: `backend/tests/core/test_case_screenshots.py`

**Interfaces:** Consumes the harness (Task 2) and everything above. No production code.

- [ ] **Step 1:** Write four end-to-end tests with `h` and scripted `h.replies`, asserting customer-visible outcomes:
  1. **Image 1 (over-replies):** the bot's previous message is "Agar aapko size... confusion ho to batana. Happy shopping!" (appended via `append_message`); customers sends "Ok didi", then "Hm 😋", then "👍" as three separate turns; `h.sent == []`, `h.contexts == []`.
  2. **Image 3 (cancel reason):** mirrored cancelled order `tavas6026` for the sender + an `order_actions` `cancel_requested/ok` row for its gid; text "Reason for cancellation"; `_run_agent` is the real `order_tracking` path via a fake provider that echoes `context.cancel_notes` into its reply; assert the reply contains "own request" and `await h.c.cases.get_open(cid) is None` (no case, no pause).
  3. **Image 4/5 (Anita):** turn 1 "Hello" with `AgentReply(handoff=True)` and text containing "late"; assert fixed ack sent, case open, one owner alert; turns "But this was told last week", "I will put this on social media" arrive within the ack window: assert NO additional messages (`len(h.sent) == 1`) and the case is `urgent` ONLY if the first message was already a threat (document the actual expectation: first case is "normal"; urgency upgrade is deferred, see Spec deviations).
  4. **Follow-up after a human reply:** `record_human_reply`, then "It still shows pick up scheduled?" with `AgentReply("Pickup is scheduled for today", handoff=False)` is answered; then "Very unprofessional site yours" (handoff True via threat) after 7h gets the short re-ack.
- [ ] **Step 2:** Run `python -m pytest tests/core/test_case_screenshots.py -q` (PASS), then the full suite. Commit: `git commit -m "test(core): replay the 2026-12-07/08 production chats"`.

---

### Task 12: Owner gates, scheduling and verification before push

No app code. Every step is an owner-confirmed action.

- [ ] **Step 1:** Confirm with the owner that `schema.sql` was applied (Task 7 Step 7) and `information_schema.columns` shows 17 columns for `support_cases`.
- [ ] **Step 2:** Present the pg_cron SQL to the owner (do not run it), mirroring the existing `delivery-confirm-sweep` job (read its definition with `SELECT jobname, schedule, command FROM cron.job;` and copy the `net.http_post` shape, URL path `/internal/jobs/case_reminders`, same `X-Cron-Secret` source, schedule `*/15 * * * *`, job name `case-reminders-sweep`). The owner runs it, or approves Claude running it via the Supabase MCP.
- [ ] **Step 3:** Run the full verification suite and show the output: `python -m pytest -q`, `ruff check .`, `mypy app`, the compliance grep over every touched `app/` file.
- [ ] **Step 4:** Ask for explicit approval, then `git push` (CLAUDE.md rule 7). After Vercel deploys, do a live drill with the owner: a test number sends a complaint ("my parcel is lost") and then "ok"; expected: one fixed ack, one owner alert via template, no reply to "ok"; then reply from the admin panel and send "where is my order" (AI answers); press Resume AI (case resolves).

---

### Task 13 (docs, via `doc-updater`)

- [ ] Update `docs/memory/component_registry.md` (new modules and the `CaseStore`), `docs/memory/api_registry.md` (`/internal/jobs/case_reminders`, `case_open` field on the three admin payloads), `docs/FR/_pipeline_status.md` (feature row, the checkpoint for schema apply and pg_cron), `docs/memory/error_learnings.md` (Task 0 finding on free-text owner alerts; the "ack/handoff silence" lesson), and fold the "Spec deviations" below into `docs/superpowers/specs/2026-12-08-case-handoff-design.md`. Commit: `docs: record case handoff feature`.

---

## Spec deviations (found while reading the code)

1. **Shopify `cancelReason` is deferred.** The `Order` model, GraphQL fields and mirror schema carry only `cancelled_at`; adding the reason touches the model, the query and a mirror column (another migration). v1 uses the customer's own Cancel-button record only and says "not recorded" otherwise. Follow-up candidate.
2. **Reminder clock is `awaiting_human_since`, not `opened_at`.** The spec said "no reminders after a human replied". The 2026-12-08 chat (human replied, customer followed up, nobody answered for hours) shows that would miss exactly that case. A new complaint message after a human reply restarts the wait and resets the reminder flags.
3. **Two extra categories:** `other` (LLM handoff with no keyword match) and `manual` (the admin replied in a chat that had no case).
4. **Urgency upgrade of an existing case is not implemented** (a normal case does not become urgent if the customer later threatens). YAGNI for v1; the reminder schedule for it stays normal.
5. **Manual admin replies no longer pause the AI** (they stamp the case). The existing "Resume AI" button and "Human" filter keep working through a tiny `chats.js` change driven by `case_open`; the real UI redesign remains a later brainstorm.
6. **`HANDOFF_JSON_CONTRACT` wording changes** to list the always-human situations, so damaged/refund/courier/threat cases reach the case flow. `customer_support` and `exchange` keep their own handoff wording.
7. **Fixed ack copy replaces the LLM's reply on a handoff turn** (the LLM text is discarded), which also removes the duplicated "handing over / connecting you" wording seen in the Anita chat.

## Rollback

`git revert` the Phase B commits; the `support_cases` table is additive and can stay (its `conversation_id` is `ON DELETE CASCADE`, so it never blocks conversation deletion, and erasure still deletes by `phone_e164` explicitly). Phase A has no schema. If the cases table is missing or failing in production, the guarded code paths fall back to the legacy 24h pause automatically.
