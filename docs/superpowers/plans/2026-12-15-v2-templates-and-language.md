# v2 Templates + Hindi/English Switch — Implementation Plan (Plan 1 of 4)

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking. In this repo ALL app code is written by the `developer` agent (CLAUDE.md rule 6), TDD (RED → GREEN → refactor).

**Goal:** Send the Meta-approved `v2_*` templates (English or Hindi) on every trigger that already exists, let a customer switch the whole bot to Hindi and back, and let a typed "cancel" bring up the safe cancel buttons.

**Architecture:** Pure template builders in `app/channels/v2_templates.py` produce the outbox payload (both languages' params pre-computed). A per-phone language preference (new `customer_language` table) picks the language at enqueue time and drives chat replies. The sender gains a URL-button parameter. The `templates_v2` admin switch planned here was removed (owner decision 2026-12-16): v2 and the language switch are always active; v1 templates remain only as data fallbacks (no AWB, v2 build error).

**Tech Stack:** Python 3.12, FastAPI, asyncpg/Postgres + in-memory stores, httpx, pytest + pytest-asyncio, ruff, mypy.

**Spec:** `docs/superpowers/specs/2026-12-15-lifecycle-templates-redesign-design.md` (§2, §2.1, §3, §7, §8a, §9).

**Plans 2–4 (separate, later):** 2 = In Your City + RTO (`v2_in_city`, `v2_rto`); 3 = address confirmation/change (`v2_address`); 4 = pincode directory + verification (`v2_pincode_warning`, `v2_cancelled`).

## Global Constraints

- Template names (Meta, same name for `en` and `hi`): `v2_prepaid`, `v2_cod`, `v2_dispatched`, `v2_out_for_delivery`, `v2_delivered`, `v2_delayed`.
- Body variables are NAMED (exact names in §8a of the spec). The URL button suffix is positional (one `text` parameter) and is the AWB: `https://ad2ship.com/track-order/{{1}}`.
- Meta rules: a variable value must be non-empty and contain no newline/tab and no run of 4+ spaces. Empty value → `EMPTY_PARAM_PLACEHOLDER` ("-"), as today.
- `v2_prepaid`, `v2_cod`, `v2_out_for_delivery`, `v2_delivered` have a REQUIRED image header: never send them without an image (use the configured fallback image, see Task 4).
- `v2_cod` has ONE quick-reply button: payload `order:confirm:{order_gid}`. No cancel button.
- CRITICAL RULE 2: typed text never mutates. Typed cancel only ever sends the existing two-phase `order:cancel:confirm:` / `order:cancel:abort:` buttons.
- Never log PII/secrets: log exception TYPE only on notify paths (existing pattern).
- DB migration (Task 2) must NOT be applied to production until the owner confirms (CRITICAL RULE 5). `git push` only with owner approval.
- Run `ruff check`, `ruff format --check`, `mypy app`, `pytest` green before each commit. Compliance grep from `.claude/rules/python/no-secrets.md` on every touched file under `app/`.

## File Structure

| File | Responsibility |
|---|---|
| Create `app/core/language_pref.py` | Pure: detect a language switch from inbound text; `Lang` type |
| Create `app/channels/v2_templates.py` | Pure: v2 template names + payload builders (both languages) |
| Modify `app/store/schema.sql`, `base.py`, `memory.py`, `postgres.py` | `customer_language` table + 3 IngestStore methods |
| Modify `app/channels/whatsapp_sender.py` | `send_template(..., url_button_suffix=)` |
| Modify `app/jobs/outbox_drain.py` | payload keys `url_suffix`, `fallback_image_url`, `body_params_hi`; `lang_resend:` dedupe family |
| Modify `app/admin/controls.py` (+ admin panel field) | `template_fallback_image_url` |
| Modify `app/channels/shopify_webhook.py` | orders/create + fulfillment notifications use v2 when on |
| Modify `app/jobs/proactive_shipping.py`, `delivery_confirm.py`, `reminders.py` | v2 sends + language |
| Create `app/core/cancel_offer.py` | Typed "cancel" → deterministic cancel-button offer |
| Create `app/core/language_switch.py` | On inbound: store preference, Hindi resend of last template, ack |
| Modify `app/core/conversation.py`, `app/core/order_actions.py`, `app/channels/copy.py` | use preference for chat language; new copy keys |

---

### Task 1: Language switch detector (pure)

**Files:**
- Create: `app/core/language_pref.py`
- Test: `tests/core/test_language_pref.py`

**Interfaces:**
- Produces: `Lang = Literal["en", "hi"]`; `detect_language_switch(text: str) -> Lang | None`; `is_language_keyword_only(text: str) -> bool`.

- [ ] **Step 1: Write the failing tests**

```python
import pytest

from app.core.language_pref import detect_language_switch, is_language_keyword_only


@pytest.mark.parametrize(
    "text",
    ["hindi", "Hindi", " HINDI ", "hindi.", "हिंदी", "हिन्दी", "hindi please", "hindi me bhejo"],
)
def test_hindi_keyword_switches_to_hindi(text: str) -> None:
    assert detect_language_switch(text) == "hi"


@pytest.mark.parametrize("text", ["english", "English", "ENGLISH!", "इंग्लिश", "english please"])
def test_english_keyword_switches_to_english(text: str) -> None:
    assert detect_language_switch(text) == "en"


def test_devanagari_message_switches_to_hindi() -> None:
    assert detect_language_switch("मेरा ऑर्डर कहाँ है") == "hi"


@pytest.mark.parametrize(
    "text",
    [
        "mera order kab aayega",  # Hinglish stays English: no switch
        "where is my order",
        "",
        "#TAVAS4012 मेरा",  # mostly Latin/digits: below the Devanagari threshold
        "I don't speak hindi well but ok",  # keyword must be a standalone short request
    ],
)
def test_no_switch(text: str) -> None:
    assert detect_language_switch(text) is None


@pytest.mark.parametrize("text", ["hindi", " Hindi. ", "हिंदी", "english"])
def test_keyword_only(text: str) -> None:
    assert is_language_keyword_only(text) is True


@pytest.mark.parametrize("text", ["hindi me bhejo", "मेरा ऑर्डर कहाँ है", "where is my order"])
def test_not_keyword_only(text: str) -> None:
    assert is_language_keyword_only(text) is False
```

- [ ] **Step 2: Run to verify failure**

Run: `pytest tests/core/test_language_pref.py -v` — Expected: FAIL (module not found).

- [ ] **Step 3: Implement**

```python
"""Customer language switch detection (spec 2026-12-15 §7). Pure, no I/O.

A switch is a deliberate request: the keyword alone or at the start of a short message
("hindi", "hindi please", "हिंदी"), or a message written mostly in Devanagari. Hinglish
(Roman-script Hindi) never switches.
"""

import re
from typing import Literal

Lang = Literal["en", "hi"]

_HI_KEYWORDS = ("hindi", "हिंदी", "हिन्दी")
_EN_KEYWORDS = ("english", "इंग्लिश")
_MAX_KEYWORD_MESSAGE_WORDS = 4
_DEVANAGARI_THRESHOLD = 0.6
_PUNCT_RE = re.compile(r"[^\w\sऀ-ॿ]")


def _words(text: str) -> list[str]:
    return _PUNCT_RE.sub(" ", text.casefold()).split()


def _keyword_lang(words: list[str]) -> Lang | None:
    if not words or len(words) > _MAX_KEYWORD_MESSAGE_WORDS:
        return None
    if words[0] in _HI_KEYWORDS:
        return "hi"
    if words[0] in _EN_KEYWORDS:
        return "en"
    return None


def _mostly_devanagari(text: str) -> bool:
    letters = [ch for ch in text if ch.isalpha()]
    if not letters:
        return False
    deva = sum(1 for ch in letters if "ऀ" <= ch <= "ॿ")
    return deva / len(letters) >= _DEVANAGARI_THRESHOLD


def detect_language_switch(text: str) -> Lang | None:
    keyword = _keyword_lang(_words(text))
    if keyword is not None:
        return keyword
    return "hi" if _mostly_devanagari(text) else None


def is_language_keyword_only(text: str) -> bool:
    words = _words(text)
    return len(words) == 1 and _keyword_lang(words) is not None
```

Note `"#TAVAS4012 मेरा"`: letters = TAVAS (5 Latin) + मेरा (Devanagari letters; combining marks are not `isalpha`, so ~3) → below 0.6 → None. If the test's ratio differs on your Python, adjust the test sample, not the threshold.

- [ ] **Step 4: Run tests** — `pytest tests/core/test_language_pref.py -v` → PASS.
- [ ] **Step 5: Commit** — `git commit -m "feat: add customer language switch detector"`

---

### Task 2: `customer_language` store

**Files:**
- Modify: `app/store/schema.sql` (append), `app/store/base.py` (IngestStore protocol), `app/store/memory.py` (InMemoryIngestStore), `app/store/postgres.py` (PostgresIngestStore)
- Test: `tests/store/test_customer_language.py` (in-memory) + extend `tests/test_postgres_store.py` following its existing skip-if-no-test-DB pattern.

**Interfaces:**
- Produces on `IngestStore`:
  - `async def get_customer_language(self, phone_e164: str) -> str | None`
  - `async def set_customer_language(self, phone_e164: str, language: str) -> None` (upsert; `language` ∈ {"en","hi"}, else `ValueError`)
  - `async def find_last_v2_outbound(self, phone_e164: str) -> OutboundDraft | None` — newest `outbound_messages` row for this phone with `state='sent'` whose `payload_json->>'template'` starts with `v2_` (returns dedupe_key, kind, phone, payload_json).

- [ ] **Step 1: Schema (append to `schema.sql`)**

```sql
-- Per-customer message language (spec 2026-12-15 §7). Absent row = English.
CREATE TABLE IF NOT EXISTS customer_language (
    phone_e164  text PRIMARY KEY,
    language    text NOT NULL CHECK (language IN ('en', 'hi')),
    updated_at  timestamptz NOT NULL DEFAULT now()
);
```

If `outbound_messages` has no index usable for `(phone_e164, created_at)`, also add
`CREATE INDEX IF NOT EXISTS idx_outbound_phone_created ON outbound_messages (phone_e164, created_at DESC);` (check existing indexes in `schema.sql` first).

- [ ] **Step 2: Failing tests (in-memory)**

```python
import json

import pytest

from app.store.base import OutboundDraft
from app.store.memory import InMemoryIngestStore

PHONE = "+919800000001"


@pytest.mark.asyncio
async def test_language_defaults_to_none_then_upserts() -> None:
    store = InMemoryIngestStore()
    assert await store.get_customer_language(PHONE) is None
    await store.set_customer_language(PHONE, "hi")
    assert await store.get_customer_language(PHONE) == "hi"
    await store.set_customer_language(PHONE, "en")
    assert await store.get_customer_language(PHONE) == "en"


@pytest.mark.asyncio
async def test_set_language_rejects_unknown() -> None:
    with pytest.raises(ValueError):
        await InMemoryIngestStore().set_customer_language(PHONE, "gu")


@pytest.mark.asyncio
async def test_find_last_v2_outbound_picks_newest_sent_v2() -> None:
    store = InMemoryIngestStore()
    for key, template in (
        ("order_created:gid://shopify/Order/1", "v2_cod"),
        ("fulfillment_shipped:gid://shopify/Fulfillment/2", "v2_dispatched"),
        ("fulfillment_delivered:gid://shopify/Fulfillment/3", "order_delivered"),  # v1: ignored
    ):
        row_id = await store.enqueue_outbound(
            OutboundDraft(
                dedupe_key=key,
                kind=key.split(":", 1)[0],
                phone_e164=PHONE,
                payload_json=json.dumps({"template": template, "language": "en"}),
            )
        )
        assert row_id is not None
        await store.mark_outbound_sent(row_id, f"wamid.{row_id}")
    last = await store.find_last_v2_outbound(PHONE)
    assert last is not None
    assert json.loads(last.payload_json)["template"] == "v2_dispatched"
    assert await store.find_last_v2_outbound("+910000000000") is None
```

(`mark_outbound_sent` on the in-memory store may require the row to be claimed first; if so, claim it with the store's existing `claim_outbound_by_id` before marking — follow the existing tests in `tests/test_outbox_drain_job.py`.)

- [ ] **Step 3: Implement** the three methods in `base.py` (protocol), `memory.py`, `postgres.py`. Postgres:

```python
async def get_customer_language(self, phone_e164: str) -> str | None:
    return await self._pool.fetchval(
        "SELECT language FROM customer_language WHERE phone_e164 = $1", phone_e164
    )

async def set_customer_language(self, phone_e164: str, language: str) -> None:
    if language not in ("en", "hi"):
        raise ValueError("unsupported language")
    await self._pool.execute(
        """INSERT INTO customer_language (phone_e164, language) VALUES ($1, $2)
           ON CONFLICT (phone_e164) DO UPDATE SET language = EXCLUDED.language, updated_at = now()""",
        phone_e164,
        language,
    )

async def find_last_v2_outbound(self, phone_e164: str) -> OutboundDraft | None:
    row = await self._pool.fetchrow(
        """SELECT dedupe_key, kind, phone_e164, payload_json FROM outbound_messages
           WHERE phone_e164 = $1 AND state = 'sent'
             AND (payload_json::jsonb ->> 'template') LIKE 'v2\\_%'
           ORDER BY created_at DESC LIMIT 1""",
        phone_e164,
    )
    return None if row is None else OutboundDraft(**dict(row))
```

Match the class's real pool attribute/acquire pattern and the real column names (check `CREATE TABLE outbound_messages`; if `payload_json` is already `jsonb`, drop the cast).

- [ ] **Step 4: Run** `pytest tests/store -v` + postgres tests (if a test DB is configured) → PASS.
- [ ] **Step 5: Commit** — `git commit -m "feat: add customer_language store and last v2 outbound lookup"`
- [ ] **Step 6: STOP — owner gate.** Report the exact SQL to the owner; apply to production only after explicit approval.

---

### Task 3: Sender URL button + outbox payload keys

**Files:**
- Modify: `app/channels/whatsapp_sender.py` (`send_template`), `app/jobs/outbox_drain.py` (`TemplatePayload`, `parse_payload`, `send_one_outbound`)
- Test: `tests/test_whatsapp_sender.py` (or the existing sender test file), `tests/test_outbox_drain_job.py`

**Interfaces:**
- `send_template(..., button_payloads=(), header_image_url=None, url_button_suffix: str | None = None, timeout=20.0)` — when `url_button_suffix` is set, appends `{"type": "button", "sub_type": "url", "index": "0", "parameters": [{"type": "text", "text": url_button_suffix}]}` (v2 URL-button templates have no quick-reply buttons, so index 0).
- `TemplatePayload` gains `url_suffix: str | None = None`, `fallback_image_url: str | None = None`, `body_params_hi: dict[str, str] | None = None` (parsed; non-https fallback dropped; non-dict / non-str values → None).
- In `send_one_outbound`: pass `url_button_suffix=payload.url_suffix`. On a Meta media error with an image: retry with `payload.fallback_image_url` when present, else (as today) image-less.

- [ ] **Step 1: Failing tests**

```python
# sender
@pytest.mark.asyncio
async def test_send_template_adds_url_button_suffix(httpx_mock, wa_cfg) -> None:
    httpx_mock.add_response(json={"messages": [{"id": "wamid.1"}]})
    await send_template(
        httpx.AsyncClient(), wa_cfg, "+919800000001", "v2_dispatched", "hi",
        {"customer_name": "Priya", "order_id": "#1", "courier_name": "Delhivery"},
        url_button_suffix="1234567890123",
    )
    sent = json.loads(httpx_mock.get_requests()[0].content)
    assert sent["template"]["language"] == {"code": "hi"}
    assert sent["template"]["components"][-1] == {
        "type": "button", "sub_type": "url", "index": "0",
        "parameters": [{"type": "text", "text": "1234567890123"}],
    }

# outbox
def test_parse_payload_reads_v2_keys() -> None:
    p = parse_payload(json.dumps({
        "template": "v2_dispatched", "language": "en",
        "body_params": {"customer_name": "Priya"},
        "body_params_hi": {"customer_name": "Priya"},
        "url_suffix": "AWB1", "fallback_image_url": "https://cdn.example/logo.png",
    }))
    assert p is not None
    assert (p.url_suffix, p.fallback_image_url) == ("AWB1", "https://cdn.example/logo.png")
    assert p.body_params_hi == {"customer_name": "Priya"}

def test_parse_payload_drops_non_https_fallback() -> None:
    p = parse_payload(json.dumps({
        "template": "v2_cod", "language": "en", "body_params": {"a": "b"},
        "fallback_image_url": "http://x/y.png",
    }))
    assert p is not None and p.fallback_image_url is None
```

Use the fixtures/mocking style the existing sender and drain tests already use (read them first); the shape above is the requirement. Add one drain test: media error (code 131053) on first send → second send uses `fallback_image_url` as header.

- [ ] **Step 2: Run → FAIL. Step 3: Implement. Step 4: Run → PASS.**
- [ ] **Step 5: Commit** — `git commit -m "feat: support URL button suffix and v2 payload keys in template sends"`

---

### Task 4: Admin switch `templates_v2` + fallback image

**Files:**
- Modify: `app/admin/controls.py` (AdminControls + load/save), admin panel controls form (`app/admin/static/index.html` / its JS, following how `proactive_shipping` is rendered), `app/admin/router.py` controls endpoint if fields are whitelisted there.
- Test: `tests/admin/` controls tests (extend existing).

**Interfaces:**
- `AdminControls.templates_v2: Literal["off", "on"] = "off"`
- `AdminControls.template_fallback_image_url: str = ""` (validated: empty or `https://…`, max 500 chars)

- [ ] **Step 1: Failing tests** — defaults are `"off"` / `""`; saving `"on"` round-trips; a non-https fallback URL is rejected (422 / validation error), mirroring the existing `proactive_shipping` tests.
- [ ] **Step 2–4:** implement, run, PASS.
- [ ] **Step 5: Commit** — `git commit -m "feat: add templates_v2 switch and fallback image setting"`

---

### Task 5: v2 template builders (pure)

**Files:**
- Create: `app/channels/v2_templates.py`
- Test: `tests/test_v2_templates.py`

**Interfaces:**
- Constants: `V2_PREPAID="v2_prepaid"`, `V2_COD="v2_cod"`, `V2_DISPATCHED="v2_dispatched"`, `V2_OUT_FOR_DELIVERY="v2_out_for_delivery"`, `V2_DELIVERED="v2_delivered"`, `V2_DELAYED="v2_delayed"`.
- `@dataclass(frozen=True) class OrderFacts: customer_name: str; order_name: str; is_cod: bool; amount: str; items: tuple[ItemFacts, ...]` and `ItemFacts(title: str, color: str | None, size: str | None, quantity: int)`.
- `product_label(items, lang) -> str` — first item title, plus `" (+N more items)"` / `" (+N और आइटम)"` when N = len(items) − 1 > 0.
- `payment_line(is_cod, amount, lang) -> str`.
- `build_payload(template: str, lang: Lang, params_en: dict[str, str], params_hi: dict[str, str], *, image_url=None, fallback_image_url=None, buttons=(), url_suffix=None) -> dict[str, object]` — the outbox payload: `body_params` = params for `lang`, `body_params_hi` = Hindi params, plus present optional keys. Every value passes `_safe()` (strip, collapse whitespace, empty → "-").
- Per-template functions returning `(params_en, params_hi)`:
  - `new_order_params(facts) ` → keys `customer_name, order_id, product_name, product_color, product_size, total_quantity, order_amount`
  - `dispatched_params(customer_name, order_name, courier)` → `customer_name, order_id, courier_name`
  - `out_for_delivery_params(customer_name, order_name, is_cod, amount)` → `customer_name, order_id, payment_line`
  - `delivered_params(facts)` → `customer_name, order_id, product_name, product_color, product_size, total_quantity`
  - `delayed_params(customer_name, order_name, courier)` → `customer_name, order_id, courier_name`
- `awb_for(tracking_number: str | None, tracking_url: str | None) -> str | None` — tracking_number if set; else last non-empty path segment of tracking_url; else None.

- [ ] **Step 1: Failing tests**

```python
from app.channels.v2_templates import (
    V2_COD, ItemFacts, OrderFacts, awb_for, build_payload, new_order_params,
    out_for_delivery_params, payment_line, product_label,
)

ITEM = ItemFacts(title="Cherry Peplum Set", color="Red", size="XL", quantity=1)


def test_product_label_single_and_multi() -> None:
    two_more = (ITEM, ItemFacts("Dupatta", None, None, 2), ItemFacts("Kurta", "Blue", "M", 1))
    assert product_label((ITEM,), "en") == "Cherry Peplum Set"
    assert product_label(two_more, "en") == "Cherry Peplum Set (+2 more items)"
    assert product_label(two_more, "hi") == "Cherry Peplum Set (+2 और आइटम)"


def test_payment_line_cod_and_prepaid() -> None:
    assert payment_line(True, "1790.00", "en") == "Please keep ₹1,790 cash ready (Cash on Delivery)"
    assert payment_line(True, "1790.00", "hi") == "कृपया ₹1,790 कैश तैयार रखें (कैश ऑन डिलीवरी)"
    assert payment_line(False, "1790.00", "en") == "Already paid, nothing to pay at delivery"
    assert payment_line(False, "1790.00", "hi") == "पेमेंट हो चुका है, डिलीवरी पर कुछ नहीं देना है"


def test_new_order_params_quantity_is_total_and_missing_fields_are_dash() -> None:
    facts = OrderFacts("Priya", "#TAVAS4012", True, "1790.00",
                       (ITEM, ItemFacts("Dupatta", None, None, 2)))
    en, hi = new_order_params(facts)
    assert en == {
        "customer_name": "Priya", "order_id": "#TAVAS4012",
        "product_name": "Cherry Peplum Set (+1 more items)", "product_color": "Red",
        "product_size": "XL", "total_quantity": "3", "order_amount": "1,790",
    }
    assert hi["product_name"] == "Cherry Peplum Set (+1 और आइटम)"


def test_build_payload_shapes_cod() -> None:
    en, hi = new_order_params(OrderFacts("Priya", "#1", True, "999", (ITEM,)))
    payload = build_payload(V2_COD, "hi", en, hi, image_url="https://cdn/x.jpg",
                            fallback_image_url="https://cdn/logo.png",
                            buttons=("order:confirm:gid://shopify/Order/1",))
    assert payload["template"] == "v2_cod" and payload["language"] == "hi"
    assert payload["body_params"] == hi and payload["body_params_hi"] == hi
    assert payload["buttons"] == ["order:confirm:gid://shopify/Order/1"]
    assert payload["image_url"] == "https://cdn/x.jpg"


def test_values_are_single_line_and_never_empty() -> None:
    en, _ = out_for_delivery_params("  Priya \n Shah ", "", True, "500")
    assert en["customer_name"] == "Priya Shah" and en["order_id"] == "-"


def test_awb_for() -> None:
    assert awb_for("ABC123", None) == "ABC123"
    assert awb_for(None, "https://track.example.com/t/XYZ789/") == "XYZ789"
    assert awb_for(None, None) is None
```

Amount formatting: Indian grouping, drop `.00` (`"1790.00"` → `"1,790"`, `"125000.50"` → `"1,25,000.50"`); non-numeric → passed through `_safe`. Add a test for `"125000.50"`.

- [ ] **Step 2–4:** run FAIL → implement → PASS.
- [ ] **Step 5: Commit** — `git commit -m "feat: add v2 template payload builders"`

---

### Task 6: orders/create → `v2_prepaid` / `v2_cod`

**Files:**
- Modify: `app/channels/shopify_webhook.py` (the block building `template_params`, ~lines 552–590); `app/channels/shopify_orders.py` only if `IncomingOrder` lacks data needed for `OrderFacts` (all line items + quantities + total). Prefer building `OrderFacts` from `order_from_webhook_payload(payload)` (already parsed below; move the call up), which carries every line item.
- Test: `tests/test_shopify_webhook.py`

**Behaviour (when `templates_v2 == "on"`; v1 path untouched when off):**
- language = `await c.ingest.get_customer_language(phone) or "en"`.
- Template `V2_COD` iff `incoming.is_cod_by_gateway()` else `V2_PREPAID`.
- Payload via `build_payload(...)`: image = resolved product image (existing `_resolve_product_image`), `fallback_image_url = controls.template_fallback_image_url or None`; COD buttons = `[f"order:confirm:{incoming.gid}"]` only.
- If no product image AND no fallback configured: still enqueue (the drain's media-error path will fail it visibly; log a warning once) — do not silently drop the order message.
- Dedupe key, kind, inline send: unchanged.

- [ ] **Step 1: Failing tests:** (a) switch on + COD order → queued payload template `v2_cod`, language `en`, one button `order:confirm:…`, `body_params` has `total_quantity`/`order_amount`; (b) customer with stored `hi` → language `hi`, Hindi params; (c) prepaid → `v2_prepaid`, no buttons; (d) switch off → exactly today's v1 payload (existing tests keep passing).
- [ ] **Step 2–4:** FAIL → implement → PASS.
- [ ] **Step 5: Commit** — `git commit -m "feat: send v2 order templates on orders/create"`

---

### Task 7: Fulfillment notifications → v2 (dispatched, out for delivery, delayed, delivered)

**Files:**
- Modify: `app/channels/shopify_webhook.py` (`_notify_fulfillment_events`, `_enqueue_and_send_fulfillment_notification`), `app/jobs/proactive_shipping.py` (`_notify`), `app/jobs/delivery_confirm.py` (delivered send)
- Test: `tests/test_shopify_webhook.py`, `tests/test_proactive_shipping_job.py`, `tests/test_delivery_confirm_job.py`

**Interfaces:**
- `_enqueue_and_send_fulfillment_notification` gains an alternative input: `payload: dict[str, object] | None = None`. When given, it is serialized as `payload_json` instead of the v1 `{template, language, body_params}` envelope (keep the v1 parameters for the off path).
- New helper in `shopify_webhook.py`: `async def _v2_language(c, phone) -> Lang` (`get_customer_language` or "en"; a read failure → "en", logged by type).

**Behaviour when `templates_v2 == "on"`:**
- Shipped → `V2_DISPATCHED`, `dispatched_params(name, order.name, fulfillment.tracking_company)`, `url_suffix = awb_for(...)`. If `awb_for` is None, fall back to the v1 `order_shipped` send (a URL button cannot be sent without its parameter).
- Out for delivery (webhook + sweep) → `V2_OUT_FOR_DELIVERY`, `out_for_delivery_params(name, order.name, order.is_cod_by_gateway(), order.total.amount)`, image = `c.shopify.get_product_image_url(first item product_gid, variant_gid)` (best-effort, existing timeout pattern; sweep has no ack budget) with fallback image, `url_suffix` = AWB (same None → v1 fallback rule).
- Delayed (sweep) → `V2_DELAYED`, `delayed_params(...)`, `url_suffix` = AWB.
- Delivered (delivery_confirm sweep) → `V2_DELIVERED`, `delivered_params(facts from order line_items)`, image + fallback.
- Dedupe keys and kinds unchanged (so notify-guard, stale checks and the proactive kill switch keep working).

- [ ] **Step 1: Failing tests** — one per trigger asserting template name, language, params and `url_suffix`/image; one asserting Hindi when the phone's preference is `hi`; one asserting v1 when the switch is off.
- [ ] **Step 2–4:** FAIL → implement → PASS.
- [ ] **Step 5: Commit** — `git commit -m "feat: send v2 fulfillment templates"`

---

### Task 8: COD reminder follows the current language

**Files:** Modify `app/jobs/reminders.py`; test `tests/` reminder tests.

**Behaviour:** when the original payload's template starts with `v2_`, re-read `get_customer_language(phone)`; if it is `hi` and the payload has `body_params_hi`, rewrite `language="hi"` and `body_params=body_params_hi` before enqueueing the reminder copy. v1 payloads unchanged.

- [ ] Steps: failing test (original sent in en, customer now `hi` → reminder payload in hi) → implement → PASS → commit `feat: send COD reminder in the customer's current language`.

---

### Task 9: Typed "cancel" → cancel buttons

**Files:**
- Create: `app/core/cancel_offer.py`; Modify: `app/core/conversation.py` (call it before the agent run, after the existing deterministic pre-steps such as greeting menu / mute checks), `app/core/order_actions.py` (export the eligibility+buttons step of `_handle_cancel_request` as a reusable function), `app/channels/copy.py` (new key `cancel_pick_order`)
- Test: `tests/core/test_cancel_offer.py`, conversation test for routing

**Interfaces:**
- `is_cancel_request(text: str) -> bool` — pure. True when the message has ≤ 8 words and one of them is exactly `cancel`, `कैंसल`, `कैंसिल` or `रद्द` (case-folded, punctuation stripped). "cancelled"/"cancellation" inside a long sentence does not match. Negations still return True (the button step is the safety gate; tapping "No, keep it" is harmless).
- `async def offer_cancel(c, cfg, wa_id: str, lang: str) -> bool` — resolves the sender's orders with the existing `order_resolver` (phone ownership), keeps orders that are not cancelled; then:
  - exactly one COD, undispatched order → send the existing two-phase buttons (`order:cancel:confirm:{gid}` / `order:cancel:abort:{gid}`, copy `cancel_are_you_sure`) — reuse the extracted order_actions function;
  - 2–3 such orders → `send_buttons` with one button per order, id `order:cancel:{gid}`, title `#1234` (≤ 20 chars), body `cancel_pick_order` — the existing dispatch then runs the normal two-phase flow;
  - none eligible → the existing copy: `cancel_not_available_prepaid` if the newest order is prepaid, `cancel_too_late` if dispatched, `not_found` if no orders;
  - returns True when it handled the turn (the agent does not run).
- Applies regardless of `templates_v2` (the old cancel button stays on v1, typed cancel is additive).

- [ ] **Step 1: Failing tests**

```python
import pytest
from app.core.cancel_offer import is_cancel_request

@pytest.mark.parametrize("text", ["cancel", "Cancel please", "cancel my order", "order cancel karna hai",
                                  "कैंसल", "ऑर्डर रद्द करो", "don't cancel"])
def test_cancel_detected(text: str) -> None:
    assert is_cancel_request(text) is True

@pytest.mark.parametrize("text", ["where is my order", "I cancelled my plans so I'm home all day, "
                                  "please deliver today itself if possible thanks"])
def test_cancel_not_detected(text: str) -> None:
    assert is_cancel_request(text) is False
```

Plus `offer_cancel` tests with the in-memory/fake Shopify used by existing order_actions tests: single eligible COD → buttons with the two-phase payloads; prepaid → `cancel_not_available_prepaid`; dispatched → `cancel_too_late`; **no mutation is ever called** (assert the fake's `add_tags`/`cancel_order` were not invoked).

- [ ] **Step 2–4:** FAIL → implement → PASS.
- [ ] **Step 5: Commit** — `git commit -m "feat: typed cancel brings up the confirmation buttons"`

---

### Task 10: Language switch on inbound + Hindi resend + chat language

**Files:**
- Create: `app/core/language_switch.py`; Modify: `app/core/conversation.py`, `app/core/order_actions.py`, `app/channels/copy.py`, `app/jobs/outbox_drain.py` (dedupe family `lang_resend:`)
- Test: `tests/core/test_language_switch.py`, conversation routing test, order_actions language test

**Interfaces:**
- `async def apply_language_switch(c, wa_id: str, text: str) -> Literal["switched_keyword_only", "switched", "none"]`:
  1. `new = detect_language_switch(text)`; None → `"none"`.
  2. `old = await c.ingest.get_customer_language(wa_id) or "en"`; if `new == old` → `"none"` (already in that language; a keyword-only message still gets the ack — return `"switched_keyword_only"` when `is_language_keyword_only(text)`).
  3. `set_customer_language(wa_id, new)`.
  4. If `new == "hi"`: `last = find_last_v2_outbound(wa_id)`; if it exists and its payload has `body_params_hi` and language `en`: enqueue a copy with `language="hi"`, `body_params=body_params_hi`, dedupe key `lang_resend:{trailing gid of last.dedupe_key}` (one Hindi resend per order/fulfillment, ever), kind `lang_resend`. The outbox drain treats `lang_resend:` as a known prefix (add to `_DEDUPE_PREFIXES`, no mapping-status side effect, no stale check). Switching to English never resends.
  5. Return `"switched_keyword_only"` if `is_language_keyword_only(text)` else `"switched"`.
- In `conversation.py`, at the start of a text turn (after kill switch/mute/pause checks, before cancel offer and the agent):
  - `"switched_keyword_only"` → reply `copy_for("language_switched", new_lang)` and end the turn (no agent).
  - `"switched"` / `"none"` → continue.
- Chat language everywhere in the turn: `lang = await c.ingest.get_customer_language(wa_id) or controls.default_language` replaces the direct uses of `controls.default_language` for canned copy in `conversation.py` (greeting menu, error fallback, case acks, intake replies, size-change offer), and the agent context's `language` field gets `"hi"` when the preference is `hi` — then add to the agent system prompt (agents/base.py): when context language is `hi`, reply in simple everyday Hindi in Devanagari, keeping common English words (ऑर्डर, डिलीवरी, कूरियर).
- `order_actions.dispatch_button`: `lang = preference or choose_language(order locale, default)`.
- New copy keys (`copy.py`, en + hi, and the existing hinglish/gu variants fall back to en):
  - `language_switched`: en "Sure! We'll send you all messages in English from now on. 😊" / hi "ठीक है! अब से हम आपको सभी संदेश हिंदी में भेजेंगे। 😊"
  - `cancel_pick_order`: en "Which order would you like to cancel?" / hi "आप कौन सा ऑर्डर कैंसल करना चाहते हैं?"
  - Make sure every key used by Tasks 9–10 has an `hi` entry (`cancel_are_you_sure`, `cancel_yes_title`, `cancel_no_title`, `cancel_kept`, `cancel_not_available_prepaid`, `cancel_too_late`, `not_found`, `order_confirmed`, `error_fallback`); add any missing `hi` text in the same simple-Hindi style. Button titles ≤ 20 chars.

- [ ] **Step 1: Failing tests:** keyword "hindi" from an `en` customer whose last sent v2 row was `v2_dispatched` → preference `hi`, one `lang_resend:` row queued with Hindi params, ack sent, agent not run; second "hindi" → no second resend (dedupe) and ack still sent; "english" → preference `en`, nothing re-sent; Devanagari question → preference `hi`, resend queued, agent runs with context language `hi`; Hinglish → nothing changes; button tap by a `hi` customer → Hindi reply copy.
- [ ] **Step 2–4:** FAIL → implement → PASS.
- [ ] **Step 5: Commit** — `git commit -m "feat: customer Hindi/English switch with Hindi resend of last template"`

---

### Task 11: Verification, docs, rollout prep

- [ ] Run full suite: `ruff check . && ruff format --check . && mypy app && pytest -q` → all green (paste the summary line).
- [ ] Compliance grep on every changed file under `app/` → empty.
- [ ] `code-reviewer` on the changed files; `security-reviewer` (touches outbound sends, button payloads, cancel flow).
- [ ] `doc-updater`: `docs/memory/component_registry.md`, `api_registry.md`, `docs/FR/_pipeline_status.md` (Plan 1 status, Plans 2–4 pending, owner gates below).
- [ ] Commit `docs: register v2 templates and language switch`.

**Owner gates before going live (Main Claude asks; nothing below happens automatically):**
1. Apply the `customer_language` SQL to production.
2. Push the branch / merge (Vercel deploys `main`).
3. Set `template_fallback_image_url` (owner supplies a public https image, e.g. the TAVAS logo).
4. Live check against Meta: run a read-only template-structure check (names, `en` + `hi`, body variables, buttons) and compare with the spec §8a table; fix any mismatch before flipping the switch.
5. (Switch removed 2026-12-16; v2 is always on.) Send one test order to an allowlisted number in `en`, type "hindi", confirm the Hindi resend; then go live.
