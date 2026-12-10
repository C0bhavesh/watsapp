# Chat Quality Improvements Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking. Per CLAUDE.md, ALL app code (`backend/app/**`) is written by the `developer` agent, strict TDD (RED then GREEN). Steps marked **OWNER GATE** are NOT executed by the developer: stop and hand them to the owner.

**Goal:** Fix the four problems the 2026-12-09 production chat review found: LLM outages that end the chat with an error and a needless case, a pre-filled opener that gets an "order ID?" question instead of a menu, shipped/delivered notifications lost to a 2-second inline timeout, and no proactive "out for delivery" / "delayed" messages.

**Architecture:** Four independent improvements, each shippable alone, in the spec's build order. (1) A `ResilientProvider` wrapper in `app/providers/` retries the primary model once and then an owner-set backup model, BELOW the agents (they swallow `ProviderError` themselves); `customer_support` stops handing off on provider errors. (2) A pure `core/greeting_menu.py` plus one WhatsApp interactive LIST message; list taps are parsed in `whatsapp_inbound` and routed deterministically through `run_turn` with a `menu_choice`. (3) `send_inline_outbound` requeues a timed-out shipped/delivered row ONCE; `send_one_outbound` drops a stale resend (pure `core/notify_guard.py`) and makes a second timeout terminal with one owner alert; the resend is drained by a new pg_cron `outbox-drain` job. (4) Two new UTILITY templates; out-for-delivery is queued from the Shopify fulfillment webhook, and a new `proactive_shipping` job checks in-transit fulfillments on ad2ship for out-for-delivery and for N days without a courier scan. No schema migration anywhere in this plan.

**Tech Stack:** Python 3.12, FastAPI, httpx, asyncpg/Supabase Postgres, LiteLLM (Vertex Gemini), Meta WhatsApp Cloud API, pytest + pytest-asyncio (asyncio_mode auto), ruff, mypy strict.

**Spec:** `docs/superpowers/specs/2026-12-09-chat-quality-improvements-design.md` (committed `1f29881`). Deviations found while reading the code are listed under "Spec deviations" and are folded into the spec by the final doc task.

## Global Constraints

Copied from the spec; every task implicitly includes these.

- Timed-out notifications: "resend ONCE for `fulfillment_shipped` and `fulfillment_delivered`, accepting rare duplicates". "NEVER for `order_confirmation`. Do not backfill the 2026-12-06 batch." Requeue only when "the failure code is `inline_timeout`" and "the row has not been resent before (`retry_count == 0`)". "Every other kind, every other failure code and a second timeout stay terminal."
- Stale guard: "skip (mark `suppressed`, reason `stale`) if the order has since moved past the notification: do not send 'shipped' once the order is delivered, RTO or cancelled; do not send 'delivered' if it is no longer delivered."
- "A second `inline_timeout` stays terminal and raises one owner alert (existing alert path)."
- LLM errors: "retry once, then a backup model if one is configured, before the fixed fallback text. A transient provider error never opens a case and never pages the owner." "The 20 s agent timeout and the webhook budget bound the total." "Missing backup-model config simply skips the backup step." "The `turn_fallback` health event stays."
- Greeting: the pre-filled opener ("Hi, I'd like some help with my order.", normalised) or a bare greeting ("hi", "hello", "hii", "hlo") with no open case gets "ONE fixed WhatsApp interactive LIST message": "Track my order / Return or exchange / Help choosing or buying / Talk to the team". "Fixed copy in en/hi/hinglish/gu via `copy_for`. No LLM call for the menu." "A row tap is handled deterministically (like existing button taps), no LLM intent guess." "Free text after the menu works as today."
- Proactive: templates `order_out_for_delivery` and `order_delayed_in_transit`, category UTILITY. "one message per fulfillment" for each, "dedupe key per fulfillment and kind", "`send_mode` and allowlist apply unchanged; suppressed counts as today." "Never sent for delivered, RTO or cancelled orders." N "is an owner-editable control".
- "The LLM never triggers a mutation. None of these changes touches Shopify state." (CLAUDE.md rule 2)
- "No secret is logged; logs carry ids and exception type names only." (rule 1)
- "Missing new config or tables degrades to today's behaviour; no customer message is dropped." Every new store call in the customer turn path is wrapped (guarded-lookup pattern of `conversation._open_case_or_none`).
- No `print()`, no bare `except:`, full type hints, mypy strict clean, ruff clean. `app/core` must not import `app/store`, `app/admin` or asyncpg. (python-style.md, fastapi-layering.md)
- Customer-facing fixed copy has no emojis and exists for en, hi, hinglish, gu.
- Meta limits for the list message: row title max 24 chars, button text max 20, section title max 24, at most 10 rows.
- Run from `backend/`: `python -m pytest -q`, `ruff check .`, `mypy app`. Postgres contract tests run only when `TEST_DATABASE_URL` points at the SCRATCH project (never production). Compliance grep after each `app/` file must be empty: `grep -nE "sk-[A-Za-z0-9]{20,}|AIza[0-9A-Za-z_-]{30,}|shpat_[A-Za-z0-9]{16,}|shpss_[A-Za-z0-9]{16,}|EAA[A-Za-z0-9]{40,}|api[_-]?key\s*=\s*['\"][^'\"]+" <file>`.
- Commits: conventional messages, one per task, ending with the trailer `Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>`. Never `git push` (owner gate; Vercel auto-deploys `main`).

## Coordination with the complaint-intake plan

`docs/superpowers/plans/2026-12-09-complaint-intake.md` is written concurrently and touches the same files. Overlapping files in THIS plan:

- `backend/app/core/conversation.py` (Tasks 4, 7)
- `backend/app/channels/copy.py` and `backend/tests/test_copy.py` (Tasks 3, 6)
- `backend/app/channels/whatsapp_inbound.py` (Task 5)
- `backend/app/channels/whatsapp.py` (Task 8)
- `backend/app/store/base.py`, `memory.py`, `postgres.py` (Tasks 10, 16)

Rules: tasks touching these files are executed **sequentially, never in parallel** with any complaint-intake task. Every change here is small and additive (new keys, new methods, one new branch). Rebase on whatever the other plan already committed before starting such a task and re-run the full suite. This plan does not depend on the other: the greeting gate checks only "no open case"; when complaint intake lands, its plan adds "and no open intake" to the same condition (Task 7 leaves a single boolean `greeting_allowed` for that).

## Verified open points (read-only checks, 2026-12-09)

- **Inline wait (spec open point 1).** The spec says 3 s; the code already uses `_FULFILLMENT_INLINE_SEND_TIMEOUT_SECONDS = 2.0` (`channels/shopify_webhook.py`) for BOTH shipped (sent inside the Shopify `fulfillments/*` webhook) and delivered (sent by the `delivery_confirm` cron sweep, which has NO Shopify ack). The 2.0 s value was chosen for "two sends per webhook", but `delivered` is no longer sent from the webhook (it is parked in `pending_delivery_confirmations`), so the webhook makes at most ONE inline send. Work before the send in that handler: up to 2 HMAC secret reads, `upsert_fulfillment`, `get_mirrored_order`, `get_mapping_phone`, `enqueue_outbound`, `load_controls`, `load_whatsapp_config`, `claim_outbound_by_id`, then after it `mark_outbound_sent` or the new requeue: about 10 DB round trips, roughly 0.3 s warm and up to about 1.5 s with a cold pool. The Shopify 5 s budget also absorbs any Vercel cold start (kept warm by the `warmup-ping` job every 5 min). **Chosen: 2.5 s for the webhook (httpx 2.0 s), 4.0 s for the delivered sweep.** Production evidence: 111 `fulfillment_shipped` and 69 `fulfillment_delivered` rows ended `failed/inline_timeout` (11 `order_confirmation` at its 3.0 s budget), so the 1.6 s httpx cut-off is genuinely too tight. **Not verified:** the real handler duration (the Shopify webhook has no `timed()` instrumentation and Vercel logs were not accessible). The live check in Task 13 measures it.
- **The "existing 1-minute `outbox_drain` job" does not exist.** `SELECT jobid, jobname, schedule FROM cron.job` on production returns only `delivery-confirm-sweep` (*/15), `warmup-ping` (*/5), `health-check` (*/5), `case-reminders-sweep` (*/15). The resend depends on a new pg_cron job (Task 13, OWNER GATE).
- **Default N (spec open point 2).** Production transit time (fulfillment created to delivered webhook, 267 shipments since 2026-09-15): p50 3.4 days, p75 4.6, p90 6.3, p95 8.0. "No status movement" is measured from the courier's last scan date (ad2ship), not from the ship date, so **N = 3 days without any courier scan** (range 2-10). A shipment with no readable scan date never gets the delayed message.
- **Out-for-delivery data.** Most mirrored fulfillments carry no `shipment_status` (1,471 null; it is written only by the delivery sweep and the order-tracking agent; 1 row has `out_for_delivery`). The Shopify REST fulfillment payload has a `shipment_status` field and the code already relies on its `delivered` value for this store's courier. **Not verified:** that Shopify also sends `out_for_delivery` for this store. Hence two triggers: the webhook value, and the new sweep's ad2ship check.
- **Backup model (spec open point 3).** Production active provider is `vertex` (`vertex_ai/gemini-3.5-flash`, env credentials). Recommended backup: `vertex_ai/gemini-2.5-flash` (same credentials, same Vertex project). **Not verified:** that this model is enabled in the project/location; Task 20 has an owner check.
- **Template languages (spec open point 4).** `order_shipped` / `order_delivered` are approved in `en` only and sent pinned to `FULFILLMENT_TEMPLATE_LANGUAGE = "en"`. The new templates follow that; hi/gu wording is supplied for later submission (Task 14).

## File Structure

Create:
- `backend/app/providers/resilient.py` — `select_backup_model`, `attempt_models`, `ResilientProvider` (retry + backup around any `LLMProvider`).
- `backend/app/core/greeting_menu.py` — `MenuChoice`, `is_greeting`, `parse_menu_row_id`, `MenuMessage`, `menu_message`, `menu_transcript`, `store_link_from_business`, `buy_reply` (pure).
- `backend/app/core/notify_guard.py` — `FulfillmentNotifyState`, kind constants, `kind_of`, `should_requeue_inline_timeout`, `needs_stale_check`, `is_resend`, `is_stale_notification` (pure).
- `backend/app/core/transit_delay.py` — `IN_TRANSIT_STATES`, `ist_today`, `is_delayed_in_transit` (pure).
- `backend/app/jobs/proactive_shipping.py` — `run_proactive_shipping`.
- Tests: `tests/providers/test_resilient.py`, `tests/core/test_llm_resilience_wiring.py`, `tests/admin/test_controls_ui_fields.py`, `tests/core/test_greeting_menu.py`, `tests/core/test_greeting_menu_wiring.py`, `tests/core/test_notify_guard.py`, `tests/store/test_notify_store.py`, `tests/test_outbox_resend.py`, `tests/test_fulfillment_send_budgets.py`, `tests/core/test_transit_delay.py`, `tests/store/test_transit_candidates.py`, `tests/test_proactive_shipping_job.py`.

Modify:
- `backend/app/core/conversation.py` (wrapper, llm_unavailable event, greeting gate, menu taps, `forced_intent`).
- `backend/app/agents/customer_support.py` (no handoff on `ProviderError`).
- `backend/app/channels/copy.py` (error_fallback wording, menu keys).
- `backend/app/channels/whatsapp_inbound.py` (`list_reply`), `whatsapp_sender.py` (`send_list`), `whatsapp.py` (route menu taps).
- `backend/app/admin/controls.py`, `admin/static/index.html`, `admin/static/admin.js` (three controls), `admin/router.py` (display text for two templates).
- `backend/app/jobs/outbox_drain.py` (requeue once, stale guard, second-timeout alert, two new dedupe prefixes).
- `backend/app/channels/shopify_webhook.py` (budgets, `send_timeout`/`send_inline` kwargs, out-for-delivery enqueue), `backend/app/jobs/delivery_confirm.py` (sweep budget).
- `backend/app/shopify/ad2ship.py` (`last_scan_on`).
- `backend/app/store/base.py`, `memory.py`, `postgres.py` (`OutboundClaim.retry_count`, four methods, `TransitCandidate`).
- `backend/app/jobs/router.py` (register job).
- Existing tests: `tests/agents/test_customer_support.py`, `tests/test_copy.py`, `tests/test_whatsapp_inbound.py`, `tests/test_whatsapp_sender.py`, `tests/test_whatsapp_webhook.py`, `tests/admin/test_controls.py`, `tests/test_shopify_webhook.py`, `tests/test_ad2ship.py`, `tests/test_outbox_drain_job.py`.
- Docs (Task 21): registries, `docs/FR/_pipeline_status.md`, `docs/memory/error_learnings.md`, the spec.

---

## PHASE 1 — LLM retry and backup model (no schema)

### Task 1: `ResilientProvider` (pure wrapper, table-driven)

**Files:**
- Create: `backend/app/providers/resilient.py`
- Test: `backend/tests/providers/test_resilient.py`

**Interfaces:**
- Consumes: `LLMProvider`, `CompletionResult`, `Message`, `ProviderError`, `ProviderErrorKind` from `app/providers/base.py`.
- Produces:
  - `RETRY_DELAY_SECONDS: float = 0.5`, `MIN_ATTEMPT_SECONDS: float = 2.0` (module globals, read at call time so tests can monkeypatch).
  - `select_backup_model(primary: str, configured: str | None) -> str | None`
  - `attempt_models(primary: str, backup: str | None) -> tuple[str, ...]`
  - `class ResilientProvider` with `__init__(self, inner: LLMProvider, backup_model: str | None, *, sleep: Callable[[float], Awaitable[None]] = asyncio.sleep, clock: Callable[[], float] = time.monotonic)`, attribute `exhausted: int`, and the full `LLMProvider` shape (`complete`, `describe_image`).

- [ ] **Step 1: Write the failing tests**

```python
"""ResilientProvider: retry the primary once, then the backup model, inside the caller's timeout."""

import pytest

from app.providers.base import CompletionResult, Message, ProviderError, ProviderErrorKind
from app.providers.resilient import ResilientProvider, attempt_models, select_backup_model

P = "vertex_ai/gemini-3.5-flash"
B = "vertex_ai/gemini-2.5-flash"
UNK = ProviderErrorKind.UNKNOWN
AUTH = ProviderErrorKind.AUTH
NOT_FOUND = ProviderErrorKind.NOT_FOUND
TIMEOUT = ProviderErrorKind.TIMEOUT


@pytest.mark.parametrize(
    ("primary", "configured", "expected"),
    [
        (P, None, None),
        (P, "", None),
        (P, "   ", None),
        (P, P, None),
        (P, B, B),
        (P, f"  {B}  ", B),
        (P, "gemini/gemini-flash-latest", None),  # other provider prefix = other credentials
        (P, "vertex_ai/", None),
        ("no-prefix-model", B, None),
        ("gemini/gemini-flash-latest", "gemini/gemini-2.5-flash", "gemini/gemini-2.5-flash"),
    ],
)
def test_select_backup_model(primary: str, configured: str | None, expected: str | None) -> None:
    assert select_backup_model(primary, configured) == expected


@pytest.mark.parametrize(("backup", "expected"), [(None, (P, P)), (B, (P, P, B))])
def test_attempt_models(backup: str | None, expected: tuple[str, ...]) -> None:
    assert attempt_models(P, backup) == expected


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class _Scripted:
    """One (outcome, seconds) per call: outcome is reply text or a ProviderError to raise."""

    def __init__(self, script: list[tuple[str | ProviderError, float]], clock: _Clock) -> None:
        self._script = list(script)
        self._clock = clock
        self.calls: list[tuple[str, float]] = []

    async def complete(
        self, model: str, messages: list[Message], api_key: str, timeout: float,
        *, extra_params: dict[str, object] | None = None,
    ) -> CompletionResult:
        self.calls.append((model, timeout))
        outcome, seconds = self._script.pop(0)
        self._clock.now += seconds
        if isinstance(outcome, ProviderError):
            raise outcome
        return CompletionResult(text=outcome, model=model)

    async def describe_image(
        self, image_bytes: bytes, mime_type: str, api_key: str, model: str, timeout: float,
        *, extra_params: dict[str, object] | None = None,
    ) -> str:
        return f"described by {model}"


def _err(kind: ProviderErrorKind) -> ProviderError:
    return ProviderError("boom", kind)


CASES = [
    ("first_ok", None, [("ok", 0.1)], [P], "ok", 0),
    ("retry_ok", None, [(_err(UNK), 0.1), ("ok", 0.1)], [P, P], "ok", 1),
    ("backup_ok", B, [(_err(UNK), 0.1), (_err(UNK), 0.1), ("ok", 0.1)], [P, P, B], "ok", 1),
    ("exhausted_no_backup", None, [(_err(UNK), 0.1), (_err(UNK), 0.1)], [P, P], None, 1),
    ("auth_stops_at_once", B, [(_err(AUTH), 0.1)], [P], None, 0),
    ("not_found_skips_the_retry", B, [(_err(NOT_FOUND), 0.1), ("ok", 0.1)], [P, B], "ok", 0),
    ("timeout_skips_the_retry", B, [(_err(TIMEOUT), 5.0), ("ok", 0.1)], [P, B], "ok", 0),
    ("budget_spent", B, [(_err(UNK), 19.0)], [P], None, 0),
]


@pytest.mark.parametrize(
    ("name", "backup", "script", "models", "result", "sleeps"), CASES, ids=[c[0] for c in CASES]
)
async def test_resilient_complete(
    name: str, backup: str | None, script: list[tuple[str | ProviderError, float]],
    models: list[str], result: str | None, sleeps: int,
) -> None:
    clock = _Clock()
    inner = _Scripted(script, clock)
    slept: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        slept.append(seconds)

    provider = ResilientProvider(inner, backup, sleep=fake_sleep, clock=clock)
    msgs = [Message(role="user", content="hi")]
    if result is None:
        with pytest.raises(ProviderError):
            await provider.complete(P, msgs, "", 20.0)
        assert provider.exhausted == 1
    else:
        reply = await provider.complete(P, msgs, "", 20.0)
        assert reply.text == result
        assert provider.exhausted == 0
    assert [m for m, _t in inner.calls] == models
    assert inner.calls[0][1] == 20.0  # the first attempt gets the caller's whole budget
    assert all(t <= 20.0 for _m, t in inner.calls)
    assert len(slept) == sleeps


async def test_later_attempts_share_the_callers_budget() -> None:
    clock = _Clock()
    inner = _Scripted([(_err(UNK), 3.0), (_err(UNK), 4.0), ("ok", 0.1)], clock)

    async def no_sleep(seconds: float) -> None:
        return None

    provider = ResilientProvider(inner, B, sleep=no_sleep, clock=clock)
    await provider.complete(P, [Message(role="user", content="hi")], "", 20.0)
    assert [t for _m, t in inner.calls] == [20.0, 17.0, 13.0]


async def test_describe_image_passes_straight_through() -> None:
    inner = _Scripted([], _Clock())
    provider = ResilientProvider(inner, B)
    assert await provider.describe_image(b"x", "image/jpeg", "", P, 5.0) == f"described by {P}"
```

- [ ] **Step 2: Run to verify it fails**

Run: `python -m pytest tests/providers/test_resilient.py -q`
Expected: FAIL with `ModuleNotFoundError: No module named 'app.providers.resilient'`.

- [ ] **Step 3: Implement**

```python
"""Retry-then-backup wrapper around an LLMProvider (chat quality improvements, 2026-12-09).

Every specialist agent and the intent router catch ProviderError themselves and degrade to the
fixed fallback copy, so a retry has to happen BELOW them, inside the provider object they call.
This wrapper keeps the LLMProvider shape: one ``complete`` call tries the primary model, then the
primary once more, then the owner's backup model, all inside the CALLER's timeout (the 20 s agent
/ 10 s router timeout bounds the total, per the spec). An AUTH error stops at once (the backup
shares the credentials); NOT_FOUND and TIMEOUT skip the same-model retry. Logs carry the attempt
number, the model id and the error kind only -- never prompts, replies or keys.
"""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable

from app.providers.base import (
    CompletionResult,
    LLMProvider,
    Message,
    ProviderError,
    ProviderErrorKind,
)

logger = logging.getLogger("app.providers.resilient")

# Pause before the same-model retry: long enough to step past a transient 500, short enough to
# keep the turn snappy. A later attempt starts only if at least MIN_ATTEMPT_SECONDS remain.
RETRY_DELAY_SECONDS = 0.5
MIN_ATTEMPT_SECONDS = 2.0

_NO_SAME_MODEL_RETRY = (ProviderErrorKind.NOT_FOUND, ProviderErrorKind.TIMEOUT)


def select_backup_model(primary: str, configured: str | None) -> str | None:
    """The configured backup model if it can run on the primary's credentials, else None.

    Same LiteLLM provider prefix ("vertex_ai/", "gemini/") means same auth path, so the api_key /
    env credentials resolved for the primary work for it too. Blank, identical or cross-provider
    values are ignored, which simply skips the backup step."""
    if configured is None:
        return None
    candidate = configured.strip()
    if not candidate or candidate == primary or "/" not in primary:
        return None
    prefix = primary.split("/", 1)[0] + "/"
    if not candidate.startswith(prefix) or len(candidate) == len(prefix):
        return None
    return candidate


def attempt_models(primary: str, backup: str | None) -> tuple[str, ...]:
    """Primary, primary again, then the backup when one is usable."""
    return (primary, primary, backup) if backup else (primary, primary)


class ResilientProvider:
    def __init__(
        self,
        inner: LLMProvider,
        backup_model: str | None,
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._inner = inner
        self._backup_model = backup_model
        self._sleep = sleep
        self._clock = clock
        # complete() calls in which EVERY attempt failed; conversation.py records one
        # turn_fallback event per batch when this is non-zero.
        self.exhausted = 0

    async def complete(
        self,
        model: str,
        messages: list[Message],
        api_key: str,
        timeout: float,
        *,
        extra_params: dict[str, object] | None = None,
    ) -> CompletionResult:
        deadline = self._clock() + timeout
        models = attempt_models(model, select_backup_model(model, self._backup_model))
        last_error: ProviderError | None = None
        for index, attempt_model in enumerate(models):
            if last_error is not None:
                if last_error.kind is ProviderErrorKind.AUTH:
                    break
                if attempt_model == model and last_error.kind in _NO_SAME_MODEL_RETRY:
                    continue
                if deadline - self._clock() < MIN_ATTEMPT_SECONDS:
                    break
                if index == 1:
                    await self._sleep(RETRY_DELAY_SECONDS)
            remaining = deadline - self._clock()
            try:
                return await self._inner.complete(
                    attempt_model, messages, api_key, remaining, extra_params=extra_params
                )
            except ProviderError as exc:
                last_error = exc
                logger.warning(
                    "llm attempt %d of %d failed: model=%s kind=%s",
                    index + 1, len(models), attempt_model, exc.kind.value,
                )
        if last_error is None:
            raise ProviderError("no LLM attempt was made")
        if last_error.kind is not ProviderErrorKind.AUTH or index > 0:
            self.exhausted += 1
        raise last_error

    async def describe_image(
        self,
        image_bytes: bytes,
        mime_type: str,
        api_key: str,
        model: str,
        timeout: float,
        *,
        extra_params: dict[str, object] | None = None,
    ) -> str:
        return await self._inner.describe_image(
            image_bytes, mime_type, api_key, model, timeout, extra_params=extra_params
        )
```

Note on `exhausted` for the `auth_stops_at_once` and `budget_spent` cases: the table expects `exhausted == 1` only for cases whose `result` is `None` AND that made at least one attempt; the test asserts `exhausted == 1` for every raising case, so simplify the last lines to `self.exhausted += 1` unconditionally before `raise last_error` (an AUTH failure is also "the customer got the fallback"). Use exactly:

```python
        if last_error is None:
            raise ProviderError("no LLM attempt was made")
        self.exhausted += 1
        raise last_error
```

and also fix the `CASES` rows `auth_stops_at_once` and `budget_spent` sleeps column (0) — they already are 0. (The final code is the version with the unconditional increment.)

- [ ] **Step 4: Run to verify it passes**

Run: `python -m pytest tests/providers/test_resilient.py -q` then `ruff check app/providers/resilient.py tests/providers/test_resilient.py` and `mypy app`
Expected: all PASS, no lint or type errors.

- [ ] **Step 5: Commit**

```bash
git add backend/app/providers/resilient.py backend/tests/providers/test_resilient.py
git commit -m "feat(providers): retry-then-backup LLM provider wrapper

Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

### Task 2: Owner control `llm_backup_model` (Controls screen)

**Files:**
- Modify: `backend/app/admin/controls.py`, `backend/app/admin/static/index.html`, `backend/app/admin/static/admin.js`
- Test: `backend/tests/admin/test_controls.py` (append), create `backend/tests/admin/test_controls_ui_fields.py`

**Interfaces:**
- Consumes: `AdminControls`, `_STR_KEYS`, `load_controls`, `save_controls`.
- Produces: `AdminControls.llm_backup_model: str` (default `""`, stored as the plain `app_config` key `llm_backup_model`). Task 4 reads `controls.llm_backup_model`.

Why the UI change is mandatory: `admin.js` PUTs the WHOLE controls document; a field missing from the body takes its model default, so without the input every Controls save would wipe the backup model.

- [ ] **Step 1: Write the failing tests**

Append to `tests/admin/test_controls.py` (add `import pytest` to its imports):

```python
def test_llm_backup_model_defaults_empty_and_roundtrips(client: TestClient) -> None:
    login(client)
    base = client.get("/admin/controls").json()
    assert base["llm_backup_model"] == ""
    body = {**base, "llm_backup_model": "vertex_ai/gemini-2.5-flash"}
    assert client.put("/admin/controls", json=body).status_code == 200
    assert client.get("/admin/controls").json()["llm_backup_model"] == "vertex_ai/gemini-2.5-flash"
    assert client.put("/admin/controls", json={**base, "llm_backup_model": ""}).status_code == 200
    assert client.get("/admin/controls").json()["llm_backup_model"] == ""


@pytest.mark.parametrize(
    "bad", ["gemini-2.5-flash", "vertex_ai/", "vertex_ai/gem ini", "VERTEX/x", "a/" + "x" * 130]
)
def test_llm_backup_model_rejects_malformed_ids(client: TestClient, bad: str) -> None:
    login(client)
    base = client.get("/admin/controls").json()
    assert client.put("/admin/controls", json={**base, "llm_backup_model": bad}).status_code == 422
```

Create `tests/admin/test_controls_ui_fields.py`:

```python
"""The admin panel PUTs the whole controls document, so every control must be both loaded into
and saved from its input -- a field the panel forgets is silently reset on every save."""

from pathlib import Path

import pytest

STATIC = Path(__file__).parents[2] / "app" / "admin" / "static"
FIELDS = [("c-backup-model", "llm_backup_model")]


@pytest.mark.parametrize(("element_id", "field"), FIELDS)
def test_control_is_loaded_and_saved_by_the_panel(element_id: str, field: str) -> None:
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    js = (STATIC / "admin.js").read_text(encoding="utf-8")
    assert f'id="{element_id}"' in html
    assert f'el("{element_id}")' in js
    assert f"c.{field}" in js  # loadControls fills the input
    assert f"{field}:" in js  # the save body sends it
```

- [ ] **Step 2: Run to verify they fail**

Run: `python -m pytest tests/admin/test_controls.py tests/admin/test_controls_ui_fields.py -q`
Expected: FAIL (`KeyError: 'llm_backup_model'`, missing ids).

- [ ] **Step 3: Implement**

In `app/admin/controls.py`, next to `_E164_RE`:

```python
# A LiteLLM model id: "<provider prefix>/<model>", e.g. "vertex_ai/gemini-2.5-flash". Not a
# secret (a public model name), so it lives as a plain app_config key like llm:active_provider.
_MODEL_ID_RE = re.compile(r"^[a-z0-9_]+/[A-Za-z0-9._-]{1,100}\Z")
```

In `AdminControls`, after `vip_order_count_threshold`:

```python
    # Backup LLM model tried after the primary fails twice (chat quality spec 2026-12-09). Must
    # share the active provider's prefix (same credentials); "" = no backup step.
    llm_backup_model: str = Field(default="", max_length=128)
```

and the validator:

```python
    @field_validator("llm_backup_model")
    @classmethod
    def _backup_model_id(cls, v: str) -> str:
        v = v.strip()
        if v and not _MODEL_ID_RE.match(v):
            raise ValueError("llm_backup_model must look like provider/model (or be empty)")
        return v
```

Add `"llm_backup_model"` to the end of `_STR_KEYS`.

In `app/admin/static/index.html`, right after the `c-owner-alert` field `</div>`:

```html
        <div class="field"><label for="c-backup-model">Backup AI model (optional, e.g. vertex_ai/gemini-2.5-flash)</label>
          <input type="text" id="c-backup-model" /></div>
```

In `app/admin/static/admin.js` `loadControls()` after the `c-owner-alert` line:

```javascript
  el("c-backup-model").value = c.llm_backup_model;
```

and in the save `body` after `owner_alert_number`:

```javascript
    llm_backup_model: el("c-backup-model").value.trim(),
```

- [ ] **Step 4: Run to verify they pass**

Run: `python -m pytest tests/admin -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add backend/app/admin/controls.py backend/app/admin/static/index.html backend/app/admin/static/admin.js backend/tests/admin/test_controls.py backend/tests/admin/test_controls_ui_fields.py
git commit -m "feat(admin): owner-set backup LLM model control

Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

### Task 3: No handoff on a provider error; fallback copy stops promising the team

**SHARED FILE (copy.py, test_copy.py): run sequentially with the complaint-intake plan.**

**Files:**
- Modify: `backend/app/agents/customer_support.py:87-88`, `backend/app/channels/copy.py` (`error_fallback` entry only)
- Test: `backend/tests/agents/test_customer_support.py`, `backend/tests/test_copy.py`, `backend/tests/test_whatsapp_webhook.py` (two existing asserts)

**Interfaces:**
- Consumes: `copy_for("error_fallback", lang)`, `HANDOFF_MESSAGE`.
- Produces: `customer_support.run` returns `AgentReply(text=copy_for("error_fallback", language), handoff=False)` on `ProviderError`. New `error_fallback` wording (below).

- [ ] **Step 1: Write the failing tests**

In `tests/agents/test_customer_support.py` replace `test_provider_failure_triggers_handoff` with (add `from app.channels.copy import copy_for`):

```python
async def test_provider_failure_returns_the_plain_fallback_without_handoff() -> None:
    """A transient provider error is not an escalation: no case, no owner page (spec 2026-12-09).
    The retry and backup model already ran inside the provider wrapper."""
    provider = _FixedProvider(raises=ProviderError("down", ProviderErrorKind.TIMEOUT))
    result = await run(_context(provider, "hi"))
    assert result.handoff is False
    assert HANDOFF_MESSAGE not in result.text
    assert result.text == copy_for("error_fallback", "en")
```

Append to `tests/test_copy.py`:

```python
def test_error_fallback_is_the_plain_retry_message() -> None:
    assert copy_for("error_fallback", "en") == (
        "Something went wrong on our end. Please try again shortly."
    )


def test_error_fallback_promises_no_handoff_in_any_language() -> None:
    # No case opens on a provider error any more, so the copy must not promise the team.
    for language in SUPPORTED_LANGUAGES:
        text = copy_for("error_fallback", language)
        assert not any(word in text.lower() for word in ("team", "टीम", "ટીમ")), language
```

In `tests/test_whatsapp_webhook.py` the two asserts that read `assert "team" in sent["body"]` (about line 1338) and `assert "team" in str(sent.get("body", ""))` (about line 1387) check the fallback copy; change them to `assert "Something went wrong" in sent["body"]` and `assert "Something went wrong" in str(sent.get("body", ""))`. Find them with `grep -n '"team" in' tests/test_whatsapp_webhook.py`.

- [ ] **Step 2: Run to verify they fail**

Run: `python -m pytest tests/agents/test_customer_support.py tests/test_copy.py tests/test_whatsapp_webhook.py -q`
Expected: the new tests FAIL (handoff True; old copy text).

- [ ] **Step 3: Implement**

`app/agents/customer_support.py`, replace the `except ProviderError:` arm:

```python
    except ProviderError:
        # A provider error is not "could not help": the retry and the backup model already ran
        # inside the provider wrapper (providers/resilient.py). Opening a case here paged the
        # owner on every outage (spec 2026-12-09), so this degrades to the plain fallback only.
        return AgentReply(text=fallback)
```

Also update the docstring sentence "A provider failure, or the model's own safe-fallback degradation, is 'could not help' too." to "The model's own safe-fallback degradation is 'could not help' too; a provider failure is not (it returns the plain fallback, no handoff)."

`app/channels/copy.py`, replace the `"error_fallback"` entry:

```python
    "error_fallback": {
        "en": "Something went wrong on our end. Please try again shortly.",
        "hi": "हमारी ओर से कुछ गड़बड़ी हुई है। कृपया थोड़ी देर बाद पुनः प्रयास करें।",
        "hinglish": "Kuch gadbad ho gayi hai hamari taraf se. Thodi der baad try karein.",
        "gu": "અમારી તરફથી કંઈક ગડબડ થઈ છે. કૃપા કરીને થોડી વાર પછી ફરી પ્રયાસ કરો.",
    },
```

- [ ] **Step 4: Run to verify they pass**

Run: `python -m pytest -q`
Expected: PASS (full suite: other tests that compare against `copy_for("error_fallback", ...)` follow the new text automatically).

- [ ] **Step 5: Commit**

```bash
git add backend/app/agents/customer_support.py backend/app/channels/copy.py backend/tests/agents/test_customer_support.py backend/tests/test_copy.py backend/tests/test_whatsapp_webhook.py
git commit -m "fix(agents): a provider error no longer opens a case or promises the team

Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

### Task 4: Wire the wrapper into the turn, record `llm_unavailable`

**SHARED FILE (conversation.py): run sequentially with the complaint-intake plan.**

**Files:**
- Modify: `backend/app/core/conversation.py` (imports; the `if llm is None: ... else:` block in `_answer_batch`, currently lines 424-444)
- Test: create `backend/tests/core/test_llm_resilience_wiring.py`

**Interfaces:**
- Consumes: `ResilientProvider(inner, backup_model)`, `.exhausted` (Task 1); `controls.llm_backup_model` (Task 2); `record_event`, `KIND_TURN_FALLBACK`.
- Produces: every agent's `context.provider` is a `ResilientProvider`; health event `("turn_fallback", "llm_unavailable")` once per batch whose LLM attempts all failed.

- [ ] **Step 1: Write the failing tests**

```python
"""run_turn-level LLM resilience: retry, backup model, and a plain fallback with no case."""

import pytest

from app.admin.controls import AdminControls, save_controls
from app.agents import customer_support
from app.agents.base import AgentContext, AgentReply
from app.channels.copy import copy_for
from app.core import conversation as conv
from app.deps import Container
from app.providers.base import CompletionResult, Message, ProviderError, ProviderErrorKind
from app.providers.resilient import ResilientProvider
from tests.core.harness import Harness, event

PRIMARY = "vertex_ai/gemini-3.5-flash"
BACKUP = "vertex_ai/gemini-2.5-flash"
OWNER = "+919925491610"


class _Flaky:
    """Fails the first `fail_first` calls, and every call to a model in `always_fail`."""

    def __init__(self, fail_first: int = 0, always_fail: frozenset[str] = frozenset()) -> None:
        self.fail_first = fail_first
        self.always_fail = always_fail
        self.calls: list[str] = []

    async def complete(
        self, model: str, messages: list[Message], api_key: str, timeout: float,
        *, extra_params: dict[str, object] | None = None,
    ) -> CompletionResult:
        self.calls.append(model)
        if len(self.calls) <= self.fail_first or model in self.always_fail:
            raise ProviderError("InternalServerError", ProviderErrorKind.UNKNOWN)
        return CompletionResult(text='{"reply": "From the model", "handoff": false}', model=model)

    async def describe_image(self, *args: object, **kwargs: object) -> str:
        return ""


@pytest.fixture
def events(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    seen: list[tuple[str, str]] = []
    real = conv.record_event

    async def spy(c: Container, kind: str, detail: str = "", severity: str = "error") -> None:
        seen.append((kind, detail))
        await real(c, kind, detail, severity)

    monkeypatch.setattr(conv, "record_event", spy)
    return seen


@pytest.fixture(autouse=True)
def no_retry_delay(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.providers.resilient.RETRY_DELAY_SECONDS", 0.0)


def _use(monkeypatch: pytest.MonkeyPatch, provider: _Flaky) -> None:
    async def fake_active_llm(settings: object, config: object) -> tuple[object, str, str, None]:
        return provider, PRIMARY, "", None

    async def real_support_agent(context: AgentContext, intent: str, c: Container) -> AgentReply:
        return await customer_support.run(context)

    monkeypatch.setattr(conv, "active_llm", fake_active_llm)
    monkeypatch.setattr(conv, "_run_agent", real_support_agent)


async def test_agents_get_a_resilient_provider(h: Harness) -> None:
    await conv.run_turn(h.c, event("do you ship to Pune", "wamid.r0"))
    assert isinstance(h.contexts[0].provider, ResilientProvider)


async def test_one_provider_error_is_retried_and_the_model_reply_goes_out(
    h: Harness, monkeypatch: pytest.MonkeyPatch, events: list[tuple[str, str]]
) -> None:
    flaky = _Flaky(fail_first=1)
    _use(monkeypatch, flaky)
    await conv.run_turn(h.c, event("do you ship to Pune", "wamid.r1"))
    assert flaky.calls == [PRIMARY, PRIMARY]
    assert h.sent == ["From the model"]
    assert ("turn_fallback", "llm_unavailable") not in events


async def test_backup_model_answers_after_two_primary_failures(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    await save_controls(h.c.config, AdminControls(send_mode="live", llm_backup_model=BACKUP))
    flaky = _Flaky(always_fail=frozenset({PRIMARY}))
    _use(monkeypatch, flaky)
    await conv.run_turn(h.c, event("do you ship to Pune", "wamid.r2"))
    assert flaky.calls == [PRIMARY, PRIMARY, BACKUP]
    assert h.sent == ["From the model"]


async def test_total_outage_sends_the_plain_fallback_with_no_case_and_no_page(
    h: Harness, monkeypatch: pytest.MonkeyPatch, events: list[tuple[str, str]]
) -> None:
    await save_controls(h.c.config, AdminControls(send_mode="live", owner_alert_number=OWNER))
    _use(monkeypatch, _Flaky(always_fail=frozenset({PRIMARY})))
    await conv.run_turn(h.c, event("do you ship to Pune", "wamid.r3"))
    assert h.sent == [copy_for("error_fallback", "en")]
    assert await h.c.cases.get_open(await h.conversation_id()) is None
    assert h.ops_alerts == []
    assert events.count(("turn_fallback", "llm_unavailable")) == 1
```

- [ ] **Step 2: Run to verify they fail**

Run: `python -m pytest tests/core/test_llm_resilience_wiring.py -q`
Expected: FAIL (provider is the raw provider; no retry; no event).

- [ ] **Step 3: Implement**

`app/core/conversation.py` import: `from app.providers.resilient import ResilientProvider`.

Replace the `else:` arm of `if llm is None:` in `_answer_batch`:

```python
    else:
        provider, model, api_key, extra_params = llm
        # Retry once, then the owner's backup model, BELOW the agents (they catch ProviderError
        # themselves). A fresh wrapper per batch, so `exhausted` counts only this batch.
        resilient = ResilientProvider(provider, controls.llm_backup_model or None)
        try:
            reply_text, handoff = await _agent_reply(
                c, batch_event, history, phone, is_vip,
                (resilient, model, api_key, extra_params), controls,
                case_open=existing_case is not None,
            )
        except Exception:
            # (existing comment kept verbatim)
            logger.exception("agent dispatch failed; degrading to the fixed fallback reply")
            await record_event(c, KIND_TURN_FALLBACK, "agent_exception")
            reply_text = copy_for("error_fallback", controls.default_language)
            handoff = False
        if resilient.exhausted:
            # Every attempt failed and the customer gets the fixed fallback. One event per batch:
            # it feeds the aggregate turn_degraded health rule (3 in 15 min), never a per-error
            # page, and never a case (spec 2026-12-09).
            await record_event(c, KIND_TURN_FALLBACK, "llm_unavailable")
```

- [ ] **Step 4: Run to verify they pass**

Run: `python -m pytest tests/core tests/test_whatsapp_webhook.py -q` then the full suite, `ruff check .`, `mypy app`.
Expected: PASS. If a webhook test that makes its `FakeProvider` raise now sees a second call, give that test `monkeypatch.setattr("app.providers.resilient.RETRY_DELAY_SECONDS", 0.0)` and extend its scripted responses by one; do not weaken assertions.

- [ ] **Step 5: Commit**

```bash
git add backend/app/core/conversation.py backend/tests/core/test_llm_resilience_wiring.py
git commit -m "feat(core): retry and backup model on LLM errors, llm_unavailable health event

Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

---

## PHASE 2 — Greeting menu (no schema, no Meta template)

### Task 5: Parse list taps and send a list message

**SHARED FILE (whatsapp_inbound.py): run sequentially with the complaint-intake plan.**

**Files:**
- Modify: `backend/app/channels/whatsapp_inbound.py` (the `msg_type == "interactive"` branch), `backend/app/channels/whatsapp_sender.py` (new `send_list` + constants)
- Test: `backend/tests/test_whatsapp_inbound.py`, `backend/tests/test_whatsapp_sender.py` (append)

**Interfaces:**
- Produces:
  - A Meta `interactive.type == "list_reply"` message parses to the existing `InboundInteractive(message_id, wa_id, button_id=<row id>, button_title=<row title>, timestamp)`.
  - `MAX_LIST_ROWS = 10`, `MAX_LIST_ROW_TITLE_LEN = 24`, `MAX_LIST_BUTTON_LEN = 20`, `MAX_LIST_SECTION_TITLE_LEN = 24`
  - `async def send_list(http: httpx.AsyncClient, cfg: WhatsAppConfig, to: str, body_text: str, button_text: str, section_title: str, rows: Sequence[tuple[str, str]], timeout: float = 20.0) -> SendResult` (raises `ValueError` on a Meta-limit breach, `WhatsAppSendError` on transport failure, like `send_buttons`).

- [ ] **Step 1: Write the failing tests**

Append to `tests/test_whatsapp_inbound.py`:

```python
def test_interactive_list_reply_is_inbound_interactive() -> None:
    event = extract_event(envelope({
        "from": "919664290413", "id": "wamid.LIST1", "timestamp": "1700000003",
        "type": "interactive",
        "interactive": {
            "type": "list_reply",
            "list_reply": {"id": "menu:track", "title": "Track my order"},
        },
    }))
    assert event == InboundInteractive(
        message_id="wamid.LIST1", wa_id="919664290413",
        button_id="menu:track", button_title="Track my order", timestamp="1700000003",
    )


@pytest.mark.parametrize("bad", [None, "x", 7, {"title": "no id"}, {"id": 5}])
def test_malformed_list_reply_is_skipped(bad: object) -> None:
    assert extract_event(envelope({
        "from": "919664290413", "id": "wamid.LIST2", "timestamp": "1",
        "type": "interactive", "interactive": {"type": "list_reply", "list_reply": bad},
    })) is None


def test_other_interactive_types_are_still_skipped() -> None:
    assert extract_event(envelope({
        "from": "919664290413", "id": "wamid.NFM1", "timestamp": "1",
        "type": "interactive", "interactive": {"type": "nfm_reply", "nfm_reply": {"id": "x"}},
    })) is None
```

Append to `tests/test_whatsapp_sender.py` (add `send_list` to its import list):

```python
ROWS = [("menu:track", "Track my order"), ("menu:team", "Talk to the team")]


async def test_send_list_posts_an_interactive_list() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.read())
        assert body == {
            "messaging_product": "whatsapp", "to": "919999999999", "type": "interactive",
            "interactive": {
                "type": "list",
                "body": {"text": "How can we help?"},
                "action": {
                    "button": "Choose an option",
                    "sections": [{
                        "title": "Menu",
                        "rows": [
                            {"id": "menu:track", "title": "Track my order"},
                            {"id": "menu:team", "title": "Talk to the team"},
                        ],
                    }],
                },
            },
        }
        return httpx.Response(200, json={"messages": [{"id": "wamid.list"}]})

    result = await send_list(
        client_with(handler), CFG, "919999999999", "How can we help?", "Choose an option",
        "Menu", ROWS,
    )
    assert result == SendResult(ok=True, status_code=200, wamid="wamid.list", error=None)


@pytest.mark.parametrize(
    ("button", "section", "rows"),
    [
        ("x" * 21, "Menu", ROWS),
        ("Choose", "x" * 25, ROWS),
        ("Choose", "Menu", [("menu:a", "x" * 25)]),
        ("Choose", "Menu", []),
        ("Choose", "Menu", [(f"menu:{i}", "row") for i in range(11)]),
    ],
)
async def test_send_list_rejects_meta_limit_breaches(
    button: str, section: str, rows: list[tuple[str, str]]
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("must not post")

    with pytest.raises(ValueError):
        await send_list(client_with(handler), CFG, "919999999999", "body", button, section, rows)
```

- [ ] **Step 2: Run to verify they fail**

Run: `python -m pytest tests/test_whatsapp_inbound.py tests/test_whatsapp_sender.py -q`
Expected: FAIL (`list_reply` returns None; `send_list` import error).

- [ ] **Step 3: Implement**

`whatsapp_inbound.py`, replace the interactive branch:

```python
    if msg_type == "interactive":
        # Reply-button taps ("button_reply") and list-row taps ("list_reply", the greeting menu)
        # carry the same {id, title} shape, so both become an InboundInteractive.
        interactive = msg.get("interactive")
        if not isinstance(interactive, dict):
            return None
        reply_kind = interactive.get("type")
        if reply_kind not in ("button_reply", "list_reply"):
            return None
        reply = interactive.get(reply_kind)
        if not isinstance(reply, dict):
            return None
        button_id = reply.get("id")
        if not isinstance(button_id, str):
            return None
        return InboundInteractive(
            message_id=message_id,
            wa_id=wa_id,
            button_id=button_id,
            button_title=str(reply.get("title") or ""),
            timestamp=timestamp_str,
        )
```

`whatsapp_sender.py`, under `MAX_BUTTON_TITLE_LEN`:

```python
# Meta interactive LIST limits (the greeting menu has 4 options; reply buttons cap at 3).
MAX_LIST_ROWS = 10
MAX_LIST_ROW_TITLE_LEN = 24
MAX_LIST_BUTTON_LEN = 20
MAX_LIST_SECTION_TITLE_LEN = 24
```

and at the end of the file:

```python
async def send_list(
    http: httpx.AsyncClient,
    cfg: WhatsAppConfig,
    to: str,
    body_text: str,
    button_text: str,
    section_title: str,
    rows: Sequence[tuple[str, str]],
    timeout: float = 20.0,
) -> SendResult:
    """Send ONE interactive list message (one section). ``rows`` are (row id, row title)."""
    if not rows or len(rows) > MAX_LIST_ROWS:
        raise ValueError(f"send_list accepts 1-{MAX_LIST_ROWS} rows, got {len(rows)}")
    if len(button_text) > MAX_LIST_BUTTON_LEN:
        raise ValueError(f"list button text exceeds {MAX_LIST_BUTTON_LEN} chars")
    if len(section_title) > MAX_LIST_SECTION_TITLE_LEN:
        raise ValueError(f"list section title exceeds {MAX_LIST_SECTION_TITLE_LEN} chars")
    for _row_id, title in rows:
        if len(title) > MAX_LIST_ROW_TITLE_LEN:
            raise ValueError(f"list row title exceeds {MAX_LIST_ROW_TITLE_LEN} chars: {title!r}")
    payload = {
        "messaging_product": "whatsapp",
        "to": to,
        "type": "interactive",
        "interactive": {
            "type": "list",
            "body": {"text": body_text},
            "action": {
                "button": button_text,
                "sections": [
                    {
                        "title": section_title,
                        "rows": [{"id": row_id, "title": title} for row_id, title in rows],
                    }
                ],
            },
        },
    }
    return await _post_message(http, cfg, payload, timeout)
```

- [ ] **Step 4: Run to verify they pass**

Run: `python -m pytest tests/test_whatsapp_inbound.py tests/test_whatsapp_sender.py tests/test_whatsapp_webhook.py -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add backend/app/channels/whatsapp_inbound.py backend/app/channels/whatsapp_sender.py backend/tests/test_whatsapp_inbound.py backend/tests/test_whatsapp_sender.py
git commit -m "feat(channels): parse list-row taps and send interactive list messages

Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

### Task 6: Pure greeting menu and its four-language copy

**SHARED FILE (copy.py, test_copy.py): run sequentially with the complaint-intake plan.**

**Files:**
- Create: `backend/app/core/greeting_menu.py`, `backend/tests/core/test_greeting_menu.py`
- Modify: `backend/app/channels/copy.py` (new keys only), `backend/tests/test_copy.py`

**Interfaces:**
- Consumes: `copy_for`.
- Produces:
  - `MenuChoice = Literal["track", "return", "buy", "team"]`, `MENU_ROW_PREFIX = "menu:"`, `MENU_CHOICES: tuple[MenuChoice, ...] = ("track", "return", "buy", "team")`
  - `is_greeting(text: str) -> bool`
  - `parse_menu_row_id(row_id: str) -> MenuChoice | None`
  - `@dataclass(frozen=True) class MenuMessage: body: str; button: str; section_title: str; rows: tuple[tuple[str, str], ...]`
  - `menu_message(language: str) -> MenuMessage`, `menu_transcript(language: str) -> str`
  - `store_link_from_business(raw: str) -> str | None`, `buy_reply(language: str, store_link: str | None) -> str`
  - Copy keys: `menu_body`, `menu_button`, `menu_section`, `menu_row_track`, `menu_row_return`, `menu_row_buy`, `menu_row_team`, `menu_track_ask_order`, `menu_buy`, `menu_buy_no_link`.

- [ ] **Step 1: Write the failing tests**

`tests/core/test_greeting_menu.py`:

```python
import pytest

from app.channels.copy import SUPPORTED_LANGUAGES, copy_for
from app.core.greeting_menu import (
    MENU_CHOICES,
    buy_reply,
    is_greeting,
    menu_message,
    menu_transcript,
    parse_menu_row_id,
    store_link_from_business,
)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Hi, I'd like some help with my order.", True),
        ("hi i’d like some help with my order", True),
        ("HI", True),
        ("hii", True),
        ("Hiiii!!", True),
        ("hello", True),
        ("Hello \U0001F44B", True),
        ("hlo", True),
        ("hey", True),
        ("hi there", True),
        ("hello ji", True),
        ("hi team", True),
        ("", False),
        ("   ", False),
        ("hi where is my order", False),
        ("hi?", False),
        ("hi 3733", False),
        ("tavas3733", False),
        ("high", False),
        ("hilo", False),
        ("help", False),
        ("hi मेरा ऑर्डर", False),
        ("ok", False),
        ("Hi, I'd like some help with my order. It is late", False),
    ],
)
def test_is_greeting(text: str, expected: bool) -> None:
    assert is_greeting(text) is expected


@pytest.mark.parametrize(
    ("row_id", "expected"),
    [
        ("menu:track", "track"),
        ("menu:return", "return"),
        ("menu:buy", "buy"),
        ("menu:team", "team"),
        ("menu:TRACK", None),
        ("menu:", None),
        ("menu:track:x", None),
        (" menu:track", None),
        ("order:confirm:gid://shopify/Order/1", None),
        ("", None),
    ],
)
def test_parse_menu_row_id(row_id: str, expected: str | None) -> None:
    assert parse_menu_row_id(row_id) == expected


@pytest.mark.parametrize("language", SUPPORTED_LANGUAGES)
def test_menu_message_has_the_four_rows_in_order(language: str) -> None:
    menu = menu_message(language)
    assert [row_id for row_id, _title in menu.rows] == [f"menu:{c}" for c in MENU_CHOICES]
    assert menu.body == copy_for("menu_body", language)
    transcript = menu_transcript(language)
    assert transcript.startswith(menu.body)
    for _row_id, title in menu.rows:
        assert f"- {title}" in transcript


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ('{"website": "https://thetavas.com"}', "https://thetavas.com"),
        ('{"website": " https://thetavas.com "}', "https://thetavas.com"),
        ('{"website": "http://thetavas.com"}', None),
        ('{"website": ""}', None),
        ('{"website": 5}', None),
        ("[]", None),
        ("not json", None),
    ],
)
def test_store_link_from_business(raw: str, expected: str | None) -> None:
    assert store_link_from_business(raw) == expected


def test_buy_reply_with_and_without_a_link() -> None:
    with_link = buy_reply("en", "https://thetavas.com")
    assert with_link.endswith("https://thetavas.com")
    assert buy_reply("en", None) == copy_for("menu_buy_no_link", "en")
```

Append to `tests/test_copy.py`:

```python
MENU_KEYS = (
    "menu_body", "menu_button", "menu_section", "menu_row_track", "menu_row_return",
    "menu_row_buy", "menu_row_team", "menu_track_ask_order", "menu_buy", "menu_buy_no_link",
)


@pytest.mark.parametrize("key", MENU_KEYS)
def test_menu_key_has_every_language(key: str) -> None:
    for language in SUPPORTED_LANGUAGES:
        text = copy_for(key, language)
        assert isinstance(text, str) and text.strip(), (key, language)


@pytest.mark.parametrize(
    ("key", "limit"),
    [
        ("menu_button", 20), ("menu_section", 24), ("menu_row_track", 24),
        ("menu_row_return", 24), ("menu_row_buy", 24), ("menu_row_team", 24),
    ],
)
def test_menu_titles_fit_meta_list_limits(key: str, limit: int) -> None:
    for language in SUPPORTED_LANGUAGES:
        assert len(copy_for(key, language)) <= limit, (key, language)


def test_menu_buy_carries_the_store_link_slot_in_every_language() -> None:
    for language in SUPPORTED_LANGUAGES:
        assert "{store_link}" in copy_for("menu_buy", language)
        assert "{" not in copy_for("menu_buy_no_link", language)
```

- [ ] **Step 2: Run to verify they fail**

Run: `python -m pytest tests/core/test_greeting_menu.py tests/test_copy.py -q`
Expected: FAIL (module missing, `KeyError: 'menu_body'`).

- [ ] **Step 3: Implement**

Add to `_COPY` in `app/channels/copy.py` (after `"not_found"`):

```python
    # --- Greeting menu (chat quality improvements, 2026-12-09): fixed copy, no LLM. Meta list
    # limits: button <= 20 chars, section and row titles <= 24 (tests/test_copy.py).
    "menu_body": {
        "en": (
            "Hello! Welcome to Thetavas. How can we help you today? "
            "Tap the button below to choose an option."
        ),
        "hi": (
            "नमस्ते! Thetavas में आपका स्वागत है। आज हम आपकी क्या मदद करें? "
            "विकल्प चुनने के लिए नीचे दिया बटन दबाएँ।"
        ),
        "hinglish": (
            "Namaste! Thetavas mein aapka swagat hai. Aaj hum aapki kya madad karein? "
            "Option chunne ke liye neeche button dabayein."
        ),
        "gu": (
            "નમસ્તે! Thetavas માં તમારું સ્વાગત છે. આજે અમે તમારી શું મદદ કરીએ? "
            "વિકલ્પ પસંદ કરવા નીચેનું બટન દબાવો."
        ),
    },
    "menu_button": {
        "en": "Choose an option",
        "hi": "विकल्प चुनें",
        "hinglish": "Option chunein",
        "gu": "વિકલ્પ પસંદ કરો",
    },
    "menu_section": {
        "en": "How can we help?",
        "hi": "हम कैसे मदद करें?",
        "hinglish": "Kaise madad karein?",
        "gu": "અમે કેવી રીતે મદદ કરીએ?",
    },
    "menu_row_track": {
        "en": "Track my order",
        "hi": "मेरा ऑर्डर ट्रैक करें",
        "hinglish": "Order track karein",
        "gu": "મારો ઓર્ડર ટ્રેક કરો",
    },
    "menu_row_return": {
        "en": "Return or exchange",
        "hi": "रिटर्न या एक्सचेंज",
        "hinglish": "Return ya exchange",
        "gu": "રિટર્ન અથવા એક્સચેન્જ",
    },
    "menu_row_buy": {
        "en": "Help choosing or buying",
        "hi": "चुनने या खरीदने में मदद",
        "hinglish": "Choose/buy mein help",
        "gu": "પસંદગી/ખરીદીમાં મદદ",
    },
    "menu_row_team": {
        "en": "Talk to the team",
        "hi": "टीम से बात करें",
        "hinglish": "Team se baat karein",
        "gu": "ટીમ સાથે વાત કરો",
    },
    "menu_track_ask_order": {
        "en": (
            "Please share your order number (it looks like tavas1234). For your privacy, we "
            "share order details only with the WhatsApp number that placed the order."
        ),
        "hi": (
            "कृपया अपना ऑर्डर नंबर भेजें (यह tavas1234 जैसा दिखता है)। आपकी गोपनीयता के लिए, "
            "हम ऑर्डर की जानकारी केवल उसी WhatsApp नंबर पर देते हैं जिससे ऑर्डर किया गया था।"
        ),
        "hinglish": (
            "Please apna order number bhejiye (yeh tavas1234 jaisa dikhta hai). Aapki privacy "
            "ke liye, hum order ki details sirf usi WhatsApp number par dete hain jisse order "
            "kiya gaya tha."
        ),
        "gu": (
            "કૃપા કરીને તમારો ઓર્ડર નંબર મોકલો (તે tavas1234 જેવો દેખાય છે). તમારી ગોપનીયતા "
            "માટે, અમે ઓર્ડરની માહિતી ફક્ત એ જ WhatsApp નંબર પર આપીએ છીએ જેનાથી ઓર્ડર "
            "કરવામાં આવ્યો હતો."
        ),
    },
    # {store_link} is interpolated via str.format() (core/greeting_menu.buy_reply).
    "menu_buy": {
        "en": (
            "Happy to help you choose! Tell us what you are looking for, such as a style, "
            "colour or size. You can also browse the full collection here: {store_link}"
        ),
        "hi": (
            "आपकी पसंद में मदद करके हमें खुशी होगी! बताइए आप क्या ढूँढ रहे हैं, जैसे कोई "
            "स्टाइल, रंग या साइज़। आप पूरा कलेक्शन यहाँ भी देख सकते हैं: {store_link}"
        ),
        "hinglish": (
            "Aapko choose karne mein help karke khushi hogi! Bataiye aap kya dhoondh rahe "
            "hain, jaise koi style, colour ya size. Poora collection yahan bhi dekh sakte "
            "hain: {store_link}"
        ),
        "gu": (
            "તમને પસંદ કરવામાં મદદ કરીને અમને આનંદ થશે! કહો તમે શું શોધી રહ્યા છો, જેમ કે "
            "કોઈ સ્ટાઇલ, રંગ કે સાઇઝ. તમે આખું કલેક્શન અહીં પણ જોઈ શકો છો: {store_link}"
        ),
    },
    "menu_buy_no_link": {
        "en": (
            "Happy to help you choose! Tell us what you are looking for, such as a style, "
            "colour or size."
        ),
        "hi": (
            "आपकी पसंद में मदद करके हमें खुशी होगी! बताइए आप क्या ढूँढ रहे हैं, जैसे कोई "
            "स्टाइल, रंग या साइज़।"
        ),
        "hinglish": (
            "Aapko choose karne mein help karke khushi hogi! Bataiye aap kya dhoondh rahe "
            "hain, jaise koi style, colour ya size."
        ),
        "gu": (
            "તમને પસંદ કરવામાં મદદ કરીને અમને આનંદ થશે! કહો તમે શું શોધી રહ્યા છો, જેમ કે "
            "કોઈ સ્ટાઇલ, રંગ કે સાઇઝ."
        ),
    },
```

`app/core/greeting_menu.py`:

```python
"""Greeting menu (chat quality improvements, 2026-12-09): pure detection, row ids and copy.

201 production chats opened with WhatsApp's pre-filled "Hi, I'd like some help with my order.";
87% of those senders had no order under their phone, and asking them for an order ID lost most of
them. A greeting now gets ONE fixed list menu (no LLM), and a tapped row is routed
deterministically by core/conversation.py. Conservative: any digit, "?" or non-Latin word means
real content, which goes to the normal pipeline.
"""

import json
import re
import unicodedata
from dataclasses import dataclass
from typing import Final, Literal

from app.channels.copy import copy_for

MenuChoice = Literal["track", "return", "buy", "team"]
MENU_ROW_PREFIX: Final = "menu:"
MENU_CHOICES: Final[tuple[MenuChoice, ...]] = ("track", "return", "buy", "team")
_ROW_COPY_KEYS: Final[dict[MenuChoice, str]] = {
    "track": "menu_row_track",
    "return": "menu_row_return",
    "buy": "menu_row_buy",
    "team": "menu_row_team",
}

# The WhatsApp pre-filled opener after _normalise (apostrophes dropped, punctuation to spaces).
_PREFILLED_OPENER: Final = "hi id like some help with my order"
# hi / hii / hiii, hello / helo / hellooo, hlo, hey.
_GREETING_WORD_RE: Final = re.compile(r"(?:h+i+|hel+o+|hlo+|hey+)\Z")
# Words that may follow the greeting word without making it a request.
_FILLERS: Final = frozenset({"there", "ji", "sir", "maam", "mam", "dear", "team"})


def _normalise(text: str) -> str:
    folded = unicodedata.normalize("NFKC", text).lower()
    folded = folded.replace("’", "").replace("'", "")
    return " ".join(re.sub(r"[^a-z0-9]+", " ", folded).split())


def is_greeting(text: str) -> bool:
    """True for the pre-filled opener or a bare greeting ("hi", "hello ji")."""
    if "?" in text or any(ch.isdigit() for ch in text):
        return False
    if any(ch.isalpha() and not ch.isascii() for ch in text):
        return False
    normalised = _normalise(text)
    if normalised == _PREFILLED_OPENER:
        return True
    tokens = normalised.split()
    if not tokens or len(tokens) > 2:
        return False
    if not _GREETING_WORD_RE.match(tokens[0]):
        return False
    return all(token in _FILLERS for token in tokens[1:])


def parse_menu_row_id(row_id: str) -> MenuChoice | None:
    """The menu choice for a tapped row id ("menu:track"), or None for any other id."""
    if not row_id.startswith(MENU_ROW_PREFIX):
        return None
    tail = row_id[len(MENU_ROW_PREFIX):]
    for choice in MENU_CHOICES:
        if tail == choice:
            return choice
    return None


@dataclass(frozen=True)
class MenuMessage:
    body: str
    button: str
    section_title: str
    rows: tuple[tuple[str, str], ...]


def menu_message(language: str) -> MenuMessage:
    return MenuMessage(
        body=copy_for("menu_body", language),
        button=copy_for("menu_button", language),
        section_title=copy_for("menu_section", language),
        rows=tuple(
            (f"{MENU_ROW_PREFIX}{choice}", copy_for(_ROW_COPY_KEYS[choice], language))
            for choice in MENU_CHOICES
        ),
    )


def menu_transcript(language: str) -> str:
    """The text persisted for the menu turn: what the admin thread and the LLM history see."""
    menu = menu_message(language)
    return "\n".join([menu.body, *(f"- {title}" for _row_id, title in menu.rows)])


def store_link_from_business(raw: str) -> str | None:
    """The https store website from the owner-editable business knowledge JSON, or None."""
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    website = data.get("website")
    if not isinstance(website, str):
        return None
    link = website.strip()
    return link if link.startswith("https://") and " " not in link else None


def buy_reply(language: str, store_link: str | None) -> str:
    if store_link:
        return copy_for("menu_buy", language).format(store_link=store_link)
    return copy_for("menu_buy_no_link", language)
```

- [ ] **Step 4: Run to verify they pass**

Run: `python -m pytest tests/core/test_greeting_menu.py tests/test_copy.py -q`, `ruff check .`, `mypy app`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add backend/app/core/greeting_menu.py backend/app/channels/copy.py backend/tests/core/test_greeting_menu.py backend/tests/test_copy.py
git commit -m "feat(core): greeting detection and four-language list menu copy

Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

### Task 7: Conversation: send the menu on a greeting, route taps deterministically

**SHARED FILE (conversation.py): run sequentially with the complaint-intake plan.**

**Files:**
- Modify: `backend/app/core/conversation.py` (`run_turn` signature, new ContextVar + helpers, `_answer_batch` reply selection and send step, `_agent_reply` `forced_intent`)
- Test: create `backend/tests/core/test_greeting_menu_wiring.py`

**Interfaces:**
- Consumes: Task 5 `send_list`; Task 6 `MenuChoice`, `is_greeting`, `menu_message`, `menu_transcript`, `store_link_from_business`, `buy_reply`; `customer_support.HANDOFF_MESSAGE`; `KnowledgeLoader(...).get("business")`.
- Produces:
  - `async def run_turn(c: Container, event: InboundText, budget_seconds: float | None = None, siblings: Sequence[InboundText] = (), menu_choice: MenuChoice | None = None) -> None`
  - `_agent_reply(..., *, case_open: bool = False, forced_intent: Intent | None = None)`
  - Behaviour: greeting + no open case -> one list message, transcript persisted, no LLM; `team` -> existing case path; `track` with 0 orders -> `menu_track_ask_order`; `track` with orders -> `order_tracking` agent, router skipped; `return` -> `policy` agent, router skipped; `buy` -> `buy_reply` with the store link, no LLM.

- [ ] **Step 1: Write the failing tests**

```python
"""run_turn-level greeting menu: one list menu on a greeting, deterministic row taps."""

from datetime import UTC, datetime

import pytest

from app.admin.controls import AdminControls, save_controls
from app.agents.base import AgentContext, AgentReply
from app.channels.copy import copy_for
from app.channels.whatsapp_sender import SendResult
from app.core import conversation as conv
from app.core.greeting_menu import buy_reply, menu_transcript
from app.deps import Container
from app.store.base import MappingUpsert
from tests.core.harness import PHONE, Harness, event

OWNER = "+919925491610"


@pytest.fixture
def lists(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, tuple[tuple[str, str], ...]]]:
    sent: list[tuple[str, tuple[tuple[str, str], ...]]] = []

    async def fake_send_list(
        http: object, cfg: object, to: str, body_text: str, button_text: str,
        section_title: str, rows: object, timeout: float = 20.0,
    ) -> SendResult:
        sent.append((body_text, tuple(rows)))  # type: ignore[arg-type]
        return SendResult(ok=True, status_code=200, wamid="wamid.list", error=None)

    monkeypatch.setattr(conv, "send_list", fake_send_list)
    return sent


@pytest.fixture
def intents(h: Harness, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    seen: list[str] = []

    async def agent(context: AgentContext, intent: str, c: Container) -> AgentReply:
        seen.append(intent)
        h.contexts.append(context)
        return AgentReply(text=f"agent:{intent}")

    async def no_orders(*args: object, **kwargs: object) -> list[object]:
        return []

    async def no_recovery(*args: object, **kwargs: object) -> tuple[list[object], None]:
        return [], None

    monkeypatch.setattr(conv, "_run_agent", agent)
    monkeypatch.setattr(conv, "resolve_by_phone", no_orders)
    monkeypatch.setattr(conv, "_recover_order_by_name", no_recovery)
    return seen


@pytest.fixture
def classified(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []

    async def fake_classify(*args: object, **kwargs: object) -> str:
        calls.append("called")
        return "customer_support"

    monkeypatch.setattr(conv, "classify_intent", fake_classify)
    return calls


async def _last_assistant(h: Harness) -> str:
    thread = await h.c.conversations.find_messages_by_user_id(PHONE, limit=20)
    return [m.content for m in thread if m.role == "assistant"][-1]


async def _seed_order(h: Harness) -> None:
    mapping = MappingUpsert(
        order_gid="gid://shopify/Order/9", order_name="tavas3733", order_number_int=3733,
        phone_e164=PHONE, customer_name="A", email=None, language="en",
        financial_status_at_create="PENDING", is_cod=True,
    )
    await h.c.ingest.ingest_order_created("wh-menu-1", "orders/create", mapping, None)


@pytest.mark.parametrize("text", ["Hi, I'd like some help with my order.", "hii"])
async def test_greeting_gets_one_list_menu_and_no_llm(
    h: Harness, lists: list[object], intents: list[str], classified: list[str], text: str
) -> None:
    await conv.run_turn(h.c, event(text, "wamid.g1"))
    assert len(lists) == 1
    assert [row_id for row_id, _t in lists[0][1]] == [  # type: ignore[index]
        "menu:track", "menu:return", "menu:buy", "menu:team",
    ]
    assert h.sent == []
    assert intents == [] and classified == []
    assert await _last_assistant(h) == menu_transcript("en")


async def test_greeting_in_shadow_mode_is_persisted_but_not_sent(
    h: Harness, lists: list[object]
) -> None:
    await save_controls(h.c.config, AdminControls(send_mode="shadow"))
    await conv.run_turn(h.c, event("hi", "wamid.g2"))
    assert lists == []
    assert await _last_assistant(h) == menu_transcript("en")


async def test_greeting_with_an_open_case_goes_to_the_agent(
    h: Harness, lists: list[object], intents: list[str]
) -> None:
    cid = await h.conversation_id()
    await h.c.cases.open_case(cid, PHONE, "courier", "normal", datetime.now(UTC))
    await conv.run_turn(h.c, event("hi", "wamid.g3"))
    assert lists == []
    assert intents == ["customer_support"]


async def test_free_text_after_the_menu_is_classified_as_today(
    h: Harness, lists: list[object], intents: list[str], classified: list[str]
) -> None:
    await conv.run_turn(h.c, event("hi", "wamid.g4"))
    await conv.run_turn(h.c, event("do you have this in blue", "wamid.g5"))
    assert classified == ["called"]
    assert intents == ["customer_support"]


async def test_track_tap_without_orders_asks_for_the_order_number(
    h: Harness, intents: list[str], classified: list[str]
) -> None:
    await conv.run_turn(h.c, event("Track my order", "wamid.t1"), menu_choice="track")
    assert h.sent == [copy_for("menu_track_ask_order", "en")]
    assert intents == [] and classified == []


async def test_track_tap_with_orders_uses_order_tracking_without_the_router(
    h: Harness, intents: list[str], classified: list[str]
) -> None:
    await _seed_order(h)
    await conv.run_turn(h.c, event("Track my order", "wamid.t2"), menu_choice="track")
    assert intents == ["order_tracking"]
    assert classified == []
    assert h.sent == ["agent:order_tracking"]


async def test_return_tap_uses_the_policy_agent_without_the_router(
    h: Harness, intents: list[str], classified: list[str]
) -> None:
    await conv.run_turn(h.c, event("Return or exchange", "wamid.t3"), menu_choice="return")
    assert intents == ["policy"]
    assert classified == []


async def test_buy_tap_sends_the_fixed_reply_with_the_store_link(
    h: Harness, intents: list[str], classified: list[str]
) -> None:
    await conv.run_turn(h.c, event("Help choosing or buying", "wamid.t4"), menu_choice="buy")
    assert h.sent == [buy_reply("en", "https://thetavas.myshopify.com")]
    assert intents == [] and classified == []


async def test_team_tap_opens_a_case_acks_and_pages_the_owner(
    h: Harness, intents: list[str], classified: list[str]
) -> None:
    await save_controls(h.c.config, AdminControls(send_mode="live", owner_alert_number=OWNER))
    await conv.run_turn(h.c, event("Talk to the team", "wamid.t5"), menu_choice="team")
    assert h.sent == [copy_for("case_opened", "en")]
    assert await h.c.cases.get_open(await h.conversation_id()) is not None
    assert len(h.ops_alerts) == 1
    assert intents == [] and classified == []
```

(The store link expectation reads the shipped seed `app/knowledge/seeds/business.json`, `"website": "https://thetavas.myshopify.com"`; the harness patches only `assemble_all`, not `get`.)

- [ ] **Step 2: Run to verify they fail**

Run: `python -m pytest tests/core/test_greeting_menu_wiring.py -q`
Expected: FAIL (`run_turn() got an unexpected keyword argument 'menu_choice'`, no list sent).

- [ ] **Step 3: Implement**

Imports in `conversation.py`:

```python
from app.channels.whatsapp_sender import (
    WhatsAppSendError,
    send_list,
    send_ops_alert,
    send_text,
    send_typing_indicator,
)
from app.core.greeting_menu import (
    MenuChoice,
    buy_reply,
    is_greeting,
    menu_message,
    menu_transcript,
    store_link_from_business,
)
```

Module level, after `_turn_deadline`:

```python
# The greeting-menu row the customer tapped (spec 2026-12-09), set by run_turn for a menu tap and
# consumed by the FIRST batch this invocation answers, so a follow-up round never reuses it. A tap
# that lands while another invocation leads the conversation loses the choice and is classified
# from its row title like any text: a safe degradation.
_menu_choice: ContextVar[MenuChoice | None] = ContextVar("menu_choice", default=None)

# Tapped rows answered by an agent skip the LLM router entirely (no intent guess).
_MENU_INTENTS: dict[MenuChoice, Intent] = {"track": "order_tracking", "return": "policy"}


def _take_menu_choice() -> MenuChoice | None:
    choice = _menu_choice.get()
    if choice is not None:
        _menu_choice.set(None)
    return choice
```

`run_turn`: add the parameter `menu_choice: MenuChoice | None = None` (last), document it in the docstring ("set for a greeting-menu row tap; routes that tap deterministically"), and set/reset it next to the deadline token:

```python
    deadline_token = _turn_deadline.set(monotonic_now() + timeout)
    menu_token = _menu_choice.set(menu_choice)
    try:
        ...  # unchanged
    finally:
        _turn_deadline.reset(deadline_token)
        _menu_choice.reset(menu_token)
```

New helper after `_open_case_or_none`:

```python
async def _store_link(c: Container) -> str | None:
    """The store website from the owner-editable business knowledge, or None. Never raises."""
    try:
        raw = await KnowledgeLoader(c.config_repo, SEEDS_DIR).get("business")
    except Exception as exc:
        logger.warning("store link lookup failed: type=%s", type(exc).__name__)
        return None
    return store_link_from_business(raw)
```

In `_answer_batch`, replace the reply selection (from `handoff = False` through the end of the Task 4 `else:` arm) with:

```python
    handoff = False
    send_menu = False
    menu_choice = _take_menu_choice()
    language = controls.default_language
    # The complaint-intake plan adds "and no open intake" here.
    greeting_allowed = existing_case is None
    if menu_choice is None and greeting_allowed and is_greeting(batch.text):
        # The pre-filled opener or a bare greeting: ONE fixed list menu, no LLM call. The
        # transcript (body + options) is what is persisted, so history and the admin see it.
        reply_text = menu_transcript(language)
        send_menu = True
    elif menu_choice == "team":
        # The existing immediate handoff: the case flow below opens the case, replaces this with
        # the fixed 48-hour ack and pages the owner.
        reply_text = customer_support.HANDOFF_MESSAGE
        handoff = True
    elif menu_choice == "track" and order_count == 0:
        reply_text = copy_for("menu_track_ask_order", language)
    elif menu_choice == "buy":
        reply_text = buy_reply(language, await _store_link(c))
    elif llm is None:
        await record_event(c, KIND_TURN_FALLBACK, "llm_not_configured")
        reply_text = copy_for("error_fallback", language)
    else:
        provider, model, api_key, extra_params = llm
        resilient = ResilientProvider(provider, controls.llm_backup_model or None)
        try:
            reply_text, handoff = await _agent_reply(
                c, batch_event, history, phone, is_vip,
                (resilient, model, api_key, extra_params), controls,
                case_open=existing_case is not None,
                forced_intent=_MENU_INTENTS.get(menu_choice) if menu_choice else None,
            )
        except Exception:
            logger.exception("agent dispatch failed; degrading to the fixed fallback reply")
            await record_event(c, KIND_TURN_FALLBACK, "agent_exception")
            reply_text = copy_for("error_fallback", language)
            handoff = False
        if resilient.exhausted:
            await record_event(c, KIND_TURN_FALLBACK, "llm_unavailable")
```

(Keep the two existing explanatory comments of the `except Exception:` arm and of the Task 4 `llm_unavailable` line verbatim.)

Replace the send step:

```python
    async with timed("send_text"):
        if send_menu:
            menu = menu_message(controls.default_language)
            result = await send_list(
                c.http, wa_cfg, event.wa_id, menu.body, menu.button, menu.section_title,
                menu.rows,
            )
        else:
            result = await send_text(c.http, wa_cfg, event.wa_id, reply_text)
```

In `_agent_reply`, add `forced_intent: Intent | None = None` after `case_open`, and replace the classify block:

```python
    if forced_intent is not None:
        # A greeting-menu tap: the customer chose the topic, so no LLM intent guess.
        intent: Intent = forced_intent
    else:
        async with timed("classify_intent"):
            intent = await classify_intent(
                provider, model, api_key, event.text, history=history,
                extra_params=extra_params,
            )
```

- [ ] **Step 4: Run to verify they pass**

Run: `python -m pytest tests/core -q`, then the full suite, `ruff check .`, `mypy app`.
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add backend/app/core/conversation.py backend/tests/core/test_greeting_menu_wiring.py
git commit -m "feat(core): greeting list menu and deterministic menu-row routing

Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

### Task 8: Webhook routes menu-row taps to `run_turn`

**SHARED FILE (whatsapp.py): run sequentially with the complaint-intake plan.**

**Files:**
- Modify: `backend/app/channels/whatsapp.py` (events loop, before the `(InboundButton, InboundInteractive)` branch)
- Test: `backend/tests/test_whatsapp_webhook.py` (append)

**Interfaces:**
- Consumes: `parse_menu_row_id` (Task 6), `run_turn(..., menu_choice=...)` (Task 7).
- Produces: an `InboundInteractive` whose id parses as a menu row runs ONE turn with `InboundText(text=<row title>)` and `menu_choice`; it never reaches `dispatch_button`. Any other tap is unchanged.

- [ ] **Step 1: Write the failing tests**

```python
def _list_tap(row_id: str, title: str, message_id: str) -> bytes:
    return json.dumps(envelope({
        "from": "919999999999", "id": message_id, "timestamp": "1", "type": "interactive",
        "interactive": {"type": "list_reply", "list_reply": {"id": row_id, "title": title}},
    })).encode()


async def test_menu_row_tap_runs_one_turn_with_the_choice_and_no_button_dispatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    turns: list[tuple[str, object]] = []
    dispatched: list[object] = []

    async def spy_run_turn(c, event, budget_seconds=None, siblings=(), menu_choice=None):
        turns.append((event.text, menu_choice))

    async def spy_dispatch(c, event):
        dispatched.append(event)

    monkeypatch.setattr("app.channels.whatsapp.run_turn", spy_run_turn)
    monkeypatch.setattr("app.channels.whatsapp.dispatch_button", spy_dispatch)
    await get_container().config.set_plain("send_mode", "live")
    body = _list_tap("menu:track", "Track my order", "wamid.menu1")
    resp = await post(body, {"X-Hub-Signature-256": sign(body)})
    assert resp.status_code == 200
    assert turns == [("Track my order", "track")]
    assert dispatched == []


async def test_unknown_interactive_id_still_goes_to_button_dispatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    turns: list[object] = []
    dispatched: list[object] = []

    async def spy_run_turn(c, event, budget_seconds=None, siblings=(), menu_choice=None):
        turns.append(event)

    async def spy_dispatch(c, event):
        dispatched.append(event)

    monkeypatch.setattr("app.channels.whatsapp.run_turn", spy_run_turn)
    monkeypatch.setattr("app.channels.whatsapp.dispatch_button", spy_dispatch)
    await get_container().config.set_plain("send_mode", "live")
    body = _list_tap("menu:unknown", "Something", "wamid.menu2")
    resp = await post(body, {"X-Hub-Signature-256": sign(body)})
    assert resp.status_code == 200
    assert turns == []
    assert len(dispatched) == 1
```

- [ ] **Step 2: Run to verify they fail**

Run: `python -m pytest tests/test_whatsapp_webhook.py -q -k "menu_row_tap or unknown_interactive"`
Expected: first test FAILS (tap went to dispatch_button).

- [ ] **Step 3: Implement**

Import in `whatsapp.py`: `from app.core.greeting_menu import parse_menu_row_id`. In the events loop insert, before `elif isinstance(event, (InboundButton, InboundInteractive)):`:

```python
            elif isinstance(event, InboundInteractive) and (
                menu_choice := parse_menu_row_id(event.button_id)
            ) is not None:
                # A greeting-menu row tap (spec 2026-12-09): a normal conversation turn whose
                # topic the customer chose, so it is routed deterministically, never via the LLM
                # router. run_turn applies the send_mode kill switch itself.
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    logger.warning(
                        "request budget spent; skipping menu tap %s", event.message_id
                    )
                else:
                    tapped = InboundText(
                        message_id=event.message_id,
                        wa_id=event.wa_id,
                        text=event.button_title or menu_choice,
                        timestamp=event.timestamp,
                    )
                    await run_turn(c, tapped, budget_seconds=remaining, menu_choice=menu_choice)
```

- [ ] **Step 4: Run to verify they pass**

Run: `python -m pytest tests/test_whatsapp_webhook.py -q` then the full suite.
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add backend/app/channels/whatsapp.py backend/tests/test_whatsapp_webhook.py
git commit -m "feat(channels): route greeting-menu row taps to a deterministic turn

Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

---

## PHASE 3 — Resend a timed-out shipped/delivered notification once (no schema)

### Task 9: Pure notification guard (table-driven)

**Files:**
- Create: `backend/app/core/notify_guard.py`, `backend/tests/core/test_notify_guard.py`

**Interfaces:**
- Produces:
  - Constants `KIND_SHIPPED = "fulfillment_shipped"`, `KIND_DELIVERED = "fulfillment_delivered"`, `KIND_OUT_FOR_DELIVERY = "fulfillment_out_for_delivery"`, `KIND_DELAYED = "fulfillment_delayed_in_transit"`, `REQUEUE_ON_TIMEOUT_KINDS`, `PROACTIVE_KINDS`, `INLINE_TIMEOUT_CODE = "inline_timeout"`, `STALE_SUPPRESS_CODE = "stale"`, `RESEND_TIMEOUT_CODE = "resend_timeout"`.
  - `@dataclass(frozen=True) class FulfillmentNotifyState: order_gid: str; order_cancelled: bool; shipment_status: str | None; delivery_confirmation_state: str | None`
  - `kind_of(dedupe_key: str) -> str`, `should_requeue_inline_timeout(kind: str, failure_code: str, retry_count: int) -> bool`, `needs_stale_check(kind: str, retry_count: int) -> bool`, `is_resend(kind: str, retry_count: int) -> bool`, `is_stale_notification(kind: str, state: FulfillmentNotifyState | None) -> bool`.

- [ ] **Step 1: Write the failing tests**

```python
import pytest

from app.core.notify_guard import (
    FulfillmentNotifyState,
    is_resend,
    is_stale_notification,
    kind_of,
    needs_stale_check,
    should_requeue_inline_timeout,
)

S, D = "fulfillment_shipped", "fulfillment_delivered"
OFD, DLY = "fulfillment_out_for_delivery", "fulfillment_delayed_in_transit"
OC = "order_confirmation"


def _st(status: str | None = None, conf: str | None = None, cancelled: bool = False) -> (
    FulfillmentNotifyState
):
    return FulfillmentNotifyState("gid://shopify/Order/1", cancelled, status, conf)


@pytest.mark.parametrize(
    ("key", "kind"),
    [
        ("fulfillment_shipped:gid://shopify/Fulfillment/1", S),
        ("order_created:gid://shopify/Order/1", "order_created"),
        ("no-colon", "no-colon"),
    ],
)
def test_kind_of(key: str, kind: str) -> None:
    assert kind_of(key) == kind


@pytest.mark.parametrize(
    ("kind", "code", "retry_count", "expected"),
    [
        (S, "inline_timeout", 0, True),
        (D, "inline_timeout", 0, True),
        (S, "inline_timeout", 1, False),
        (S, "inline_error", 0, False),
        (OC, "inline_timeout", 0, False),
        ("order_created", "inline_timeout", 0, False),
        (OFD, "inline_timeout", 0, False),
        (DLY, "inline_timeout", 0, False),
    ],
)
def test_should_requeue_inline_timeout(kind: str, code: str, retry_count: int, expected: bool) -> None:
    assert should_requeue_inline_timeout(kind, code, retry_count) is expected


@pytest.mark.parametrize(
    ("kind", "retry_count", "stale_check", "resend"),
    [
        (S, 0, False, False),
        (S, 1, True, True),
        (D, 1, True, True),
        (OFD, 0, True, False),
        (DLY, 0, True, False),
        ("order_created", 1, False, False),
    ],
)
def test_needs_stale_check_and_is_resend(
    kind: str, retry_count: int, stale_check: bool, resend: bool
) -> None:
    assert needs_stale_check(kind, retry_count) is stale_check
    assert is_resend(kind, retry_count) is resend


@pytest.mark.parametrize(
    ("kind", "state", "expected"),
    [
        (S, None, False),
        (D, None, False),
        (OFD, None, True),
        (DLY, None, True),
        (S, _st(), False),
        (S, _st("in_transit"), False),
        (S, _st("delivered"), True),
        (S, _st("rto"), True),
        (S, _st("failure"), True),
        (S, _st(conf="pending"), True),
        (S, _st(cancelled=True), True),
        (D, _st("delivered", "sent"), False),
        (D, _st("rto"), True),
        (D, _st(conf="rto"), True),
        (D, _st(cancelled=True), True),
        (OFD, _st("out_for_delivery"), False),
        (OFD, _st("delivered"), True),
        (OFD, _st(conf="pending"), True),
        (DLY, _st("in_transit"), False),
        (DLY, _st("out_for_delivery"), True),
        (DLY, _st("rto"), True),
        (DLY, _st(cancelled=True), True),
        ("order_created", _st(cancelled=True), False),
    ],
)
def test_is_stale_notification(
    kind: str, state: FulfillmentNotifyState | None, expected: bool
) -> None:
    assert is_stale_notification(kind, state) is expected
```

- [ ] **Step 2: Run to verify it fails**

Run: `python -m pytest tests/core/test_notify_guard.py -q`
Expected: FAIL (module missing).

- [ ] **Step 3: Implement**

```python
"""Pure rules for re-sending and gating fulfillment notifications (chat quality, 2026-12-09).

An inline send that times out has an UNKNOWN outcome (Meta may have accepted it). By the owner's
2026-12-09 decision a shipped/delivered notification is requeued ONCE anyway (a rare duplicate is
accepted); an order confirmation never is. Before a resend, and before any proactive message, the
order's current state is checked so a notification the order has moved past is dropped as stale.
"""

from dataclasses import dataclass
from typing import Final

KIND_SHIPPED: Final = "fulfillment_shipped"
KIND_DELIVERED: Final = "fulfillment_delivered"
KIND_OUT_FOR_DELIVERY: Final = "fulfillment_out_for_delivery"
KIND_DELAYED: Final = "fulfillment_delayed_in_transit"
REQUEUE_ON_TIMEOUT_KINDS: Final = frozenset({KIND_SHIPPED, KIND_DELIVERED})
PROACTIVE_KINDS: Final = frozenset({KIND_OUT_FOR_DELIVERY, KIND_DELAYED})
_GUARDED_KINDS: Final = REQUEUE_ON_TIMEOUT_KINDS | PROACTIVE_KINDS

INLINE_TIMEOUT_CODE: Final = "inline_timeout"
STALE_SUPPRESS_CODE: Final = "stale"
RESEND_TIMEOUT_CODE: Final = "resend_timeout"

_RETURNED: Final = frozenset({"rto", "failure"})
_FINISHED: Final = frozenset({"delivered", "rto", "failure"})


@dataclass(frozen=True)
class FulfillmentNotifyState:
    """What the mirror knows now about the order behind one fulfillment notification."""

    order_gid: str
    order_cancelled: bool
    # Our normalized shipment_status (ad2ship-derived), None when never checked.
    shipment_status: str | None
    # pending_delivery_confirmations.state; None when no "delivered" webhook was ever seen.
    delivery_confirmation_state: str | None


def kind_of(dedupe_key: str) -> str:
    """The outbound kind is the dedupe_key prefix (shopify_webhook builds both the same way)."""
    return dedupe_key.split(":", 1)[0]


def should_requeue_inline_timeout(kind: str, failure_code: str, retry_count: int) -> bool:
    return (
        kind in REQUEUE_ON_TIMEOUT_KINDS
        and failure_code == INLINE_TIMEOUT_CODE
        and retry_count == 0
    )


def is_resend(kind: str, retry_count: int) -> bool:
    return kind in REQUEUE_ON_TIMEOUT_KINDS and retry_count >= 1


def needs_stale_check(kind: str, retry_count: int) -> bool:
    return kind in PROACTIVE_KINDS or is_resend(kind, retry_count)


def is_stale_notification(kind: str, state: FulfillmentNotifyState | None) -> bool:
    """True when the order has moved past this notification, so it must not be sent.

    A missing state (fulfillment not mirrored) keeps today's behaviour for shipped/delivered
    (send) but drops a proactive message, which is only ever created from mirrored data."""
    if kind not in _GUARDED_KINDS:
        return False
    if state is None:
        return kind in PROACTIVE_KINDS
    if state.order_cancelled:
        return True
    status = state.shipment_status
    confirmation = state.delivery_confirmation_state
    if kind == KIND_DELIVERED:
        return status in _RETURNED or confirmation == "rto"
    if kind == KIND_DELAYED:
        return status in _FINISHED or status == "out_for_delivery" or confirmation is not None
    return status in _FINISHED or confirmation is not None
```

- [ ] **Step 4: Run to verify it passes**

Run: `python -m pytest tests/core/test_notify_guard.py -q`, `ruff check .`, `mypy app`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add backend/app/core/notify_guard.py backend/tests/core/test_notify_guard.py
git commit -m "feat(core): pure resend and stale-notification rules

Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

### Task 10: Store: resend bookkeeping and notify state (memory + Postgres + contract tests)

**SHARED FILE (store/base.py, memory.py, postgres.py): run sequentially with the complaint-intake plan.**

**Files:**
- Modify: `backend/app/store/base.py`, `backend/app/store/memory.py`, `backend/app/store/postgres.py`
- Test: create `backend/tests/store/test_notify_store.py`

**Interfaces:**
- Consumes: `FulfillmentNotifyState` (Task 9).
- Produces:
  - `OutboundClaim.retry_count: int = 0` (populated by `claim_queued_outbound` and `claim_outbound_by_id` in both stores).
  - `INLINE_TIMEOUT_REQUEUED_CODE = "inline_timeout_requeued"` in `store/base.py`.
  - `IngestStore.requeue_inline_timeout_once(self, id: int) -> bool` — `processing -> queued`, `retry_count 0 -> 1`, `last_error_code = INLINE_TIMEOUT_REQUEUED_CODE`, only if `state = 'processing' AND retry_count = 0`.
  - `IngestStore.mark_outbound_suppressed(self, id: int, code: str | None = None) -> None` — when `code` is given it is written to `last_error_code`.
  - `IngestStore.get_fulfillment_notify_state(self, fulfillment_gid: str) -> FulfillmentNotifyState | None`.

- [ ] **Step 1: Write the failing contract tests**

```python
"""Resend bookkeeping + notify-state contract: in-memory always, Postgres when TEST_DATABASE_URL is
set (the SCRATCH project, never production)."""

import os
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime

import pytest

from app.core.notify_guard import FulfillmentNotifyState
from app.shopify.models import Fulfillment, Order
from app.store.base import INLINE_TIMEOUT_REQUEUED_CODE, IngestStore, OutboundDraft
from app.store.memory import InMemoryIngestStore
from app.store.pg_factory import LazyPool
from app.store.postgres import PostgresIngestStore

DSN = os.environ.get("TEST_DATABASE_URL", "")
PHONE = "+919664290413"


def _order(gid: str, cancelled: bool = False) -> Order:
    return Order(
        gid=gid, name="tavas3733", email=None, phone=PHONE, shipping_phone=None,
        billing_phone=None, financial_status="PENDING", fulfillment_status="FULFILLED",
        cancelled_at="2026-12-09T00:00:00Z" if cancelled else None, tags=(),
        payment_gateway_names=("Cash on Delivery (COD)",), total=None, customer_locale=None,
    )


def _fulfillment(gid: str) -> Fulfillment:
    return Fulfillment(
        gid=gid, status="success", tracking_company="Delhivery", tracking_number="AWB1",
        tracking_url=None, created_at=datetime.now(UTC).isoformat(),
    )


@dataclass
class Harness:
    store: IngestStore
    row: Callable[[int], Awaitable[tuple[str, int, str | None]]]
    order_gids: list[str] = field(default_factory=list)
    dedupe_keys: list[str] = field(default_factory=list)

    async def seed(self, cancelled: bool = False) -> tuple[str, str]:
        tag = uuid.uuid4().hex
        order_gid = f"gid://shopify/Order/{tag}"
        fulfillment_gid = f"gid://shopify/Fulfillment/{tag}"
        self.order_gids.append(order_gid)
        await self.store.upsert_order_mirror(_order(order_gid, cancelled))
        await self.store.upsert_fulfillment(order_gid, _fulfillment(fulfillment_gid))
        return order_gid, fulfillment_gid

    async def enqueue(self, kind: str, fulfillment_gid: str) -> int:
        key = f"{kind}:{fulfillment_gid}"
        self.dedupe_keys.append(key)
        row_id = await self.store.enqueue_outbound(
            OutboundDraft(dedupe_key=key, kind=kind, phone_e164=PHONE, payload_json="{}")
        )
        assert row_id is not None
        return row_id


async def _memory() -> AsyncIterator[Harness]:
    store = InMemoryIngestStore()

    async def row(id_: int) -> tuple[str, int, str | None]:
        meta = store._meta_by_id(id_)
        assert meta is not None
        return meta.state, meta.retry_count, meta.last_error_code

    yield Harness(store, row)


async def _postgres() -> AsyncIterator[Harness]:
    pool = LazyPool(DSN)

    async def row(id_: int) -> tuple[str, int, str | None]:
        async with pool.acquire() as conn:
            r = await conn.fetchrow(
                "SELECT state, retry_count, last_error_code FROM outbound_messages WHERE id = $1",
                id_,
            )
        assert r is not None
        return str(r["state"]), int(r["retry_count"]), r["last_error_code"]

    h = Harness(PostgresIngestStore(pool), row)
    try:
        yield h
    finally:
        async with pool.acquire() as conn:
            await conn.execute(
                "DELETE FROM outbound_messages WHERE dedupe_key = ANY($1)", h.dedupe_keys
            )
            await conn.execute("DELETE FROM orders WHERE gid = ANY($1)", h.order_gids)
        await pool.close()


@pytest.fixture(params=["memory", "postgres"])
async def h(request: pytest.FixtureRequest) -> AsyncIterator[Harness]:
    if request.param == "postgres" and not DSN:
        pytest.skip("TEST_DATABASE_URL not set")
    gen = _postgres() if request.param == "postgres" else _memory()
    async for harness in gen:
        yield harness


async def test_requeue_inline_timeout_happens_exactly_once(h: Harness) -> None:
    _o, f = await h.seed()
    row_id = await h.enqueue("fulfillment_shipped", f)
    claim = await h.store.claim_outbound_by_id(row_id)
    assert claim is not None and claim.retry_count == 0
    assert await h.store.requeue_inline_timeout_once(row_id) is True
    assert await h.row(row_id) == ("queued", 1, INLINE_TIMEOUT_REQUEUED_CODE)
    again = await h.store.claim_outbound_by_id(row_id)
    assert again is not None and again.retry_count == 1
    assert await h.store.requeue_inline_timeout_once(row_id) is False
    assert (await h.row(row_id))[0] == "processing"


async def test_requeue_is_a_no_op_for_a_row_that_is_not_processing(h: Harness) -> None:
    _o, f = await h.seed()
    row_id = await h.enqueue("fulfillment_shipped", f)
    assert await h.store.requeue_inline_timeout_once(row_id) is False
    assert await h.row(row_id) == ("queued", 0, None)


async def test_drain_claim_carries_retry_count(h: Harness) -> None:
    _o, f = await h.seed()
    row_id = await h.enqueue("fulfillment_delivered", f)
    await h.store.claim_outbound_by_id(row_id)
    await h.store.requeue_inline_timeout_once(row_id)
    claims = await h.store.claim_queued_outbound(limit=500)
    mine = [c for c in claims if c.id == row_id]
    assert len(mine) == 1 and mine[0].retry_count == 1


async def test_mark_suppressed_with_and_without_a_code(h: Harness) -> None:
    _o, f = await h.seed()
    first = await h.enqueue("fulfillment_shipped", f)
    second = await h.enqueue("fulfillment_delivered", f)
    await h.store.mark_outbound_suppressed(first, "stale")
    await h.store.mark_outbound_suppressed(second)
    assert await h.row(first) == ("suppressed", 0, "stale")
    assert await h.row(second) == ("suppressed", 0, None)


async def test_notify_state_unknown_fulfillment_is_none(h: Harness) -> None:
    assert await h.store.get_fulfillment_notify_state("gid://shopify/Fulfillment/nope") is None


async def test_notify_state_reflects_status_confirmation_and_cancellation(h: Harness) -> None:
    order_gid, f = await h.seed()
    assert await h.store.get_fulfillment_notify_state(f) == FulfillmentNotifyState(
        order_gid, False, None, None
    )
    await h.store.set_fulfillment_shipment_status(f, "in_transit")
    await h.store.record_pending_delivery_confirmation(
        fulfillment_gid=f, order_gid=order_gid, phone_e164=PHONE, due_at=datetime.now(UTC)
    )
    await h.store.set_delivery_confirmation_state(f, "rto")
    assert await h.store.get_fulfillment_notify_state(f) == FulfillmentNotifyState(
        order_gid, False, "in_transit", "rto"
    )
    cancelled_order, cancelled_f = await h.seed(cancelled=True)
    state = await h.store.get_fulfillment_notify_state(cancelled_f)
    assert state is not None and state.order_cancelled is True
```

- [ ] **Step 2: Run to verify they fail**

Run: `python -m pytest tests/store/test_notify_store.py -q` (and, if the scratch DB is configured, `TEST_DATABASE_URL=<scratch dsn> python -m pytest tests/store/test_notify_store.py -q`)
Expected: FAIL (`ImportError: INLINE_TIMEOUT_REQUEUED_CODE`, missing methods).

- [ ] **Step 3: Implement**

`store/base.py`: `from app.core.notify_guard import FulfillmentNotifyState`; under `NEVER_SENT_EXPIRED_CODE`:

```python
# last_error_code of a shipped/delivered row requeued ONCE after an inline timeout (chat quality
# spec 2026-12-09). retry_count = 1 then marks it as already resent.
INLINE_TIMEOUT_REQUEUED_CODE = "inline_timeout_requeued"
```

`OutboundClaim`: add after `attempts`:

```python
    # outbound_messages.retry_count at claim time: 1 on a row requeued after an inline timeout,
    # which is how the drain recognises a resend. Defaulted so existing constructions stay valid.
    retry_count: int = 0
```

`IngestStore` Protocol: change `mark_outbound_suppressed` to `async def mark_outbound_suppressed(self, id: int, code: str | None = None) -> None: ...` and add after `fail_outbound_if_processing`:

```python
    # Inline-timeout resend (chat quality spec 2026-12-09): 'processing' -> 'queued' with
    # retry_count 0 -> 1 and last_error_code INLINE_TIMEOUT_REQUEUED_CODE, ONLY if the row is still
    # 'processing' with retry_count 0. Returns whether it requeued; never touches any other row.
    async def requeue_inline_timeout_once(self, id: int) -> bool: ...

    # What the mirror knows now about the order behind a fulfillment (cancelled, our shipment
    # status, the parked delivery-confirmation state), or None if the fulfillment is not mirrored.
    async def get_fulfillment_notify_state(
        self, fulfillment_gid: str
    ) -> FulfillmentNotifyState | None: ...
```

`store/memory.py` (import `INLINE_TIMEOUT_REQUEUED_CODE` from `app.store.base` and `FulfillmentNotifyState` from `app.core.notify_guard`): in both `OutboundClaim(...)` constructions add `retry_count=meta.retry_count,`. Replace `mark_outbound_suppressed` and add the two methods:

```python
    async def mark_outbound_suppressed(self, id: int, code: str | None = None) -> None:
        meta = self._meta_by_id(id)
        if meta is not None:
            meta.state = "suppressed"
            if code is not None:
                meta.last_error_code = code

    async def requeue_inline_timeout_once(self, id: int) -> bool:
        # Mirrors the Postgres guarded UPDATE: only a 'processing' row never resent before.
        meta = self._meta_by_id(id)
        if meta is None or meta.state != "processing" or meta.retry_count != 0:
            return False
        meta.state = "queued"
        meta.retry_count = 1
        meta.last_error_code = INLINE_TIMEOUT_REQUEUED_CODE
        meta.updated_at = datetime.now(UTC)
        return True

    async def get_fulfillment_notify_state(
        self, fulfillment_gid: str
    ) -> FulfillmentNotifyState | None:
        for order_gid, fmap in self.fulfillments.items():
            fulfillment = fmap.get(fulfillment_gid)
            if fulfillment is None:
                continue
            order = self.orders.get(order_gid)
            confirmation = self._pending_confirmations.get(fulfillment_gid)
            return FulfillmentNotifyState(
                order_gid=order_gid,
                order_cancelled=order is not None and order.is_cancelled(),
                shipment_status=fulfillment.shipment_status,
                delivery_confirmation_state=confirmation.state if confirmation else None,
            )
        return None
```

`store/postgres.py` (same imports): in `claim_queued_outbound` and `claim_outbound_by_id` change `" RETURNING id, dedupe_key, phone_e164, payload_json, attempts"` to `" RETURNING id, dedupe_key, phone_e164, payload_json, attempts, retry_count"` and add `retry_count=int(r.get("retry_count") or 0),` (`row.get(...)` in the by-id method) to each `OutboundClaim(...)` (`.get` keeps `tests/store/test_claim_atomic_shape.py`'s dict rows valid). Replace `mark_outbound_suppressed` and add:

```python
    async def mark_outbound_suppressed(self, id: int, code: str | None = None) -> None:
        async with self._pool.acquire() as conn:
            await conn.execute(
                "UPDATE outbound_messages SET state = 'suppressed',"
                " last_error_code = COALESCE($2, last_error_code), updated_at = now()"
                " WHERE id = $1",
                id,
                code,
            )

    async def requeue_inline_timeout_once(self, id: int) -> bool:
        # Guarded single-statement flip: a row already resent (retry_count >= 1), already 'sent'
        # by the shielded success write, or in any other state matches 0 rows.
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "UPDATE outbound_messages SET state = 'queued', retry_count = retry_count + 1,"
                " last_error_code = $2, updated_at = now()"
                " WHERE id = $1 AND state = 'processing' AND retry_count = 0 RETURNING id",
                id,
                INLINE_TIMEOUT_REQUEUED_CODE,
            )
        return row is not None

    async def get_fulfillment_notify_state(
        self, fulfillment_gid: str
    ) -> FulfillmentNotifyState | None:
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT f.order_gid, (o.cancelled_at IS NOT NULL) AS order_cancelled,"
                " f.shipment_status, p.state AS confirmation_state"
                " FROM fulfillments f JOIN orders o ON o.gid = f.order_gid"
                " LEFT JOIN pending_delivery_confirmations p ON p.fulfillment_gid = f.gid"
                " WHERE f.gid = $1",
                fulfillment_gid,
            )
        if row is None:
            return None
        return FulfillmentNotifyState(
            order_gid=str(row["order_gid"]),
            order_cancelled=bool(row["order_cancelled"]),
            shipment_status=row["shipment_status"],
            delivery_confirmation_state=row["confirmation_state"],
        )
```

- [ ] **Step 4: Run to verify they pass**

Run: `python -m pytest tests/store -q`; with the scratch DB: `TEST_DATABASE_URL=<scratch dsn> python -m pytest tests/store/test_notify_store.py tests/store/test_outbox_drain_pg.py -q`; then the full suite, `ruff check .`, `mypy app`.
Expected: PASS (Postgres params skip without the env var).

- [ ] **Step 5: Commit**

```bash
git add backend/app/store/base.py backend/app/store/memory.py backend/app/store/postgres.py backend/tests/store/test_notify_store.py
git commit -m "feat(store): one-time inline-timeout requeue, suppress reason, notify state

Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

### Task 11: Outbox: requeue once, stale guard, terminal second timeout with one owner alert

**Files:**
- Modify: `backend/app/jobs/outbox_drain.py` (`send_one_outbound`, `send_inline_outbound`, new `_alert_resend_timeout`, module docstring "Terminal-state invariant" paragraph)
- Test: create `backend/tests/test_outbox_resend.py`

**Interfaces:**
- Consumes: Task 9 guard functions and codes; Task 10 store methods and `OutboundClaim.retry_count`; `send_ops_alert`, `send_decision`.
- Produces: `send_inline_outbound` returns `OUTCOME_RETRY` for a requeued shipped/delivered row; `send_one_outbound` returns `OUTCOME_SUPPRESSED` for a stale guarded row (last_error_code `stale`), `OUTCOME_RETRY` on a stale-check store error (code `stale_check_error`), `OUTCOME_FAILED` + one owner alert for a resend that times out again (code `resend_timeout`).

- [ ] **Step 1: Write the failing tests**

```python
"""Inline-timeout resend for shipped/delivered notifications (chat quality spec 2026-12-09)."""

import asyncio
import json

import httpx
import pytest

from app.admin.controls import AdminControls, save_controls
from app.channels.whatsapp_sender import SendResult, WhatsAppSendError
from app.deps import get_container, reset_container
from app.jobs.outbox_drain import (
    OUTCOME_FAILED,
    OUTCOME_RETRY,
    run_outbox_drain,
    send_inline_outbound,
)
from app.shopify.models import Fulfillment, Order
from app.store.base import OutboundDraft

PHONE = "+919664290413"
OWNER = "+919925491610"
ORDER = "gid://shopify/Order/77"
FGID = "gid://shopify/Fulfillment/77"
PAYLOAD = json.dumps({
    "template": "order_shipped", "language": "en",
    "body_params": ["Suman", "tavas3733", "Delhivery", "https://t.example/AWB1"],
})


@pytest.fixture(autouse=True)
async def _fresh(master_key: str, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("APP_MASTER_KEY", master_key)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    reset_container()
    c = get_container()
    await c.config.set_secret("whatsapp:access_token", "tok")
    await c.config.set_secret("whatsapp:app_secret", "sec")
    await c.config.set_secret("whatsapp:verify_token", "ver")
    await c.config.set_plain("whatsapp:phone_number_id", "1298805403309058")
    await c.config.set_plain("whatsapp:waba_id", "2454816495000045")
    await c.config.set_plain("whatsapp:api_version", "v23.0")
    await save_controls(c.config, AdminControls(send_mode="live", owner_alert_number=OWNER))
    yield
    reset_container()


@pytest.fixture
def alerts(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    seen: list[tuple[str, str]] = []

    async def fake_ops_alert(http, cfg, to, text, timeout=10.0) -> SendResult:
        seen.append((to, text))
        return SendResult(ok=True, status_code=200, wamid="wamid.ops", error=None)

    monkeypatch.setattr("app.jobs.outbox_drain.send_ops_alert", fake_ops_alert)
    return seen


def _sender(monkeypatch: pytest.MonkeyPatch, outcomes: list[object]) -> list[str]:
    calls: list[str] = []

    async def fake_send_template(http, cfg, to, template_name, language, body_params,
                                 button_payloads=(), header_image_url=None, timeout=20.0):
        calls.append(template_name)
        outcome = outcomes.pop(0)
        if outcome == "hang":
            await asyncio.sleep(10.0)
        if isinstance(outcome, Exception):
            raise outcome
        return SendResult(ok=True, status_code=200, wamid="wamid.ok", error=None)

    monkeypatch.setattr("app.jobs.outbox_drain.send_template", fake_send_template)
    return calls


def _timeout_error() -> WhatsAppSendError:
    err = WhatsAppSendError("read timeout")
    err.__cause__ = httpx.ReadTimeout("slow")
    return err


async def _mirror(status: str | None = None, cancelled: bool = False) -> None:
    store = get_container().ingest
    await store.upsert_order_mirror(Order(
        gid=ORDER, name="tavas3733", email=None, phone=PHONE, shipping_phone=None,
        billing_phone=None, financial_status="PENDING", fulfillment_status="FULFILLED",
        cancelled_at="2026-12-09T00:00:00Z" if cancelled else None, tags=(),
        payment_gateway_names=(), total=None, customer_locale=None,
    ))
    await store.upsert_fulfillment(ORDER, Fulfillment(
        gid=FGID, status="success", tracking_company="Delhivery", tracking_number="AWB1",
        tracking_url=None,
    ))
    if status is not None:
        await store.set_fulfillment_shipment_status(FGID, status)


async def _queue(kind: str = "fulfillment_shipped") -> int:
    row_id = await get_container().ingest.enqueue_outbound(OutboundDraft(
        dedupe_key=f"{kind}:{FGID}", kind=kind, phone_e164=PHONE, payload_json=PAYLOAD,
    ))
    assert row_id is not None
    return row_id


def _meta(row_id: int):  # noqa: ANN202 - test helper over the in-memory row
    meta = get_container().ingest._meta_by_id(row_id)  # type: ignore[attr-defined]
    assert meta is not None
    return meta


@pytest.mark.parametrize("kind", ["fulfillment_shipped", "fulfillment_delivered"])
async def test_inline_timeout_requeues_shipped_and_delivered_once(
    monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    _sender(monkeypatch, ["hang"])
    row_id = await _queue(kind)
    assert await send_inline_outbound(get_container(), row_id, timeout=0.2) == OUTCOME_RETRY
    meta = _meta(row_id)
    assert (meta.state, meta.retry_count) == ("queued", 1)


async def test_inline_error_that_is_not_a_timeout_stays_terminal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _sender(monkeypatch, [RuntimeError("boom")])
    row_id = await _queue()
    assert await send_inline_outbound(get_container(), row_id, timeout=0.5) == OUTCOME_FAILED
    meta = _meta(row_id)
    assert (meta.state, meta.last_error_code, meta.retry_count) == ("failed", "inline_error", 0)


async def test_drain_resends_the_requeued_row(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _sender(monkeypatch, ["hang", "ok"])
    await _mirror("in_transit")
    row_id = await _queue()
    await send_inline_outbound(get_container(), row_id, timeout=0.2)
    summary = await run_outbox_drain(get_container())
    assert summary["sent"] == 1
    assert calls == ["order_shipped", "order_shipped"]
    assert _meta(row_id).state == "sent"


@pytest.mark.parametrize(
    ("status", "cancelled"), [("delivered", False), ("rto", False), (None, True)]
)
async def test_stale_resend_is_suppressed_not_sent(
    monkeypatch: pytest.MonkeyPatch, status: str | None, cancelled: bool
) -> None:
    calls = _sender(monkeypatch, ["hang"])
    await _mirror(status, cancelled)
    row_id = await _queue()
    await send_inline_outbound(get_container(), row_id, timeout=0.2)
    summary = await run_outbox_drain(get_container())
    assert summary["suppressed"] == 1
    assert calls == ["order_shipped"]  # only the original inline attempt
    meta = _meta(row_id)
    assert (meta.state, meta.last_error_code) == ("suppressed", "stale")


async def test_second_timeout_is_terminal_with_one_owner_alert(
    monkeypatch: pytest.MonkeyPatch, alerts: list[tuple[str, str]]
) -> None:
    calls = _sender(monkeypatch, ["hang", _timeout_error()])
    row_id = await _queue()
    await send_inline_outbound(get_container(), row_id, timeout=0.2)
    summary = await run_outbox_drain(get_container())
    assert summary["failed"] == 1
    meta = _meta(row_id)
    assert (meta.state, meta.last_error_code) == ("failed", "resend_timeout")
    assert len(alerts) == 1 and alerts[0][0] == OWNER and PHONE in alerts[0][1]
    assert len(calls) == 2
    assert (await run_outbox_drain(get_container()))["drained"] == 0  # never tried again


async def test_resend_connect_error_is_retried_without_an_alert(
    monkeypatch: pytest.MonkeyPatch, alerts: list[tuple[str, str]]
) -> None:
    connect = WhatsAppSendError("connect failed")
    connect.__cause__ = httpx.ConnectError("refused")
    _sender(monkeypatch, ["hang", connect])
    row_id = await _queue()
    await send_inline_outbound(get_container(), row_id, timeout=0.2)
    await run_outbox_drain(get_container())
    assert _meta(row_id).state == "queued"
    assert alerts == []


async def test_stale_check_store_error_requeues_with_a_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _sender(monkeypatch, ["hang"])
    row_id = await _queue()
    await send_inline_outbound(get_container(), row_id, timeout=0.2)

    async def broken(fulfillment_gid: str) -> None:
        raise RuntimeError("db down")

    monkeypatch.setattr(get_container().ingest, "get_fulfillment_notify_state", broken)
    await run_outbox_drain(get_container())
    meta = _meta(row_id)
    assert (meta.state, meta.last_error_code, meta.attempts) == ("queued", "stale_check_error", 1)
```

- [ ] **Step 2: Run to verify they fail**

Run: `python -m pytest tests/test_outbox_resend.py -q`
Expected: FAIL (row ends `failed/inline_timeout`; no stale/alert handling).

- [ ] **Step 3: Implement**

Imports in `outbox_drain.py`:

```python
from app.channels.whatsapp_sender import (
    SendResult,
    WhatsAppSendError,
    send_ops_alert,
    send_template,
)
from app.core.notify_guard import (
    KIND_DELIVERED,
    KIND_SHIPPED,
    RESEND_TIMEOUT_CODE,
    STALE_SUPPRESS_CODE,
    is_resend,
    is_stale_notification,
    kind_of,
    needs_stale_check,
    should_requeue_inline_timeout,
)
```

New helper above `send_one_outbound`:

```python
_RESEND_TIMEOUT_ALERT = (
    "Thetavas bot: the {label} update to {phone} timed out twice at WhatsApp and was not sent "
    "again. Please check whether the customer received it."
)
_KIND_LABELS = {KIND_SHIPPED: "shipped", KIND_DELIVERED: "delivered"}


async def _alert_resend_timeout(
    c: Container, cfg: WhatsAppConfig, controls: AdminControls, phone: str, kind: str
) -> None:
    """One owner page for a resend that timed out again (the existing ops_alert_v2 path, under the
    same kill switch as every send). Never raises; logs carry no secret."""
    owner = controls.owner_alert_number
    if not owner:
        return
    if send_decision(controls.send_mode, controls.allowlist_phones, owner) == "suppress":
        return
    text = _RESEND_TIMEOUT_ALERT.format(label=_KIND_LABELS.get(kind, "order"), phone=phone)
    try:
        result = await send_ops_alert(c.http, cfg, owner, text)
    except WhatsAppSendError:
        logger.warning("resend-timeout owner alert failed to send (transport error)")
        return
    if not result.ok:
        logger.warning(
            "resend-timeout owner alert failed: status=%s error=%s",
            result.status_code, result.error,
        )
```

In `send_one_outbound`, right after the `if decision == "suppress":` block:

```python
    kind = kind_of(row.dedupe_key)
    if needs_stale_check(kind, row.retry_count):
        # A resend, or a proactive message: drop it if the order moved past it meanwhile.
        try:
            state = await c.ingest.get_fulfillment_notify_state(gid)
        except Exception as exc:
            logger.warning(
                "outbox drain: stale check failed for row %s: %s (retry queued)",
                row.id, type(exc).__name__,
            )
            await c.ingest.bump_outbound_attempt(row.id, "stale_check_error")
            return OUTCOME_RETRY
        if is_stale_notification(kind, state):
            logger.info("outbox drain: row %s (%s) suppressed as stale", row.id, kind)
            await c.ingest.mark_outbound_suppressed(row.id, STALE_SUPPRESS_CODE)
            return OUTCOME_SUPPRESSED
```

Replace `except WhatsAppSendError:` with:

```python
    except WhatsAppSendError as exc:
        if overall_timeout is not None:
            raise
        if is_resend(kind, row.retry_count) and isinstance(
            exc.__cause__, httpx.TimeoutException
        ):
            # The ONE resend timed out too (spec 2026-12-09): terminal, never a third send, and
            # one owner alert so a persistent Meta problem is visible.
            await c.ingest.fail_outbound_if_processing(row.id, RESEND_TIMEOUT_CODE)
            logger.warning("outbox drain: resend of row %s timed out again (terminal)", row.id)
            await _alert_resend_timeout(c, cfg, controls, row.phone_e164, kind)
            return OUTCOME_FAILED
        logger.warning("outbox drain: transport error sending row %s (retry queued)", row.id)
        await c.ingest.bump_outbound_attempt(row.id, "transport_error")
        return OUTCOME_RETRY
```

(Keep the existing two comment blocks of that arm.)

In `send_inline_outbound`, the final `except Exception as exc:` arm becomes:

```python
    except Exception as exc:
        code = _inline_failure_code(exc)
        if should_requeue_inline_timeout(kind_of(claim.dedupe_key), code, claim.retry_count):
            # Owner decision 2026-12-09: a timed-out shipped/delivered notification is requeued
            # ONCE for the drain (a rare duplicate is accepted). Shielded like the terminal write.
            if await asyncio.shield(c.ingest.requeue_inline_timeout_once(claim.id)):
                logger.warning(
                    "inline outbox send timed out for row %s; requeued once (ack unaffected)",
                    outbound_id,
                )
                return OUTCOME_RETRY
        await asyncio.shield(c.ingest.fail_outbound_if_processing(claim.id, code))
        logger.warning(
            "inline outbox send failed for row %s: %s -> %s (ack unaffected)",
            outbound_id, type(exc).__name__, code,
        )
        return OUTCOME_FAILED
```

Update the docstring "Terminal-state invariant" paragraph: "... NEVER requeued, EXCEPT (owner decision 2026-12-09) a `fulfillment_shipped`/`fulfillment_delivered` row that timed out on its first attempt, which is requeued once (`requeue_inline_timeout_once`) for the drain; its resend is stale-checked, and a second timeout is terminal `resend_timeout` with one owner alert. `order_confirmation` is never requeued."

- [ ] **Step 4: Run to verify they pass**

Run: `python -m pytest tests/test_outbox_resend.py tests/test_outbox_drain_job.py tests/store -q`, then the full suite, `ruff check .`, `mypy app`.
Expected: PASS (`test_inline_hang_past_budget_marks_failed_not_processing` still passes: its row is `order_created:`).

- [ ] **Step 5: Commit**

```bash
git add backend/app/jobs/outbox_drain.py backend/tests/test_outbox_resend.py
git commit -m "feat(jobs): resend a timed-out shipped/delivered notification once, stale-guarded

Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

### Task 12: Raise the fulfillment send budgets

**Files:**
- Modify: `backend/app/channels/shopify_webhook.py` (`_FULFILLMENT_INLINE_SEND_TIMEOUT_SECONDS`, new `SWEEP_SEND_TIMEOUT_SECONDS`, `_enqueue_and_send_fulfillment_notification(send_timeout=...)`), `backend/app/jobs/delivery_confirm.py` (`_send`)
- Test: create `backend/tests/test_fulfillment_send_budgets.py`

**Interfaces:**
- Produces: `_FULFILLMENT_INLINE_SEND_TIMEOUT_SECONDS = 2.5`; `SWEEP_SEND_TIMEOUT_SECONDS = 4.0`; `_enqueue_and_send_fulfillment_notification(c, order_gid, dedupe_key, phone, template, body_params, *, send_timeout: float = _FULFILLMENT_INLINE_SEND_TIMEOUT_SECONDS) -> bool`. Task 17 adds `send_inline` to the same signature; Task 18 passes `send_timeout=SWEEP_SEND_TIMEOUT_SECONDS`.

Budget reasoning is in "Verified open points": webhook 2.5 s (httpx 2.0 s) leaves about 2.5 s of the Shopify 5 s ack for the ~10 DB round trips plus any cold start; the sweep has no Shopify ack and gets 4.0 s (50 rows x (4 s ad2ship + 4 s send) is the theoretical worst case of a fully hung Meta; the realistic hung case is ~50 x 5 s, under the 300 s function limit).

- [ ] **Step 1: Write the failing tests**

```python
"""The two fulfillment send paths use their own budgets (chat quality spec 2026-12-09)."""

import json
from datetime import UTC, datetime, timedelta

import pytest

from app.deps import get_container, reset_container
from app.jobs.delivery_confirm import run_delivery_confirm
from app.shopify.models import Fulfillment, Order
from app.store.base import OutboundDraft  # noqa: F401 - documents the queued row type

PHONE = "+919664290413"
ORDER = "gid://shopify/Order/88"
FGID = "gid://shopify/Fulfillment/88"


@pytest.fixture(autouse=True)
async def _fresh(master_key: str, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("APP_MASTER_KEY", master_key)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    reset_container()
    yield
    reset_container()


@pytest.fixture
def budgets(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    seen: list[float] = []

    async def spy(c: object, outbound_id: int | None, timeout: float = 3.0) -> None:
        seen.append(timeout)

    monkeypatch.setattr("app.channels.shopify_webhook.send_inline_outbound", spy)
    return seen


def test_webhook_budget_is_raised_but_fits_the_shopify_ack() -> None:
    from app.channels.shopify_webhook import (
        _FULFILLMENT_INLINE_SEND_TIMEOUT_SECONDS,
        SWEEP_SEND_TIMEOUT_SECONDS,
    )

    assert _FULFILLMENT_INLINE_SEND_TIMEOUT_SECONDS == 2.5
    assert SWEEP_SEND_TIMEOUT_SECONDS == 4.0


async def test_delivered_sweep_send_uses_the_sweep_budget(budgets: list[float]) -> None:
    store = get_container().ingest
    await store.upsert_order_mirror(Order(
        gid=ORDER, name="tavas3733", email=None, phone=PHONE, shipping_phone=None,
        billing_phone=None, financial_status="PAID", fulfillment_status="FULFILLED",
        cancelled_at=None, tags=(), payment_gateway_names=(), total=None, customer_locale=None,
    ))
    await store.upsert_fulfillment(ORDER, Fulfillment(
        gid=FGID, status="success", tracking_company="Delhivery", tracking_number="AWB1",
        tracking_url=None,
    ))
    await store.set_fulfillment_shipment_status(FGID, "delivered")
    await store.record_pending_delivery_confirmation(
        fulfillment_gid=FGID, order_gid=ORDER, phone_e164=PHONE,
        due_at=datetime.now(UTC) - timedelta(minutes=1),
    )
    result = await run_delivery_confirm(get_container())
    assert result["sent"] == 1
    assert budgets == [4.0]
    payload = json.loads(store.outbound[f"fulfillment_delivered:{FGID}"].payload_json)  # type: ignore[attr-defined]
    assert payload["template"] == "order_delivered"
```

Append to `tests/test_shopify_webhook.py`:

```python
async def test_shipped_inline_send_uses_the_raised_webhook_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    order_gid = "gid://shopify/Order/590"
    body = json.dumps(payload(order_gid)).encode()
    await post(body, headers(body, webhook_id="wh-o-590"))
    budgets: list[float] = []

    async def spy(c, outbound_id, timeout=3.0):
        budgets.append(timeout)

    monkeypatch.setattr("app.channels.shopify_webhook.send_inline_outbound", spy)
    fbody = json.dumps(fulfillment_payload(order_gid, "gid://shopify/Fulfillment/590")).encode()
    await post(fbody, headers(fbody, topic="fulfillments/create", webhook_id="wh-f-590"))
    assert budgets == [2.5]
```

- [ ] **Step 2: Run to verify they fail**

Run: `python -m pytest tests/test_fulfillment_send_budgets.py tests/test_shopify_webhook.py -q -k "budget"`
Expected: FAIL (2.0 budgets; `SWEEP_SEND_TIMEOUT_SECONDS` missing).

- [ ] **Step 3: Implement**

`shopify_webhook.py`, replace the constant and its comment:

```python
# Bounds the fulfillment-notification inline send made INSIDE this webhook (shipped only: the
# delivered notification is parked for the sweep since the RTO-aware change, so at most ONE inline
# send happens per invocation). Raised 2.0 -> 2.5 s (chat quality spec 2026-12-09: 111 shipped
# rows ended inline_timeout at the 1.6 s httpx cut-off). 2.5 s leaves ~2.5 s of Shopify's 5 s ack
# for the ~10 DB round trips and any cold start. A timeout is requeued once (outbox_drain).
_FULFILLMENT_INLINE_SEND_TIMEOUT_SECONDS = 2.5
# Budget for sends made by cron sweeps (delivery_confirm, proactive_shipping): no Shopify ack to
# protect, only the function's 300 s limit across a batch.
SWEEP_SEND_TIMEOUT_SECONDS = 4.0
```

`_enqueue_and_send_fulfillment_notification` signature: add `*, send_timeout: float = _FULFILLMENT_INLINE_SEND_TIMEOUT_SECONDS` after `body_params`, and pass `timeout=send_timeout` to `send_inline_outbound`.

`delivery_confirm.py`: import `SWEEP_SEND_TIMEOUT_SECONDS` alongside `TEMPLATE_NAME_DELIVERED`, and in `_send` add `send_timeout=SWEEP_SEND_TIMEOUT_SECONDS,` to the call.

- [ ] **Step 4: Run to verify they pass**

Run: `python -m pytest tests/test_fulfillment_send_budgets.py tests/test_shopify_webhook.py tests/test_delivery_confirm_job.py -q`, full suite, `ruff check .`, `mypy app`.
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add backend/app/channels/shopify_webhook.py backend/app/jobs/delivery_confirm.py backend/tests/test_fulfillment_send_budgets.py backend/tests/test_shopify_webhook.py
git commit -m "fix(channels): raise fulfillment send budgets (webhook 2.5s, sweep 4s)

Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

### Task 13: OWNER GATE — schedule the outbox drain, then the live check

Not executed by the developer. The resend (Task 11) only reaches the customer once something runs `outbox_drain`; no job does today (verified). Until this gate, a requeued row simply expires after 60 minutes (`never_sent_expired`), which is no worse than today.

- [ ] **Step 1 (owner, read-only first):** see what the drain would pick up the first time: `SELECT kind, state, count(*) FROM outbound_messages WHERE state IN ('queued','processing') AND created_at > now() - interval '60 minutes' GROUP BY 1, 2;` Rows older than 60 minutes are expired, never sent, so the 2026-12-06 batch is NOT backfilled (spec decision 1).
- [ ] **Step 2 (owner, after push/deploy of Phase 3):** create the job (same shape as `case-reminders-sweep`, jobid 4):

```sql
select cron.schedule(
  'outbox-drain',
  '* * * * *',
  $$select net.http_post(
      url => 'https://thetavas-bot.vercel.app/internal/jobs/outbox_drain',
      headers => jsonb_build_object(
        'Content-Type', 'application/json',
        'X-Cron-Secret', (select decrypted_secret from vault.decrypted_secrets
                          where name = 'delivery_confirm_cron_secret')),
      body => '{}'::jsonb,
      timeout_milliseconds => 25000);$$
);
```

  Verify: `SELECT jobid, jobname, schedule FROM cron.job;` shows `outbox-drain`, and after a minute `SELECT status, return_message FROM cron.job_run_details WHERE jobid = (SELECT jobid FROM cron.job WHERE jobname = 'outbox-drain') ORDER BY start_time DESC LIMIT 3;` shows `succeeded`.
- [ ] **Step 3 (owner, live check over 48 h):** `SELECT last_error_code, state, count(*) FROM outbound_messages WHERE kind IN ('fulfillment_shipped','fulfillment_delivered') AND created_at > now() - interval '48 hours' GROUP BY 1, 2;` Expect `inline_timeout_requeued` rows ending `sent`, a few `stale` suppressions at most, and `resend_timeout` only during a Meta incident (with one owner alert each). Measure the webhook budget: in Vercel logs, the duration of `POST /webhooks/shopify` requests with `topic=fulfillments/*`; if any exceed 4.5 s, lower `_FULFILLMENT_INLINE_SEND_TIMEOUT_SECONDS` back to 2.0 (one-line change).

---

## PHASE 4 — Proactive "out for delivery" and "delayed" messages

### Task 14: OWNER GATE — submit the two Meta templates (start on day one)

Not executed by the developer. Approval takes days; Tasks 15-18 are built and tested meanwhile and stay switched off (`proactive_shipping = off`).

Submit in WhatsApp Manager, category **UTILITY**, language **English (en)**, no header, no buttons, no footer, positional variables. Use transactional wording exactly as below (Meta reclassified `ops_alert` to MARKETING for call-to-action wording; these avoid it).

**1. `order_out_for_delivery`** (UTILITY, en)

Body:
```
Hi {{1}}, your Thetavas order {{2}} is out for delivery today. Please keep your phone reachable so the courier can contact you.
```
Sample values: `{{1}}` = `Suman B`, `{{2}}` = `tavas3733`.

**2. `order_delayed_in_transit`** (UTILITY, en)

Body:
```
Hi {{1}}, your Thetavas order {{2}} is taking a little longer than usual to reach you. It is still on its way with the courier, and we are keeping track of it. If you have any questions, just reply to this message.
```
Sample values: `{{1}}` = `Suman B`, `{{2}}` = `tavas3733`.

Optional later language variants (same template names, submitted as additional languages; the code sends `en` only, exactly like `order_shipped`/`order_delivered`, until a per-customer template language exists):

- `order_out_for_delivery` hi: `नमस्ते {{1}}, आपका Thetavas ऑर्डर {{2}} आज डिलीवरी के लिए निकल चुका है। कृपया अपना फ़ोन चालू रखें ताकि कूरियर आपसे संपर्क कर सके।`
- `order_out_for_delivery` gu: `નમસ્તે {{1}}, તમારો Thetavas ઓર્ડર {{2}} આજે ડિલિવરી માટે નીકળી ગયો છે. કૃપા કરીને તમારો ફોન ચાલુ રાખો જેથી કુરિયર તમારો સંપર્ક કરી શકે.`
- `order_delayed_in_transit` hi: `नमस्ते {{1}}, आपका Thetavas ऑर्डर {{2}} आप तक पहुँचने में सामान्य से थोड़ा ज़्यादा समय ले रहा है। यह अभी भी कूरियर के पास रास्ते में है और हम इस पर नज़र रख रहे हैं। कोई सवाल हो तो इसी मैसेज का जवाब दें।`
- `order_delayed_in_transit` gu: `નમસ્તે {{1}}, તમારો Thetavas ઓર્ડર {{2}} તમારા સુધી પહોંચવામાં સામાન્ય કરતાં થોડો વધુ સમય લઈ રહ્યો છે. તે હજી કુરિયર પાસે રસ્તામાં છે અને અમે તેના પર નજર રાખી રહ્યા છીએ. કોઈ પ્રશ્ન હોય તો આ મેસેજનો જવાબ આપો.`
- Hinglish has no Meta language code; for reference only: `Hi {{1}}, aapka Thetavas order {{2}} aaj delivery ke liye nikal chuka hai. Please apna phone on rakhein taaki courier aapse contact kar sake.` / `Hi {{1}}, aapka Thetavas order {{2}} aap tak pahunchne mein normal se thoda zyada time le raha hai. Yeh abhi bhi courier ke paas raaste mein hai aur hum ispe nazar rakh rahe hain. Koi sawaal ho to isi message ka reply karein.`

- [ ] **Step 1 (owner):** approve the wording above (it is customer-visible), then submit both.
- [ ] **Step 2 (owner):** record approval (and the category Meta finally assigned: it must stay UTILITY) in `docs/FR/_pipeline_status.md`. If Meta changes the category to MARKETING, do not enable Task 19; reword and resubmit.

### Task 15: ad2ship last-scan date and the pure delay rule

**Files:**
- Modify: `backend/app/shopify/ad2ship.py`
- Create: `backend/app/core/transit_delay.py`, `backend/tests/core/test_transit_delay.py`
- Test: `backend/tests/test_ad2ship.py` (append)

**Interfaces:**
- Produces:
  - `Ad2shipTracking.last_scan_on: date | None = None` (new LAST field, defaulted, so every existing construction stays valid), parsed from the first history item's `<div class="h-date"><strong>Aug 29, 2026</strong>`.
  - `_parse_scan_date(raw: str | None) -> date | None` (module-private, tested directly).
  - `IN_TRANSIT_STATES = frozenset({"in_transit", "picked_up"})`, `ist_today(now: datetime) -> date`, `is_delayed_in_transit(status: str, last_scan_on: date | None, today: date, days: int) -> bool`.

- [ ] **Step 1: Write the failing tests**

Append to `tests/test_ad2ship.py`:

```python
from datetime import date

from app.shopify.ad2ship import _parse, _parse_scan_date


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Aug 29, 2026", date(2026, 8, 29)),
        (" Dec 9, 2026 ", date(2026, 12, 9)),
        ("", None),
        (None, None),
        ("29/08/2026", None),
        ("Feb 30, 2026", None),
    ],
)
def test_parse_scan_date(raw: str | None, expected: date | None) -> None:
    assert _parse_scan_date(raw) == expected


def test_last_scan_on_comes_from_the_newest_history_item() -> None:
    html = (FIX / "delivered_tavas4464.html").read_text(encoding="utf-8")
    tracking = _parse(html)
    assert tracking is not None
    assert tracking.last_scan_on == date(2026, 8, 29)
```

`tests/core/test_transit_delay.py`:

```python
from datetime import UTC, date, datetime

import pytest

from app.core.transit_delay import is_delayed_in_transit, ist_today

TODAY = date(2026, 12, 9)


@pytest.mark.parametrize(
    ("status", "last_scan_on", "days", "expected"),
    [
        ("in_transit", date(2026, 12, 6), 3, True),
        ("in_transit", date(2026, 12, 7), 3, False),
        ("picked_up", date(2026, 12, 1), 3, True),
        ("in_transit", None, 3, False),
        ("out_for_delivery", date(2026, 12, 1), 3, False),
        ("pickup_scheduled", date(2026, 12, 1), 3, False),
        ("undelivered", date(2026, 12, 1), 3, False),
        ("delivered", date(2026, 12, 1), 3, False),
        ("rto", date(2026, 12, 1), 3, False),
        ("in_transit", date(2026, 12, 4), 5, True),
        ("in_transit", date(2026, 12, 5), 5, False),
    ],
)
def test_is_delayed_in_transit(
    status: str, last_scan_on: date | None, days: int, expected: bool
) -> None:
    assert is_delayed_in_transit(status, last_scan_on, TODAY, days) is expected


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        (datetime(2026, 12, 9, 18, 29, tzinfo=UTC), date(2026, 12, 9)),
        (datetime(2026, 12, 9, 18, 31, tzinfo=UTC), date(2026, 12, 10)),
    ],
)
def test_ist_today(now: datetime, expected: date) -> None:
    assert ist_today(now) == expected
```

- [ ] **Step 2: Run to verify they fail**

Run: `python -m pytest tests/test_ad2ship.py tests/core/test_transit_delay.py -q`
Expected: FAIL (imports missing).

- [ ] **Step 3: Implement**

`ad2ship.py`: `from datetime import date, datetime`; add the regex next to `_SCAN_AT_RE`:

```python
_SCAN_DATE_RE = re.compile(r'<div class="h-date"><strong>([^<]*)</strong>')
```

dataclass field (last):

```python
    # The newest history item's date ("Aug 29, 2026"): the courier's last movement. Used by the
    # delayed-in-transit sweep; None when the page carries no parseable date.
    last_scan_on: date | None = None
```

helper:

```python
def _parse_scan_date(raw: str | None) -> date | None:
    if not raw:
        return None
    try:
        return datetime.strptime(raw.strip(), "%b %d, %Y").date()
    except ValueError:
        return None
```

in `_parse`, before the `return Ad2shipTracking(`:

```python
    date_match = _SCAN_DATE_RE.search(item)
    last_scan_on = _parse_scan_date(date_match.group(1) if date_match else None)
```

and pass `last_scan_on=last_scan_on,` in the constructor.

`app/core/transit_delay.py`:

```python
"""Pure delayed-in-transit rule (chat quality improvements, 2026-12-09, part 4).

"Delayed" means the courier has recorded NO movement for N days, measured from ad2ship's last
scan date. No scan date means no evidence, so no message (production transit: p50 3.4 days, p90
6.3, so the ship date alone would flag healthy shipments)."""

from datetime import date, datetime, timedelta, timezone
from typing import Final

IN_TRANSIT_STATES: Final = frozenset({"in_transit", "picked_up"})
# Courier scan dates are Indian local dates.
_IST: Final = timezone(timedelta(hours=5, minutes=30))


def ist_today(now: datetime) -> date:
    return now.astimezone(_IST).date()


def is_delayed_in_transit(
    status: str, last_scan_on: date | None, today: date, days: int
) -> bool:
    if status not in IN_TRANSIT_STATES or last_scan_on is None:
        return False
    return (today - last_scan_on).days >= days
```

- [ ] **Step 4: Run to verify they pass**

Run: `python -m pytest tests/test_ad2ship.py tests/core/test_transit_delay.py tests/test_delivery_confirm_job.py tests/agents/test_order_tracking.py -q`, `ruff check .`, `mypy app`.
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add backend/app/shopify/ad2ship.py backend/app/core/transit_delay.py backend/tests/test_ad2ship.py backend/tests/core/test_transit_delay.py
git commit -m "feat(core): courier last-scan date and the delayed-in-transit rule

Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

### Task 16: Store: in-transit candidates (memory + Postgres + contract tests)

**SHARED FILE (store/base.py, memory.py, postgres.py): run sequentially with the complaint-intake plan.**

**Files:**
- Modify: `backend/app/store/base.py`, `memory.py`, `postgres.py`
- Test: create `backend/tests/store/test_transit_candidates.py`

**Interfaces:**
- Produces:
  - `@dataclass(frozen=True) class TransitCandidate: fulfillment_gid: str; order_gid: str; tracking_number: str; shipped_at: datetime`
  - `TRANSIT_SWEEP_EXCLUDED_STATES: tuple[str, ...] = ("delivered", "failure", "rto", "undelivered", "cancelled", "out_for_delivery", "attempted_delivery")`, `DELAYED_DEDUPE_PREFIX = "fulfillment_delayed_in_transit:"`
  - `IngestStore.find_transit_candidates(self, *, shipped_after: datetime, shipped_before: datetime, checked_before: datetime, limit: int) -> list[TransitCandidate]` — fulfillments shipped (created) in `[shipped_after, shipped_before]`, with a tracking number, order not cancelled, `shipment_status` NULL or not excluded, never checked or checked before `checked_before`, no `pending_delivery_confirmations` row, no `fulfillment_delayed_in_transit:` outbound row; ordered never-checked first, then oldest check, then oldest shipment; capped at `limit`.

- [ ] **Step 1: Write the failing contract tests**

```python
"""find_transit_candidates contract: memory always, Postgres on the SCRATCH DB when set."""

import os
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import pytest

from app.shopify.models import Fulfillment, Order
from app.store.base import IngestStore, OutboundDraft
from app.store.memory import InMemoryIngestStore
from app.store.pg_factory import LazyPool
from app.store.postgres import PostgresIngestStore

DSN = os.environ.get("TEST_DATABASE_URL", "")
PHONE = "+919664290413"
NOW = datetime.now(UTC)


@dataclass
class Harness:
    store: IngestStore
    order_gids: list[str] = field(default_factory=list)
    dedupe_keys: list[str] = field(default_factory=list)

    async def seed(
        self, days_ago: float, *, tracking: str | None = "AWB1", cancelled: bool = False,
        status: str | None = None, checked_hours_ago: float | None = None,
    ) -> str:
        tag = uuid.uuid4().hex
        order_gid, fgid = f"gid://shopify/Order/{tag}", f"gid://shopify/Fulfillment/{tag}"
        self.order_gids.append(order_gid)
        await self.store.upsert_order_mirror(Order(
            gid=order_gid, name="tavas3733", email=None, phone=PHONE, shipping_phone=None,
            billing_phone=None, financial_status="PENDING", fulfillment_status="FULFILLED",
            cancelled_at="2026-12-09T00:00:00Z" if cancelled else None, tags=(),
            payment_gateway_names=(), total=None, customer_locale=None,
        ))
        await self.store.upsert_fulfillment(order_gid, Fulfillment(
            gid=fgid, status="success", tracking_company="Delhivery", tracking_number=tracking,
            tracking_url=None, created_at=(NOW - timedelta(days=days_ago)).isoformat(),
        ))
        if status is not None or checked_hours_ago is not None:
            await self.store.set_fulfillment_shipment_status(
                fgid, status or "in_transit",
                checked_at=(
                    NOW - timedelta(hours=checked_hours_ago)
                    if checked_hours_ago is not None else None
                ),
            )
        return fgid

    async def find(self) -> list[str]:
        found = await self.store.find_transit_candidates(
            shipped_after=NOW - timedelta(days=15), shipped_before=NOW - timedelta(days=3),
            checked_before=NOW - timedelta(hours=6), limit=500,
        )
        return [c.fulfillment_gid for c in found]


async def _memory() -> AsyncIterator[Harness]:
    yield Harness(InMemoryIngestStore())


async def _postgres() -> AsyncIterator[Harness]:
    pool = LazyPool(DSN)
    h = Harness(PostgresIngestStore(pool))
    try:
        yield h
    finally:
        async with pool.acquire() as conn:
            await conn.execute(
                "DELETE FROM outbound_messages WHERE dedupe_key = ANY($1)", h.dedupe_keys
            )
            await conn.execute("DELETE FROM orders WHERE gid = ANY($1)", h.order_gids)
        await pool.close()


@pytest.fixture(params=["memory", "postgres"])
async def h(request: pytest.FixtureRequest) -> AsyncIterator[Harness]:
    if request.param == "postgres" and not DSN:
        pytest.skip("TEST_DATABASE_URL not set")
    gen = _postgres() if request.param == "postgres" else _memory()
    async for harness in gen:
        yield harness


async def test_only_eligible_in_transit_fulfillments_are_returned(h: Harness) -> None:
    eligible = await h.seed(5)
    in_transit = await h.seed(6, status="in_transit", checked_hours_ago=12)
    too_new = await h.seed(1)
    too_old = await h.seed(20)
    no_tracking = await h.seed(5, tracking=None)
    cancelled = await h.seed(5, cancelled=True)
    delivered = await h.seed(5, status="delivered")
    out_for_delivery = await h.seed(5, status="out_for_delivery")
    recently_checked = await h.seed(5, status="in_transit", checked_hours_ago=1)
    parked = await h.seed(5)
    order_of_parked = h.order_gids[-1]
    await h.store.record_pending_delivery_confirmation(
        fulfillment_gid=parked, order_gid=order_of_parked, phone_e164=PHONE, due_at=NOW
    )
    messaged = await h.seed(5)
    key = f"fulfillment_delayed_in_transit:{messaged}"
    h.dedupe_keys.append(key)
    await h.store.enqueue_outbound(OutboundDraft(
        dedupe_key=key, kind="fulfillment_delayed_in_transit", phone_e164=PHONE,
        payload_json="{}",
    ))
    found = await h.find()
    mine = [g for g in found if g in {
        eligible, in_transit, too_new, too_old, no_tracking, cancelled, delivered,
        out_for_delivery, recently_checked, parked, messaged,
    }]
    assert mine == [eligible, in_transit]  # never-checked first, then the oldest check


async def test_candidate_carries_tracking_and_ship_time(h: Harness) -> None:
    fgid = await h.seed(4)
    found = await h.store.find_transit_candidates(
        shipped_after=NOW - timedelta(days=15), shipped_before=NOW - timedelta(days=3),
        checked_before=NOW - timedelta(hours=6), limit=500,
    )
    mine = [c for c in found if c.fulfillment_gid == fgid]
    assert len(mine) == 1
    assert mine[0].tracking_number == "AWB1"
    assert mine[0].order_gid == h.order_gids[-1]
    assert abs((mine[0].shipped_at - (NOW - timedelta(days=4))).total_seconds()) < 2
```

- [ ] **Step 2: Run to verify they fail**

Run: `python -m pytest tests/store/test_transit_candidates.py -q`
Expected: FAIL (`AttributeError: ... find_transit_candidates`).

- [ ] **Step 3: Implement**

`store/base.py`:

```python
# shipment_status values that take a fulfillment out of the delayed-in-transit sweep (delivered or
# returned, a failed attempt -- out of scope for this message -- or already out for delivery).
TRANSIT_SWEEP_EXCLUDED_STATES: tuple[str, ...] = (
    "delivered", "failure", "rto", "undelivered", "cancelled", "out_for_delivery",
    "attempted_delivery",
)
DELAYED_DEDUPE_PREFIX = "fulfillment_delayed_in_transit:"


@dataclass(frozen=True)
class TransitCandidate:
    """A shipped, not-yet-delivered fulfillment the proactive-shipping sweep should re-check."""

    fulfillment_gid: str
    order_gid: str
    tracking_number: str
    shipped_at: datetime
```

Protocol method (after `get_fulfillment_notify_state`):

```python
    async def find_transit_candidates(
        self, *, shipped_after: datetime, shipped_before: datetime, checked_before: datetime,
        limit: int,
    ) -> list[TransitCandidate]: ...
```

`memory.py`:

```python
    async def find_transit_candidates(
        self, *, shipped_after: datetime, shipped_before: datetime, checked_before: datetime,
        limit: int,
    ) -> list[TransitCandidate]:
        found: list[tuple[tuple[datetime, datetime], TransitCandidate]] = []
        for order_gid, fmap in self.fulfillments.items():
            order = self.orders.get(order_gid)
            if order is None or order.is_cancelled():
                continue
            for f in fmap.values():
                shipped_at = _parse_iso(f.created_at)
                if shipped_at is None or not shipped_after <= shipped_at <= shipped_before:
                    continue
                if not f.tracking_number or f.shipment_status in TRANSIT_SWEEP_EXCLUDED_STATES:
                    continue
                checked = _parse_iso(f.tracking_checked_at)
                if checked is not None and checked >= checked_before:
                    continue
                if f.gid in self._pending_confirmations:
                    continue
                if f"{DELAYED_DEDUPE_PREFIX}{f.gid}" in self.outbound:
                    continue
                candidate = TransitCandidate(f.gid, order_gid, f.tracking_number, shipped_at)
                found.append(((checked or _MIN_TS, shipped_at), candidate))
        found.sort(key=lambda item: item[0])  # never-checked (_MIN_TS) first, like NULLS FIRST
        return [candidate for _key, candidate in found[:limit]]
```

`postgres.py`:

```python
    async def find_transit_candidates(
        self, *, shipped_after: datetime, shipped_before: datetime, checked_before: datetime,
        limit: int,
    ) -> list[TransitCandidate]:
        # Small table (a few thousand fulfillments): the created_at range + joins need no new
        # index. NOT EXISTS on outbound_messages uses its UNIQUE(dedupe_key) index.
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT f.gid, f.order_gid, f.tracking_number, f.created_at"
                " FROM fulfillments f JOIN orders o ON o.gid = f.order_gid"
                " WHERE f.created_at >= $1 AND f.created_at <= $2"
                "   AND o.cancelled_at IS NULL"
                "   AND f.tracking_number IS NOT NULL AND f.tracking_number <> ''"
                "   AND (f.shipment_status IS NULL OR NOT (f.shipment_status = ANY($3::text[])))"
                "   AND (f.tracking_checked_at IS NULL OR f.tracking_checked_at < $4)"
                "   AND NOT EXISTS (SELECT 1 FROM pending_delivery_confirmations p"
                "                   WHERE p.fulfillment_gid = f.gid)"
                "   AND NOT EXISTS (SELECT 1 FROM outbound_messages m"
                "                   WHERE m.dedupe_key = $5 || f.gid)"
                " ORDER BY f.tracking_checked_at ASC NULLS FIRST, f.created_at ASC"
                " LIMIT $6",
                shipped_after, shipped_before, list(TRANSIT_SWEEP_EXCLUDED_STATES),
                checked_before, DELAYED_DEDUPE_PREFIX, limit,
            )
        return [
            TransitCandidate(
                fulfillment_gid=str(r["gid"]),
                order_gid=str(r["order_gid"]),
                tracking_number=str(r["tracking_number"]),
                shipped_at=r["created_at"],
            )
            for r in rows
        ]
```

(Import `TRANSIT_SWEEP_EXCLUDED_STATES`, `DELAYED_DEDUPE_PREFIX`, `TransitCandidate` from `app.store.base` in both files.)

- [ ] **Step 4: Run to verify they pass**

Run: `python -m pytest tests/store -q`; with the scratch DB `TEST_DATABASE_URL=<scratch dsn> python -m pytest tests/store/test_transit_candidates.py -q`; full suite, `ruff check .`, `mypy app`.
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add backend/app/store/base.py backend/app/store/memory.py backend/app/store/postgres.py backend/tests/store/test_transit_candidates.py
git commit -m "feat(store): in-transit fulfillment candidates for the proactive sweep

Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

### Task 17: Controls, outbox prefixes, admin display, and the out-for-delivery webhook trigger

**Files:**
- Modify: `backend/app/admin/controls.py`, `admin/static/index.html`, `admin/static/admin.js`, `backend/app/admin/router.py` (`_TEMPLATE_MESSAGE_TEMPLATES`), `backend/app/jobs/outbox_drain.py` (`_FULFILLMENT_DEDUPE_PREFIXES`), `backend/app/channels/shopify_webhook.py`
- Test: `tests/admin/test_controls.py`, `tests/admin/test_controls_ui_fields.py` (extend `FIELDS`), `tests/test_outbox_drain_job.py`, `tests/test_shopify_webhook.py` (append), `tests/admin/test_thread_template_fidelity.py` (append)

**Interfaces:**
- Produces:
  - `AdminControls.proactive_shipping: Literal["off", "on"] = "off"`, `AdminControls.delayed_transit_days: int = Field(default=3, ge=2, le=10)`.
  - `TEMPLATE_NAME_OUT_FOR_DELIVERY = "order_out_for_delivery"`, `TEMPLATE_NAME_DELAYED = "order_delayed_in_transit"` in `shopify_webhook.py`.
  - `_enqueue_and_send_fulfillment_notification(..., *, send_timeout: float = ..., send_inline: bool = True) -> bool` (when False the row is only queued; the drain sends it).
  - The drain accepts `fulfillment_out_for_delivery:` and `fulfillment_delayed_in_transit:` dedupe keys.

- [ ] **Step 1: Write the failing tests**

`tests/admin/test_controls_ui_fields.py`: extend

```python
FIELDS = [
    ("c-backup-model", "llm_backup_model"),
    ("c-proactive", "proactive_shipping"),
    ("c-delayed-days", "delayed_transit_days"),
]
```

`tests/admin/test_controls.py`:

```python
def test_proactive_controls_default_off_and_validate(client: TestClient) -> None:
    login(client)
    base = client.get("/admin/controls").json()
    assert base["proactive_shipping"] == "off"
    assert base["delayed_transit_days"] == 3
    body = {**base, "proactive_shipping": "on", "delayed_transit_days": 4}
    assert client.put("/admin/controls", json=body).status_code == 200
    saved = client.get("/admin/controls").json()
    assert (saved["proactive_shipping"], saved["delayed_transit_days"]) == ("on", 4)
    for bad in ({"proactive_shipping": "yes"}, {"delayed_transit_days": 1},
                {"delayed_transit_days": 11}):
        assert client.put("/admin/controls", json={**base, **bad}).status_code == 422
```

`tests/test_outbox_drain_job.py`:

```python
@pytest.mark.parametrize(
    "prefix", ["fulfillment_out_for_delivery:", "fulfillment_delayed_in_transit:"]
)
def test_gid_from_dedupe_key_accepts_the_proactive_prefixes(prefix: str) -> None:
    from app.jobs.outbox_drain import _gid_from_dedupe_key

    gid = "gid://shopify/Fulfillment/9"
    assert _gid_from_dedupe_key(f"{prefix}{gid}") == gid
```

`tests/admin/test_thread_template_fidelity.py`:

```python
@pytest.mark.parametrize(
    ("template", "expected"),
    [
        ("order_out_for_delivery",
         "Hi Suman, your Thetavas order tavas3733 is out for delivery today. Please keep your "
         "phone reachable so the courier can contact you."),
        ("order_delayed_in_transit",
         "Hi Suman, your Thetavas order tavas3733 is taking a little longer than usual to "
         "reach you. It is still on its way with the courier, and we are keeping track of it. "
         "If you have any questions, just reply to this message."),
    ],
)
def test_proactive_templates_render_their_approved_wording(template: str, expected: str) -> None:
    import json

    from app.admin.router import _template_message_text

    payload = json.dumps(
        {"template": template, "language": "en", "body_params": ["Suman", "tavas3733"]}
    )
    assert _template_message_text(payload) == expected
```

(Add `import pytest` to that file if it is not imported.)

`tests/test_shopify_webhook.py`:

```python
async def _ofd_event(order_gid: str, fulfillment_gid: str, webhook_id: str) -> None:
    fpayload = fulfillment_payload(order_gid, fulfillment_gid)
    fpayload["shipment_status"] = "out_for_delivery"
    fbody = json.dumps(fpayload).encode()
    await post(fbody, headers(fbody, topic="fulfillments/update", webhook_id=webhook_id))


async def test_out_for_delivery_is_queued_not_sent_inline_when_enabled() -> None:
    order_gid, fgid = "gid://shopify/Order/600", "gid://shopify/Fulfillment/600"
    body = json.dumps(payload(order_gid)).encode()
    await post(body, headers(body, webhook_id="wh-o-600"))
    store = get_container().ingest
    await get_container().config.set_plain("proactive_shipping", "on")
    await _ofd_event(order_gid, fgid, "wh-f-600a")
    await _ofd_event(order_gid, fgid, "wh-f-600b")  # replay: still one row
    key = f"fulfillment_out_for_delivery:{fgid}"
    assert [k for k in store.outbound if k == key] == [key]  # type: ignore[attr-defined]
    params = json.loads(store.outbound[key].payload_json)  # type: ignore[attr-defined]
    assert params == {
        "template": "order_out_for_delivery", "language": "en",
        "body_params": ["Suman B", "tavas3733"],
    }
    assert store._outbound_meta[key].state == "queued"  # type: ignore[attr-defined]


async def test_out_for_delivery_is_not_queued_while_the_switch_is_off() -> None:
    order_gid, fgid = "gid://shopify/Order/601", "gid://shopify/Fulfillment/601"
    body = json.dumps(payload(order_gid)).encode()
    await post(body, headers(body, webhook_id="wh-o-601"))
    await _ofd_event(order_gid, fgid, "wh-f-601")
    assert f"fulfillment_out_for_delivery:{fgid}" not in get_container().ingest.outbound  # type: ignore[attr-defined]


async def test_out_for_delivery_is_never_queued_for_a_cancelled_order() -> None:
    from dataclasses import replace

    order_gid, fgid = "gid://shopify/Order/602", "gid://shopify/Fulfillment/602"
    body = json.dumps(payload(order_gid)).encode()
    await post(body, headers(body, webhook_id="wh-o-602"))
    store = get_container().ingest
    store.orders[order_gid] = replace(  # type: ignore[attr-defined]
        store.orders[order_gid], cancelled_at="2026-12-09T00:00:00Z"  # type: ignore[attr-defined]
    )
    await get_container().config.set_plain("proactive_shipping", "on")
    await _ofd_event(order_gid, fgid, "wh-f-602")
    assert f"fulfillment_out_for_delivery:{fgid}" not in store.outbound  # type: ignore[attr-defined]
```

- [ ] **Step 2: Run to verify they fail**

Run: `python -m pytest tests/admin tests/test_outbox_drain_job.py tests/test_shopify_webhook.py -q`
Expected: FAIL on the new tests.

- [ ] **Step 3: Implement**

`controls.py` `AdminControls` (after `llm_backup_model`):

```python
    # Proactive shipping messages (spec 2026-12-09, part 4). Off until both Meta templates are
    # approved; N days without a courier scan before the "delayed" message.
    proactive_shipping: Literal["off", "on"] = "off"
    delayed_transit_days: int = Field(default=3, ge=2, le=10)
```

Add `"proactive_shipping"` to `_STR_KEYS` and `"delayed_transit_days"` to `_INT_KEYS`.

`index.html` after the backup-model field:

```html
        <div class="field"><label for="c-proactive">Proactive shipping messages</label>
          <select id="c-proactive">
            <option value="off">off</option><option value="on">on</option>
          </select></div>
        <div class="field"><label for="c-delayed-days">"Delayed" after days without a courier scan</label>
          <input type="number" id="c-delayed-days" min="2" max="10" /></div>
```

`admin.js` load:

```javascript
  el("c-proactive").value = c.proactive_shipping;
  el("c-delayed-days").value = c.delayed_transit_days;
```

save body:

```javascript
    proactive_shipping: el("c-proactive").value,
    delayed_transit_days: parseInt(el("c-delayed-days").value, 10),
```

`admin/router.py` `_TEMPLATE_MESSAGE_TEMPLATES` add:

```python
    "order_out_for_delivery": (
        "Hi {0}, your Thetavas order {1} is out for delivery today. Please keep your phone "
        "reachable so the courier can contact you."
    ),
    "order_delayed_in_transit": (
        "Hi {0}, your Thetavas order {1} is taking a little longer than usual to reach you. It "
        "is still on its way with the courier, and we are keeping track of it. If you have any "
        "questions, just reply to this message."
    ),
```

`outbox_drain.py`:

```python
_FULFILLMENT_DEDUPE_PREFIXES = (
    "fulfillment_shipped:",
    "fulfillment_delivered:",
    "fulfillment_out_for_delivery:",
    "fulfillment_delayed_in_transit:",
)
```

`shopify_webhook.py`: constants next to `TEMPLATE_NAME_DELIVERED`:

```python
# Proactive shipping templates (spec 2026-12-09): UTILITY, en only, positional [name, order].
TEMPLATE_NAME_OUT_FOR_DELIVERY = "order_out_for_delivery"
TEMPLATE_NAME_DELAYED = "order_delayed_in_transit"
```

helper:

```python
async def _proactive_enabled(c: Container) -> bool:
    """The owner's proactive-shipping switch, read raw so channels/ stays admin-free. A read
    failure means off: it must never block or fail the ack."""
    try:
        return (await c.config.get_plain("proactive_shipping")) == "on"
    except Exception as exc:
        logger.warning("proactive switch read failed: type=%s", type(exc).__name__)
        return False
```

`_enqueue_and_send_fulfillment_notification`: add `send_inline: bool = True` after `send_timeout`, and right after the `if outbound_id is None: return True` block:

```python
    if not send_inline:
        # Queued only: the outbox-drain job sends it, so this webhook keeps a single inline send.
        return True
```

`_notify_fulfillment_events`:

```python
    is_out_for_delivery = raw_payload.get("shipment_status") == "out_for_delivery"
    if not is_shipped and not is_delivered and not is_out_for_delivery:
        return
```

and after the `if is_shipped:` block (before `if is_delivered:`):

```python
    if is_out_for_delivery and not order.is_cancelled() and await _proactive_enabled(c):
        # One per fulfillment (dedupe key). Queued, not sent inline: the shipped send is this
        # webhook's single inline send budget; the drain re-checks the order (stale guard).
        await _enqueue_and_send_fulfillment_notification(
            c,
            order_gid=order_gid,
            dedupe_key=f"fulfillment_out_for_delivery:{fulfillment.gid}",
            phone=to,
            template=TEMPLATE_NAME_OUT_FOR_DELIVERY,
            body_params=[name, order.name],
            send_inline=False,
        )
```

Update the docstring of `_notify_fulfillment_events` with one sentence on out-for-delivery.

- [ ] **Step 4: Run to verify they pass**

Run: `python -m pytest tests/admin tests/test_outbox_drain_job.py tests/test_shopify_webhook.py -q`, full suite, `ruff check .`, `mypy app`.
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add backend/app/admin/controls.py backend/app/admin/static/index.html backend/app/admin/static/admin.js backend/app/admin/router.py backend/app/jobs/outbox_drain.py backend/app/channels/shopify_webhook.py backend/tests/admin/test_controls.py backend/tests/admin/test_controls_ui_fields.py backend/tests/admin/test_thread_template_fidelity.py backend/tests/test_outbox_drain_job.py backend/tests/test_shopify_webhook.py
git commit -m "feat: proactive shipping controls and the out-for-delivery webhook trigger

Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

### Task 18: The `proactive_shipping` sweep job

**Files:**
- Create: `backend/app/jobs/proactive_shipping.py`, `backend/tests/test_proactive_shipping_job.py`
- Modify: `backend/app/jobs/router.py` (register)

**Interfaces:**
- Consumes: `find_transit_candidates` (Task 16), `fetch_tracking` + `last_scan_on` + `is_delayed_in_transit` + `ist_today` (Task 15), `normalized_shipment_status`, `set_fulfillment_shipment_status`, `_enqueue_and_send_fulfillment_notification(..., send_timeout=SWEEP_SEND_TIMEOUT_SECONDS)`, template constants (Task 17), `controls.proactive_shipping`, `controls.delayed_transit_days`.
- Produces: `async def run_proactive_shipping(c: Container) -> dict[str, Any]` registered as job `proactive_shipping` (`/internal/jobs/proactive_shipping`). Returns `{"checked", "out_for_delivery", "delayed", "settled", "unreadable", "errors"}` or `{"checked": 0, "reason": "proactive_shipping off"}`.

- [ ] **Step 1: Write the failing tests**

```python
"""proactive_shipping sweep: out-for-delivery and delayed-in-transit, once per fulfillment."""

import json
from datetime import UTC, date, datetime, timedelta

import pytest

from app.admin.controls import AdminControls, save_controls
from app.core.transit_delay import ist_today
from app.deps import get_container, reset_container
from app.jobs.proactive_shipping import run_proactive_shipping
from app.shopify.ad2ship import Ad2shipTracking
from app.shopify.models import Fulfillment, Order

PHONE = "+919664290413"
NOW = datetime.now(UTC)
TODAY = ist_today(NOW)


@pytest.fixture(autouse=True)
async def _fresh(master_key: str, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("APP_MASTER_KEY", master_key)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    reset_container()
    await save_controls(
        get_container().config, AdminControls(send_mode="live", proactive_shipping="on")
    )
    yield
    reset_container()


@pytest.fixture
def sends(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    budgets: list[float] = []

    async def spy(c: object, outbound_id: int | None, timeout: float = 3.0) -> None:
        budgets.append(timeout)

    monkeypatch.setattr("app.channels.shopify_webhook.send_inline_outbound", spy)
    return budgets


def _tracking(status: str, last_scan_on: date | None) -> Ad2shipTracking:
    return Ad2shipTracking(
        status=status, status_label=status, current_city=None, current_hub=None,
        last_scan=None, last_scan_remark=None, last_scan_at=None, expected_date=None,
        last_scan_on=last_scan_on,
    )


def _ad2ship(monkeypatch: pytest.MonkeyPatch, by_awb: dict[str, Ad2shipTracking | None]) -> list[str]:
    fetched: list[str] = []

    async def fake_fetch(http: object, awb: str, *, timeout: float = 4.0) -> Ad2shipTracking | None:
        fetched.append(awb)
        return by_awb.get(awb)

    monkeypatch.setattr("app.jobs.proactive_shipping.fetch_tracking", fake_fetch)
    return fetched


async def _seed(n: int, days_ago: float = 5) -> str:
    store = get_container().ingest
    order_gid, fgid = f"gid://shopify/Order/{n}", f"gid://shopify/Fulfillment/{n}"
    await store.upsert_order_mirror(Order(
        gid=order_gid, name=f"tavas{n}", email=None, phone=PHONE, shipping_phone=None,
        billing_phone=None, financial_status="PENDING", fulfillment_status="FULFILLED",
        cancelled_at=None, tags=(), payment_gateway_names=(), total=None, customer_locale=None,
    ))
    await store.upsert_fulfillment(order_gid, Fulfillment(
        gid=fgid, status="success", tracking_company="Delhivery", tracking_number=f"AWB{n}",
        tracking_url=None, created_at=(NOW - timedelta(days=days_ago)).isoformat(),
    ))
    return fgid


def _payload(key: str) -> dict[str, object]:
    return json.loads(get_container().ingest.outbound[key].payload_json)  # type: ignore[attr-defined]


async def test_switch_off_does_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    await save_controls(get_container().config, AdminControls(send_mode="live"))
    fetched = _ad2ship(monkeypatch, {})
    await _seed(1001)
    assert await run_proactive_shipping(get_container()) == {
        "checked": 0, "reason": "proactive_shipping off",
    }
    assert fetched == []


async def test_no_scan_for_n_days_sends_the_delayed_message_once(
    monkeypatch: pytest.MonkeyPatch, sends: list[float]
) -> None:
    fgid = await _seed(1002)
    _ad2ship(monkeypatch, {"AWB1002": _tracking("in_transit", TODAY - timedelta(days=3))})
    result = await run_proactive_shipping(get_container())
    assert result["delayed"] == 1
    key = f"fulfillment_delayed_in_transit:{fgid}"
    assert _payload(key) == {
        "template": "order_delayed_in_transit", "language": "en",
        "body_params": ["-", "tavas1002"],
    }
    assert sends == [4.0]
    again = await run_proactive_shipping(get_container())
    assert again["checked"] == 0  # excluded once messaged (and recently checked)


async def test_recent_scan_is_not_delayed_but_the_status_is_stored(
    monkeypatch: pytest.MonkeyPatch, sends: list[float]
) -> None:
    fgid = await _seed(1003)
    _ad2ship(monkeypatch, {"AWB1003": _tracking("in_transit", TODAY - timedelta(days=1))})
    result = await run_proactive_shipping(get_container())
    assert result["delayed"] == 0 and sends == []
    state = await get_container().ingest.get_fulfillment_notify_state(fgid)
    assert state is not None and state.shipment_status == "in_transit"


async def test_out_for_delivery_found_by_the_sweep_is_sent(
    monkeypatch: pytest.MonkeyPatch, sends: list[float]
) -> None:
    fgid = await _seed(1004)
    _ad2ship(monkeypatch, {"AWB1004": _tracking("out_for_delivery", TODAY)})
    result = await run_proactive_shipping(get_container())
    assert result["out_for_delivery"] == 1
    assert _payload(f"fulfillment_out_for_delivery:{fgid}")["template"] == "order_out_for_delivery"


async def test_delivered_or_rto_is_recorded_and_never_messaged(
    monkeypatch: pytest.MonkeyPatch, sends: list[float]
) -> None:
    delivered, rto = await _seed(1005), await _seed(1006)
    _ad2ship(monkeypatch, {
        "AWB1005": _tracking("delivered", TODAY), "AWB1006": _tracking("rto_in_transit", TODAY),
    })
    result = await run_proactive_shipping(get_container())
    assert result["settled"] == 2 and sends == []
    for fgid, expected in ((delivered, "delivered"), (rto, "rto")):
        state = await get_container().ingest.get_fulfillment_notify_state(fgid)
        assert state is not None and state.shipment_status == expected


async def test_unreadable_tracking_sends_nothing(
    monkeypatch: pytest.MonkeyPatch, sends: list[float]
) -> None:
    await _seed(1007)
    _ad2ship(monkeypatch, {"AWB1007": None})
    result = await run_proactive_shipping(get_container())
    assert result["unreadable"] == 1 and sends == []


async def test_one_failing_row_does_not_stop_the_batch(
    monkeypatch: pytest.MonkeyPatch, sends: list[float]
) -> None:
    await _seed(1008)
    await _seed(1009)
    _ad2ship(monkeypatch, {
        "AWB1008": _tracking("in_transit", TODAY - timedelta(days=5)),
        "AWB1009": _tracking("in_transit", TODAY - timedelta(days=5)),
    })
    store = get_container().ingest
    real = store.get_mirrored_order

    async def flaky(gid: str) -> Order | None:
        if gid.endswith("/1008"):
            raise RuntimeError("db blip")
        return await real(gid)

    monkeypatch.setattr(store, "get_mirrored_order", flaky)
    result = await run_proactive_shipping(get_container())
    assert result["errors"] == 1 and result["delayed"] == 1


def test_job_is_registered() -> None:
    from app.jobs.router import JOBS

    assert "proactive_shipping" in JOBS
```

- [ ] **Step 2: Run to verify they fail**

Run: `python -m pytest tests/test_proactive_shipping_job.py -q`
Expected: FAIL (module missing).

- [ ] **Step 3: Implement**

```python
"""Proactive shipping sweep (chat quality improvements, 2026-12-09, part 4).

Repeated "where is my order / kab milega" chats were half of all customer messages. This job
re-checks shipped, not-yet-delivered fulfillments on the ad2ship tracking page and sends, at most
once per fulfillment each: ``order_out_for_delivery`` when the courier has it out for delivery,
and ``order_delayed_in_transit`` when it is in transit with no courier scan for N days (owner
control ``delayed_transit_days``). Delivered/RTO shipments are recorded and never messaged.

Safety: off unless the owner switch ``proactive_shipping`` is on (both templates must be approved
first). Sends go through the outbox (dedupe key per fulfillment and kind), so ``send_mode`` and the
allowlist apply unchanged and the drain's stale guard re-checks the order. One row's failure never
aborts the batch. Nothing here touches Shopify state. Logs carry gids and exception type names.
"""

import logging
import traceback
from datetime import UTC, datetime, timedelta
from typing import Any

from app.admin.controls import load_controls
from app.channels.shopify_orders import customer_display_name
from app.channels.shopify_webhook import (
    SWEEP_SEND_TIMEOUT_SECONDS,
    TEMPLATE_NAME_DELAYED,
    TEMPLATE_NAME_OUT_FOR_DELIVERY,
    _enqueue_and_send_fulfillment_notification,
)
from app.core.delivery_outcome import normalized_shipment_status
from app.core.notify_guard import KIND_DELAYED, KIND_OUT_FOR_DELIVERY
from app.core.phone import normalize_phone
from app.core.transit_delay import is_delayed_in_transit, ist_today
from app.deps import Container
from app.shopify.ad2ship import fetch_tracking
from app.store.base import TransitCandidate

logger = logging.getLogger("app.jobs.proactive_shipping")

# 25 rows x (4 s ad2ship + 4 s send) worst case stays well inside the 300 s function limit.
_BATCH_LIMIT = 25
# Shipments older than this are left alone (p95 transit is 8 days).
_LOOKBACK = timedelta(days=15)
# A fulfillment is re-checked at most every 6 hours.
_RECHECK_AFTER = timedelta(hours=6)


def _log_row_failure(fulfillment_gid: str, exc: BaseException) -> None:
    frames = traceback.extract_tb(exc.__traceback__)
    location = f"{frames[-1].filename}:{frames[-1].lineno}" if frames else "unknown"
    logger.error(
        "proactive shipping: row failed gid=%s type=%s at=%s",
        fulfillment_gid, type(exc).__name__, location,
    )


async def _notify(c: Container, cand: TransitCandidate, kind: str, template: str) -> bool:
    """Queue + send one proactive message for this fulfillment. False when nothing was queued."""
    order = await c.ingest.get_mirrored_order(cand.order_gid)
    if order is None or order.is_cancelled():
        return False
    to = await c.ingest.get_mapping_phone(cand.order_gid) or normalize_phone(order.best_phone())
    if to is None:
        logger.info("proactive shipping: no deliverable phone for %s", cand.order_gid)
        return False
    return await _enqueue_and_send_fulfillment_notification(
        c,
        order_gid=cand.order_gid,
        dedupe_key=f"{kind}:{cand.fulfillment_gid}",
        phone=to,
        template=template,
        body_params=[customer_display_name(order), order.name],
        send_timeout=SWEEP_SEND_TIMEOUT_SECONDS,
    )


async def run_proactive_shipping(c: Container) -> dict[str, Any]:
    controls = await load_controls(c.config)
    if controls.proactive_shipping != "on":
        return {"checked": 0, "reason": "proactive_shipping off"}
    now = datetime.now(UTC)
    days = controls.delayed_transit_days
    candidates = await c.ingest.find_transit_candidates(
        shipped_after=now - _LOOKBACK,
        shipped_before=now - timedelta(days=days),
        checked_before=now - _RECHECK_AFTER,
        limit=_BATCH_LIMIT,
    )
    today = ist_today(now)
    out_for_delivery = delayed = settled = unreadable = errors = 0
    for cand in candidates:
        try:
            tracking = await fetch_tracking(c.http, cand.tracking_number)
            if tracking is None:
                unreadable += 1
                continue
            normalized = normalized_shipment_status(tracking)
            if normalized is not None:
                await c.ingest.set_fulfillment_shipment_status(
                    cand.fulfillment_gid, normalized,
                    tracking_city=tracking.current_city, tracking_hub=tracking.current_hub,
                    last_scan=tracking.last_scan_remark or tracking.last_scan,
                    expected_date=tracking.expected_date, checked_at=now,
                )
            if tracking.is_terminal():
                settled += 1
            elif tracking.status == "out_for_delivery":
                if await _notify(c, cand, KIND_OUT_FOR_DELIVERY, TEMPLATE_NAME_OUT_FOR_DELIVERY):
                    out_for_delivery += 1
            elif is_delayed_in_transit(tracking.status, tracking.last_scan_on, today, days):
                if await _notify(c, cand, KIND_DELAYED, TEMPLATE_NAME_DELAYED):
                    delayed += 1
        except Exception as exc:  # noqa: BLE001 - one row never fails the run (see reconcile)
            errors += 1
            _log_row_failure(cand.fulfillment_gid, exc)
    return {
        "checked": len(candidates), "out_for_delivery": out_for_delivery, "delayed": delayed,
        "settled": settled, "unreadable": unreadable, "errors": errors,
    }
```

`jobs/router.py`: `from app.jobs.proactive_shipping import run_proactive_shipping` and add `"proactive_shipping": run_proactive_shipping,` to `JOBS`.

Note for the implementer: `TODAY - timedelta(days=3)` in the test relies on `delayed_transit_days` default 3 and a candidate shipped 5 days ago (inside `[now-15d, now-3d]`).

- [ ] **Step 4: Run to verify they pass**

Run: `python -m pytest tests/test_proactive_shipping_job.py tests/test_jobs_router.py -q`, full suite, `ruff check .`, `mypy app`.
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add backend/app/jobs/proactive_shipping.py backend/app/jobs/router.py backend/tests/test_proactive_shipping_job.py
git commit -m "feat(jobs): proactive out-for-delivery and delayed-in-transit sweep

Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

### Task 19: OWNER GATE — schedule the sweep, switch on after approval, live check

Not executed by the developer. Requires Task 14 approval AND the Task 13 `outbox-drain` job (out-for-delivery rows from the webhook are queued only).

- [ ] **Step 1 (owner, after push/deploy of Phase 4):**

```sql
select cron.schedule(
  'proactive-shipping',
  '20 */2 * * *',
  $$select net.http_post(
      url => 'https://thetavas-bot.vercel.app/internal/jobs/proactive_shipping',
      headers => jsonb_build_object(
        'Content-Type', 'application/json',
        'X-Cron-Secret', (select decrypted_secret from vault.decrypted_secrets
                          where name = 'delivery_confirm_cron_secret')),
      body => '{}'::jsonb,
      timeout_milliseconds => 25000);$$
);
```

  While the switch is off, each run returns `{"checked": 0, "reason": "proactive_shipping off"}`.
- [ ] **Step 2 (owner):** after BOTH templates show "Approved" (UTILITY): with `send_mode = allowlist` and the owner's own number allowlisted first, set Controls -> Proactive shipping messages = on, N = 3. Use a real in-transit test order to confirm one message arrives and the second run sends nothing.
- [ ] **Step 3 (owner, live check over a week):** `SELECT kind, state, last_error_code, count(*) FROM outbound_messages WHERE kind IN ('fulfillment_out_for_delivery','fulfillment_delayed_in_transit') GROUP BY 1, 2, 3;` and the job results in `cron.job_run_details`. Expect no duplicates (dedupe key), `stale` suppressions only, and a drop in repeated "where is my order" chats. Confirm in Vercel logs whether `fulfillments/update` payloads ever carry `"shipment_status": "out_for_delivery"` (open point not verified); if never, out-for-delivery comes from the sweep only (every 2 hours).

---

## PHASE 5 — Ship and record

### Task 20: Verification, then owner gates for push, deploy, backup model and live checks

- [ ] **Step 1 (developer):** from `backend/`: `python -m pytest -q`, `ruff check .`, `mypy app`, the compliance grep over every changed `app/` file (empty), and, with the scratch DB, `TEST_DATABASE_URL=<scratch dsn> python -m pytest tests/store -q`. Paste the summary lines into the task report (superpowers:verification-before-completion).
- [ ] **Step 2 (developer):** route the changed files to `code-reviewer`, then `security-reviewer` (sensitive surfaces: webhook paths, outbound sends, admin controls).
- [ ] **Step 3: OWNER GATE — migration.** None. This plan adds no table, column or index (verified: every new query uses existing columns; `retry_count` already exists on `outbound_messages`). Nothing to apply to scratch or production.
- [ ] **Step 4: OWNER GATE — push and deploy.** Ask the owner for explicit approval before `git push` (Vercel deploys `main`). Each phase may be pushed on its own, in build order.
- [ ] **Step 5: OWNER GATE — backup model (Phase 1).** Confirm the model is enabled for the Vertex project/location, then verify it locally with production-equivalent env credentials (prints only ok + error kind, never a secret):

```bash
cd backend && python -c "import asyncio; from app.config.settings import Settings; from app.deps import build_provider; from app.providers.verify import verify_key; r = asyncio.run(verify_key(build_provider(Settings()), 'vertex_ai/gemini-2.5-flash', '', extra_params={'temperature': 0.3, 'reasoning_effort': 'medium'})); print(r.ok, r.kind)"
```

  If it prints `True None`, set Controls -> Backup AI model = `vertex_ai/gemini-2.5-flash` and save.
- [ ] **Step 6: OWNER GATE — live checks.**
  - Phase 1: over 7 days, `SELECT detail, count(*) FROM health_events WHERE kind = 'turn_fallback' AND created_at > now() - interval '7 days' GROUP BY 1;` shows `llm_unavailable` far below the previous 25 "Something went wrong" replies, and no new case with category from a provider error (`support_cases` opened at those times).
  - Phase 2: send "Hi, I'd like some help with my order." from the owner's phone: one list menu arrives; tap each row: Track (asks for the order number on a phone without orders), Return or exchange (policy answer), Help choosing or buying (fixed reply with the store link), Talk to the team (48-hour ack + owner alert). Check that `business.json` override in the admin carries the real store website (the seed has `https://thetavas.myshopify.com`).
  - Phase 3 and 4: Task 13 Step 3 and Task 19 Step 3.

### Task 21 (docs, via `doc-updater`)

- [ ] Update `docs/memory/component_registry.md` (new modules: `providers/resilient.py`, `core/greeting_menu.py`, `core/notify_guard.py`, `core/transit_delay.py`, `jobs/proactive_shipping.py`; `send_list`; new store methods and `TransitCandidate`; `OutboundClaim.retry_count`; `Ad2shipTracking.last_scan_on`), `docs/memory/api_registry.md` (`/internal/jobs/proactive_shipping`; controls fields `llm_backup_model`, `proactive_shipping`, `delayed_transit_days`; templates `order_out_for_delivery`, `order_delayed_in_transit`), `docs/FR/_pipeline_status.md` (feature row, the [CHECKPOINT] for the owner gates: templates submitted/approved, `outbox-drain` and `proactive-shipping` pg_cron jobs, backup model set, push/deploy, live checks), and `docs/memory/error_learnings.md` (non-obvious findings: agents swallow `ProviderError` so a retry must live inside the provider; the spec's "existing 1-minute outbox_drain job" did not exist in `cron.job`; the admin panel PUTs the whole controls document so a new control without a UI input is wiped on every save; the fulfillment inline budget was 2.0 s, not 3 s).
- [ ] Fold the "Spec deviations" below into `docs/superpowers/specs/2026-12-09-chat-quality-improvements-design.md` (a "Plan decisions" section answering the four open points).
- [ ] Commit: `docs: record chat quality improvements`.

---

## Spec deviations (found while reading the code)

1. **Where the retry lives.** The spec says `core/conversation.py` retries the agent call. Every agent and `classify_intent` catch `ProviderError` themselves and return the fallback, so conversation.py never sees the error. The retry and backup step live in `providers/resilient.py`, a wrapper the turn hands to the agents; conversation.py only creates it and records the event.
2. **Backup model storage.** The spec says "same encrypted vault as other LLM settings". A model id is not a secret; the only encrypted LLM value is the api key. It is stored as the plain `app_config` key `llm_backup_model`, set in the Controls screen, and must share the active provider's prefix so it uses the same credentials (api key or Vertex env credentials).
3. **Fallback wording.** The existing `error_fallback` copy ends "or we will connect you to our team". Since no case opens any more, that promise would be false; all four languages now read like the spec's own quote, "Something went wrong on our end. Please try again shortly."
4. **`turn_fallback` "stays".** No `turn_fallback` event was recorded for provider errors before. The plan adds `turn_fallback/llm_unavailable` once per failed batch. It feeds the existing aggregate `turn_degraded` health rule (3 events in 15 minutes), so a sustained outage can still page the owner through the health check; a single transient error never does, and never opens a case.
5. **"No open intake".** Complaint intake is a separate, not-yet-built plan. The greeting gate checks only "no open case"; the complaint-intake plan adds its intake condition to `greeting_allowed`.
6. **Greeting variants.** Beyond "hi", "hello", "hii", "hlo": repeated letters (hiiii, hellooo), "hey", and one filler word ("hi there", "hello ji", "hi team"). Any digit, "?" or non-Latin word is real content.
7. **"Help choosing or buying".** The tap gets fixed copy with the store link (no LLM). Running the product agent on the row title would search the catalog for "Help choosing or buying"; the customer's next message reaches the product agent through normal routing.
8. **"Return or exchange"** routes to the `policy` agent (return and exchange rules). An actual exchange request in the next message routes to the `exchange` agent as today.
9. **Inline wait.** The spec assumed 3 s; fulfillment sends use 2.0 s. Raised to 2.5 s in the webhook (cold-start margin under the 5 s ack) and 4.0 s in the delivery sweep (no ack). Not measured; Task 13 measures it.
10. **The 1-minute `outbox_drain` job does not exist** (verified in `cron.job`). Phase 3 adds it as an owner gate; until then a requeued row expires after 60 minutes, as harmless as today.
11. **Resend marker and second timeout.** "Not resent before" uses the existing `retry_count` column (shared with the delivery-failure auto-retry, so a resent row has one fewer delivery-failure retry). The resend goes through the drain (20 s httpx timeout), so the "second inline_timeout" is detected there as a timeout of the resend, written `resend_timeout`. A resend whose connection never opened (connect error) is retried normally, without an alert.
12. **Out-for-delivery trigger.** "From the existing fulfillment/delivery-confirm data" is too sparse (1,471 fulfillments have no status). Two triggers: the Shopify webhook's `shipment_status = out_for_delivery` (queued, sent by the drain, to keep one inline send per webhook) and the new sweep's ad2ship check. Whether Shopify sends that value for this store is unverified.
13. **Delayed definition.** "No status movement for N days" is measured from ad2ship's last scan date (new parse), N = 3 by default, only for shipments 3-15 days old; no scan date, no message.
14. **Template languages.** Sent in `en` only, like `order_shipped`/`order_delivered`; hi/gu wording is supplied for later submission; Hinglish has no Meta language code.
15. **Owner switch.** A new control `proactive_shipping` (default off) keeps Phase 4 dark until Meta approves the templates, which the spec's "ship after approval" needs.

## Rollback

- **Phase 1 (LLM).** Clear Controls -> Backup AI model to stop the backup step immediately. Full rollback: revert the Task 3 and Task 4 commits (Task 1 and 2 code is then unused and harmless). No data to clean.
- **Phase 2 (menu).** Revert the Task 7 and Task 8 commits: greetings go back to the LLM, list taps go back to `dispatch_button` (which replies with the fallback for an unknown id). Task 5/6 code is inert without them.
- **Phase 3 (resend).** Stop the drain: `select cron.unschedule('outbox-drain');` (requeued rows then expire after 60 minutes). Full rollback: revert the Task 11 commit (timed-out rows are terminal again) and, if needed, Task 12 (budgets back to 2.0 s). Store additions (Task 10) are backward compatible and can stay.
- **Phase 4 (proactive).** Set Controls -> Proactive shipping messages = off (the webhook stops queuing, the sweep stops at once). Then `select cron.unschedule('proactive-shipping');`. Code rollback: revert Tasks 17-18; queued proactive rows expire after 60 minutes.
- No schema changes anywhere, so no schema rollback.

## Self-review

1. **Spec coverage.**
   - Section 1 (resend): requeue once for shipped/delivered only, `retry_count == 0` (Tasks 9-11); picked up by the drain (Task 13); stale guard, `suppressed`/`stale` (Tasks 9-11); raised inline wait (Task 12); second timeout terminal + one owner alert (Task 11); kill switch/allowlist unchanged (`send_decision` runs first in `send_one_outbound`); confirmations untouched (`order_created` kinds excluded and tested).
   - Section 2 (LLM): retry once, backup model, total bounded by the caller's timeout (Task 1); backup key and where it is set (Task 2); no handoff, plain fallback, no case, no page (Tasks 3-4); event stays (Task 4); missing backup skips (Task 1 `select_backup_model`).
   - Section 3 (menu): opener + bare greetings, no open case, one LIST of four rows, fixed four-language copy, no LLM (Tasks 5-7); deterministic taps for all four rows (Tasks 7-8); free text after the menu (Task 7 test).
   - Section 4 (proactive): templates and wording (Task 14); out-for-delivery trigger (Tasks 17-18); delayed with owner-editable N (Tasks 15-18); outbox with dedupe per fulfillment and kind, kill switch unchanged (Tasks 17-18 reuse `_enqueue_and_send_fulfillment_notification`); never for delivered/RTO/cancelled (candidate query, sweep checks, drain stale guard).
   - Safety rules: no Shopify mutation anywhere; logs carry ids/type names; missing config degrades (blank backup, switch off, failing stale check retries, store-link lookup guarded).
   - Owner gates: templates (14), migration (20: none), backup model (20), push/deploy (20), live checks (13, 19, 20), pg_cron (13, 19). Doc task (21).
2. **Placeholder scan.** Every code step has full code; no TBD/TODO; commands and expected results are concrete. The one conditional instruction (Task 4 Step 4: extend a webhook test's scripted responses if it now sees a retry) names the exact change.
3. **Type consistency.** `ResilientProvider(inner, backup_model)` / `.exhausted` (Tasks 1, 4, 7); `AdminControls.llm_backup_model`, `proactive_shipping`, `delayed_transit_days` (Tasks 2, 17, 18); `MenuChoice`, `parse_menu_row_id`, `menu_message(...).rows: tuple[tuple[str, str], ...]` matches `send_list(rows: Sequence[tuple[str, str]])` (Tasks 5-8); `run_turn(..., menu_choice=...)` (Tasks 7-8); `FulfillmentNotifyState(order_gid, order_cancelled, shipment_status, delivery_confirmation_state)` (Tasks 9-11); `OutboundClaim.retry_count`, `requeue_inline_timeout_once(id) -> bool`, `mark_outbound_suppressed(id, code=None)`, `get_fulfillment_notify_state(gid)` (Tasks 10-11); `find_transit_candidates(*, shipped_after, shipped_before, checked_before, limit) -> list[TransitCandidate]` (Tasks 16, 18); `_enqueue_and_send_fulfillment_notification(..., *, send_timeout, send_inline)` (Tasks 12, 17, 18); `SWEEP_SEND_TIMEOUT_SECONDS`, `TEMPLATE_NAME_OUT_FOR_DELIVERY`, `TEMPLATE_NAME_DELAYED` (Tasks 12, 17, 18); `Ad2shipTracking.last_scan_on`, `is_delayed_in_transit(status, last_scan_on, today, days)`, `ist_today(now)` (Tasks 15, 18).

## Task count

- Phase 1 (LLM retry and backup model): 4 developer tasks (1-4).
- Phase 2 (greeting menu): 4 developer tasks (5-8).
- Phase 3 (resend): 4 developer tasks (9-12) + 1 owner gate (13).
- Phase 4 (proactive): 4 developer tasks (15-18) + 2 owner gates (14, 19).
- Phase 5: verification/owner gates (20) + docs (21).
