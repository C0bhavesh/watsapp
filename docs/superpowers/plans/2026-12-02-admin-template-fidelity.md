# Admin Template Fidelity Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** The admin chat panel shows each "TEMPLATE SENT" bubble exactly as the customer saw it: Meta's real approved body with real values, paragraph breaks, WhatsApp formatting, image header, footer and quick-reply button labels, degrading to today's text when Meta data is unavailable.

**Architecture:** A Meta adapter (`app/channels/whatsapp_templates.py`) fetches approved templates; a small cache service (`app/admin/template_cache.py`) keeps them in `app_config` (6h TTL, hourly miss refresh, stale-on-failure); a pure renderer (`app/admin/template_render.py`) substitutes values safely; `get_conversation_thread` adds additive fields; a plain-script frontend module (`wa_format.js`) tokenizes WhatsApp markup into DOM nodes (never `innerHTML`).

**Tech Stack:** Python 3.12+ (dev machine PATH `python` is 3.14), FastAPI, httpx (`MockTransport` in tests), pytest + pytest-asyncio (auto mode), ruff, mypy strict; plain browser JS (no bundler), Node used only by one optional test.

**Spec:** `docs/superpowers/specs/2026-12-02-admin-template-fidelity-design.md`

## Verified findings (read these before Task 4 and Task 5)

1. **The product photo URL IS already persisted, under the key `image_url`, not `header_image_url`.** `backend/app/channels/shopify_webhook.py` (~lines 508-534) resolves it at *ingest time* (`_resolve_product_image` -> `ShopifyClient.get_product_image_url`, validated https + `*.shopify.com`, max 2048 chars) and writes `template_params["image_url"] = image_url` into `OutboundDraft.payload_json` for `cod_confirmation` / `prepaid_order`. `outbox_drain.parse_payload` reads `data.get("image_url")` (https only) and passes it to `send_template(header_image_url=...)`; the 1-hour reminder and `delivery_retry` replay the same stored payload. The existing test `tests/test_shopify_webhook.py` asserts `params["image_url"] == "https://cdn.shopify.com/s/files/1/kurta.jpg"`. The "no `header_image_url` key in production" observation is therefore explained by naming: the spec's key name does not exist in code. **The spec's Section 3 persistence change is unnecessary.** This plan drops the spec's persistence task: the renderer reads `image_url` (falling back to a `header_image_url` key if one ever appears), and Task 4 adds a regression test pinning that the stored key stays `image_url`. No dedupe key or send behavior changes. Only rows where the Shopify image lookup succeeded carry the key; others (and the admin-resend path, which never sends a header) correctly show the "Product photo" placeholder. The controller should confirm with one read-only query that recent `cod_confirmation` rows carry `image_url` (see Task 6).
2. **CSP blocks the image today.** `AdminSecurityHeadersMiddleware` sends `default-src 'self'; style-src 'self' 'unsafe-inline'; base-uri 'none'; frame-ancestors 'none'` on every `/admin` response and there is no `img-src`, so an `<img src="https://cdn.shopify.com/...">` would be blocked. Task 5 adds `img-src 'self' https://*.shopify.com https://*.shopifycdn.com` and deliberately updates the pinned CSP string in `tests/admin/test_security_headers.py`.
3. The container exposes `get_container().http` (an `httpx.AsyncClient`, `follow_redirects=False`) and `get_container().config` (`ConfigService`: `get_plain`/`set_plain`). WhatsApp creds come from `load_whatsapp_config(config)` (`WhatsAppConfig` has `access_token`, `waba_id`, `api_version`; returns `None` when unconfigured; may raise `VaultError`).
4. `app/admin/template_catalog.py` already defines a dataclass named `TemplateDef` (the resend catalog). To avoid a name clash the new Meta type is named `MetaTemplateDef`.
5. No JS test toolchain exists in the repo (no `package.json`, no jest/vitest). Node 24 is on the dev machine PATH. Chosen approach (least invasive): the tokenizer and DOM builder live in a dependency-free plain script `wa_format.js` that also does `module.exports` when `module` exists; a pytest test runs it with `node` via `subprocess` and `pytest.skip`s when `node` is absent. Static source assertions (the repo's existing style in `tests/admin/test_static_mount.py`) cover `chats.js`/`chats.html`.
6. In tests the in-memory container has no WhatsApp config, so `get_conversation_thread` finds no catalog and every existing thread test keeps passing unchanged (fallback path).

## Global Constraints

- Run from `backend/`; all three must be green before every commit: `python -m pytest -q -p no:warnings`, `python -m ruff check .`, `python -m mypy app`.
- Full type hints; no `print`; no bare `except:`; `logging` only; `async def` for I/O; ruff line length 100; mypy `strict = true`.
- Customer/Shopify-origin values are attacker-typed: render as DOM text nodes only (never `innerHTML` with message content), cap each substituted value at 200 chars, collapse whitespace/newlines inside values, neutralize WhatsApp markup characters (`* _ ~` and backtick) inside values.
- Never log tokens, Authorization headers, message text, template parameter values or phone numbers. Log exception TYPE only. Meta error text goes through the existing `_safe_error` redaction in `app/channels/whatsapp_sender.py`.
- Admin endpoints use the existing `Depends(require_admin)`; no new unauthenticated endpoint. `POST /admin/templates/refresh` is admin-authed and rate limited.
- Image URLs: https only, host must be `*.shopify.com` or `*.shopifycdn.com` (or those apex names), at most 2048 chars; `<img>` uses `referrerpolicy="no-referrer"` and `loading="lazy"`. Validated on the server AND in the browser.
- Additive only: no migration, no schema change (cache lives in `app_config` key `admin:template_catalog`, plain JSON, no secrets), `text` stays populated on every `template_sent` entry, no change to what is sent to customers, no change to dedupe keys.
- Never `git push`. Never apply migrations or `pg_cron` schedules. No Vercel/env/deploy changes. Deploy and production steps are Task 6 and are done by the controller, NOT by implementers.
- Commit trailer on every commit, exactly: `Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>`
- Do not weaken existing assertions. The only deliberately updated existing test is `CSP` in `tests/admin/test_security_headers.py` (Task 5). `chats.js` must keep passing the existing static tests; in particular it must NOT contain the substring `3000` (`test_chats_js_polls_every_ten_seconds`) and must keep the substrings those tests grep for.
- Out of scope: editing templates, previewing unsent templates, languages not sent, pixel-perfect WhatsApp Web, header text variables, changing the send path.

## File Structure

| File | Responsibility |
|---|---|
| `backend/app/channels/whatsapp_templates.py` (create) | Meta adapter: `MetaTemplateDef`, `parse_template`, `fetch_template_catalog`, `TemplateFetchError` |
| `backend/app/admin/template_cache.py` (create) | `app_config` cache: `CatalogSnapshot`, `get_catalog`, `refresh_catalog`, TTL/throttle rules |
| `backend/app/admin/template_render.py` (create) | Pure rendering: `render_template_message`, `RenderedTemplate`, `neutralize_value`, `safe_header_image_url` |
| `backend/app/admin/router.py` (modify) | Thread endpoint adds fields; `POST /admin/templates/refresh`; CSP string |
| `backend/app/admin/static/wa_format.js` (create) | `tokenize`, `renderWhatsAppText`, `isAllowedImageUrl` (plain script + CommonJS export) |
| `backend/app/admin/static/chats.js` (modify) | Bubble rendering: pre-wrap body, header, footer, button pills |
| `backend/app/admin/static/chats.html` (modify) | CSS, `<script src="wa_format.js">` |
| `backend/tests/test_whatsapp_templates.py` (create) | Task 1 tests |
| `backend/tests/admin/test_template_cache.py` (create) | Task 2 tests |
| `backend/tests/admin/test_template_render.py` (create) | Task 3 tests |
| `backend/tests/admin/test_thread_template_fidelity.py` (create) | Task 4 tests |
| `backend/tests/admin/test_wa_format_js.py` (create) | Task 5 tests |
| `backend/tests/admin/test_security_headers.py` (modify) | CSP constant |

---

### Task 1: Meta template adapter

**Files:**
- Create: `backend/app/channels/whatsapp_templates.py`
- Test: `backend/tests/test_whatsapp_templates.py`

**Interfaces:**
- Consumes: `WhatsAppConfig` (`app/channels/whatsapp_config.py`), `_safe_error(resp: httpx.Response, access_token: str) -> str` (`app/channels/whatsapp_sender.py`).
- Produces (used by Tasks 2-4):
  - `class TemplateFetchError(Exception)`
  - `@dataclass(frozen=True) class MetaTemplateDef: name: str; language: str; body: str; header_format: str | None = None; header_text: str | None = None; footer: str | None = None; buttons: tuple[str, ...] = (); named_params: tuple[str, ...] = ()` with `to_dict() -> dict[str, object]` and `@classmethod from_dict(cls, data: Mapping[str, object]) -> MetaTemplateDef | None`
  - `Catalog = dict[str, dict[str, MetaTemplateDef]]` (name -> language -> def)
  - `parse_template(item: Mapping[str, object]) -> MetaTemplateDef | None` (None unless `status == "APPROVED"` and a BODY exists)
  - `async def fetch_template_catalog(http: httpx.AsyncClient, cfg: WhatsAppConfig, timeout: float = 8.0) -> Catalog`

- [ ] **Step 1: Write the failing tests**

Create `backend/tests/test_whatsapp_templates.py`:

```python
import httpx
import pytest

from app.channels.whatsapp_config import WhatsAppConfig
from app.channels.whatsapp_templates import (
    MetaTemplateDef,
    TemplateFetchError,
    fetch_template_catalog,
    parse_template,
)

CFG = WhatsAppConfig(
    access_token="EAAsecrettoken123", app_secret="sec", verify_token="vtok",
    phone_number_id="123", waba_id="456", api_version="v23.0",
)

COD = {
    "name": "cod_confirmation", "language": "en", "status": "APPROVED", "category": "UTILITY",
    "components": [
        {"type": "HEADER", "format": "IMAGE", "example": {"header_handle": ["x"]}},
        {"type": "BODY", "text": "Hi {{customer_name}},\n\n*Confirm* order {{order_id}} \U0001F60A",
         "example": {"body_text_named_params": [
             {"param_name": "customer_name", "example": "A"},
             {"param_name": "order_id", "example": "B"}]}},
        {"type": "FOOTER", "text": "Thetavas"},
        {"type": "BUTTONS", "buttons": [
            {"type": "QUICK_REPLY", "text": "Confirm Order"},
            {"type": "QUICK_REPLY", "text": "Cancel Order"}]},
    ],
}
SHIPPED = {
    "name": "order_shipped", "language": "en", "status": "APPROVED",
    "components": [{"type": "BODY", "text": "Hi {{1}}, order {{2}} shipped via {{3}}. {{4}}"}],
}
PENDING = {"name": "draft_t", "language": "en", "status": "PENDING",
           "components": [{"type": "BODY", "text": "x"}]}


def client_with(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def test_parse_named_template_with_image_header_footer_buttons() -> None:
    d = parse_template(COD)
    assert d is not None
    assert d.name == "cod_confirmation" and d.language == "en"
    assert d.header_format == "IMAGE" and d.header_text is None
    assert d.footer == "Thetavas"
    assert d.buttons == ("Confirm Order", "Cancel Order")
    assert d.named_params == ("customer_name", "order_id")
    assert "\n\n*Confirm*" in d.body


def test_parse_positional_template_has_no_named_params() -> None:
    d = parse_template(SHIPPED)
    assert d is not None
    assert d.named_params == ()
    assert d.header_format is None and d.buttons == () and d.footer is None


def test_parse_text_header_keeps_text() -> None:
    item = {"name": "t", "language": "en", "status": "APPROVED", "components": [
        {"type": "HEADER", "format": "TEXT", "text": "Order update"},
        {"type": "BODY", "text": "b"}]}
    d = parse_template(item)
    assert d is not None and d.header_format == "TEXT" and d.header_text == "Order update"


@pytest.mark.parametrize("item", [
    PENDING,
    {"name": "x", "language": "en", "status": "APPROVED", "components": []},
    {"name": "x", "language": "en", "status": "APPROVED"},
    {"language": "en", "status": "APPROVED", "components": [{"type": "BODY", "text": "b"}]},
])
def test_parse_rejects_unusable_items(item: dict[str, object]) -> None:
    assert parse_template(item) is None


def test_def_round_trips_through_dict() -> None:
    d = parse_template(COD)
    assert d is not None
    assert MetaTemplateDef.from_dict(d.to_dict()) == d
    assert MetaTemplateDef.from_dict({"junk": 1}) is None


async def test_fetch_keeps_only_approved_and_groups_by_language() -> None:
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["auth"] = request.headers["Authorization"]
        seen["fields"] = request.url.params["fields"]
        seen["limit"] = request.url.params["limit"]
        return httpx.Response(200, json={"data": [COD, SHIPPED, PENDING]})

    catalog = await fetch_template_catalog(client_with(handler), CFG)
    assert seen["path"] == "/v23.0/456/message_templates"
    assert seen["auth"] == "Bearer EAAsecrettoken123"
    assert seen["fields"] == "name,language,status,category,components"
    assert seen["limit"] == "100"
    assert set(catalog) == {"cod_confirmation", "order_shipped"}
    assert catalog["order_shipped"]["en"].body.startswith("Hi {{1}}")


async def test_fetch_follows_paging_cursor_not_next_url() -> None:
    calls: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        after = request.url.params.get("after")
        calls.append(after)
        assert request.url.host == "graph.facebook.com"
        if after is None:
            return httpx.Response(200, json={
                "data": [COD],
                "paging": {"cursors": {"after": "CUR1"},
                           "next": "https://graph.facebook.com/x?access_token=LEAK"}})
        return httpx.Response(200, json={"data": [SHIPPED]})

    catalog = await fetch_template_catalog(client_with(handler), CFG)
    assert calls == [None, "CUR1"]
    assert set(catalog) == {"cod_confirmation", "order_shipped"}


async def test_fetch_caps_pages() -> None:
    n = {"calls": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        n["calls"] += 1
        return httpx.Response(200, json={
            "data": [], "paging": {"cursors": {"after": "again"}, "next": "https://x"}})

    await fetch_template_catalog(client_with(handler), CFG)
    assert n["calls"] == 10


async def test_fetch_error_redacts_token() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": {
            "code": 190, "type": "OAuthException",
            "message": "Invalid OAuth access token EAAsecrettoken123 and EAAother999"}})

    with pytest.raises(TemplateFetchError) as exc:
        await fetch_template_catalog(client_with(handler), CFG)
    text = str(exc.value)
    assert "190" in text
    assert "EAAsecrettoken123" not in text and "EAAother999" not in text


async def test_fetch_transport_error_has_type_only() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom https://graph.facebook.com/?access_token=LEAK")

    with pytest.raises(TemplateFetchError) as exc:
        await fetch_template_catalog(client_with(handler), CFG)
    assert "ConnectError" in str(exc.value)
    assert "LEAK" not in str(exc.value)


@pytest.mark.parametrize("payload", [[1, 2], {"data": "nope"}, {"x": 1}])
async def test_fetch_unexpected_shape_raises(payload: object) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=payload)

    with pytest.raises(TemplateFetchError):
        await fetch_template_catalog(client_with(handler), CFG)


async def test_fetch_non_json_raises() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html>")

    with pytest.raises(TemplateFetchError):
        await fetch_template_catalog(client_with(handler), CFG)
```

- [ ] **Step 2: Run to verify it fails**

Run (from `backend/`): `python -m pytest tests/test_whatsapp_templates.py -q -p no:warnings`
Expected: FAIL / collection error, `ModuleNotFoundError: app.channels.whatsapp_templates`.

- [ ] **Step 3: Write the implementation**

Create `backend/app/channels/whatsapp_templates.py`:

```python
"""Meta adapter: read the approved message templates of the WABA (admin display only).

Never used on the send path. The access token travels only in the Authorization header; paging
uses the ``after`` cursor with the ORIGINAL url (Meta's ``paging.next`` url embeds the token in its
query string, so it is deliberately never followed or logged).
"""

import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import httpx

from app.channels.whatsapp_config import WhatsAppConfig
from app.channels.whatsapp_sender import _safe_error

logger = logging.getLogger("app.channels.whatsapp_templates")

_GRAPH = "https://graph.facebook.com"
_FIELDS = "name,language,status,category,components"
_PAGE_LIMIT = 100
_MAX_PAGES = 10
_FETCH_TIMEOUT_SECONDS = 8.0
_HEADER_FORMATS = frozenset({"TEXT", "IMAGE", "VIDEO", "DOCUMENT"})
_NAMED_PARAM_RE = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")


class TemplateFetchError(Exception):
    """Raised when the template list cannot be fetched/parsed. Message is secret-free."""


@dataclass(frozen=True)
class MetaTemplateDef:
    name: str
    language: str
    body: str
    header_format: str | None = None
    header_text: str | None = None
    footer: str | None = None
    buttons: tuple[str, ...] = ()
    named_params: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "name": self.name, "language": self.language, "body": self.body,
            "header_format": self.header_format, "header_text": self.header_text,
            "footer": self.footer, "buttons": list(self.buttons),
            "named_params": list(self.named_params),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> "MetaTemplateDef | None":
        name, language, body = data.get("name"), data.get("language"), data.get("body")
        if not (isinstance(name, str) and isinstance(language, str) and isinstance(body, str)):
            return None
        header_format = data.get("header_format")
        header_text = data.get("header_text")
        footer = data.get("footer")
        buttons = data.get("buttons")
        named = data.get("named_params")
        return cls(
            name=name, language=language, body=body,
            header_format=header_format if isinstance(header_format, str) else None,
            header_text=header_text if isinstance(header_text, str) else None,
            footer=footer if isinstance(footer, str) else None,
            buttons=tuple(b for b in buttons if isinstance(b, str))
            if isinstance(buttons, list) else (),
            named_params=tuple(n for n in named if isinstance(n, str))
            if isinstance(named, list) else (),
        )


Catalog = dict[str, dict[str, MetaTemplateDef]]


def parse_template(item: Mapping[str, object]) -> MetaTemplateDef | None:
    if item.get("status") != "APPROVED":
        return None
    name, language = item.get("name"), item.get("language")
    components = item.get("components")
    if not (isinstance(name, str) and isinstance(language, str) and isinstance(components, list)):
        return None
    body: str | None = None
    header_format: str | None = None
    header_text: str | None = None
    footer: str | None = None
    buttons: list[str] = []
    for comp in components:
        if not isinstance(comp, dict):
            continue
        ctype, text = comp.get("type"), comp.get("text")
        if ctype == "BODY" and isinstance(text, str):
            body = text
        elif ctype == "HEADER":
            fmt = comp.get("format")
            if isinstance(fmt, str) and fmt in _HEADER_FORMATS:
                header_format = fmt
                if fmt == "TEXT" and isinstance(text, str):
                    header_text = text
        elif ctype == "FOOTER" and isinstance(text, str):
            footer = text
        elif ctype == "BUTTONS":
            raw = comp.get("buttons")
            for button in raw if isinstance(raw, list) else []:
                if isinstance(button, dict) and isinstance(button.get("text"), str):
                    buttons.append(button["text"])
    if body is None:
        return None
    # Named placeholders in order of first appearance ({{1}} style never matches: digit first).
    named = tuple(dict.fromkeys(_NAMED_PARAM_RE.findall(body)))
    return MetaTemplateDef(
        name=name, language=language, body=body, header_format=header_format,
        header_text=header_text, footer=footer, buttons=tuple(buttons), named_params=named,
    )


def _next_cursor(data: Mapping[str, Any]) -> str | None:
    paging = data.get("paging")
    if not isinstance(paging, dict) or not isinstance(paging.get("next"), str):
        return None
    cursors = paging.get("cursors")
    after = cursors.get("after") if isinstance(cursors, dict) else None
    return after if isinstance(after, str) and after else None


async def fetch_template_catalog(
    http: httpx.AsyncClient, cfg: WhatsAppConfig, timeout: float = _FETCH_TIMEOUT_SECONDS
) -> Catalog:
    url = f"{_GRAPH}/{cfg.api_version}/{cfg.waba_id}/message_templates"
    params: dict[str, str | int] = {"fields": _FIELDS, "limit": _PAGE_LIMIT}
    headers = {"Authorization": f"Bearer {cfg.access_token}"}
    catalog: Catalog = {}
    for _ in range(_MAX_PAGES):
        try:
            resp = await http.get(url, params=params, headers=headers, timeout=timeout)
        except httpx.HTTPError as exc:
            raise TemplateFetchError(f"transport error: {type(exc).__name__}") from None
        if resp.status_code >= 400:
            raise TemplateFetchError(
                f"meta error status={resp.status_code}; {_safe_error(resp, cfg.access_token)}"
            )
        try:
            data = resp.json()
        except ValueError:
            raise TemplateFetchError("non-JSON response") from None
        items = data.get("data") if isinstance(data, dict) else None
        if not isinstance(items, list):
            raise TemplateFetchError("unexpected response shape")
        for item in items:
            parsed = parse_template(item) if isinstance(item, dict) else None
            if parsed is not None:
                catalog.setdefault(parsed.name, {})[parsed.language] = parsed
        after = _next_cursor(data)
        if after is None:
            break
        params = {**params, "after": after}
    return catalog
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `python -m pytest tests/test_whatsapp_templates.py -q -p no:warnings`
Expected: PASS (all). If `test_fetch_error_redacts_token` fails on `EAAother999`, confirm `_safe_error` regex `EAA[A-Za-z0-9]+` is applied (it is).

- [ ] **Step 5: Gates and commit**

Run: `python -m pytest -q -p no:warnings; python -m ruff check .; python -m mypy app` (all green). Secret grep on the new file (from repo root): `grep -nE "sk-[A-Za-z0-9]{20,}|AIza[0-9A-Za-z_-]{30,}|shpat_[A-Za-z0-9]{16,}|EAA[A-Za-z0-9]{40,}|api[_-]?key\s*=\s*['\"][^'\"]+" backend/app/channels/whatsapp_templates.py` must be empty.

```bash
git add backend/app/channels/whatsapp_templates.py backend/tests/test_whatsapp_templates.py
git commit -m "feat(admin): fetch approved Meta templates for chat fidelity" -m "Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

---

### Task 2: Catalog cache service

**Files:**
- Create: `backend/app/admin/template_cache.py`
- Test: `backend/tests/admin/test_template_cache.py`

**Interfaces:**
- Consumes: `Catalog`, `MetaTemplateDef`, `TemplateFetchError`, `fetch_template_catalog` (Task 1); `ConfigService.get_plain/set_plain`; `load_whatsapp_config`; `VaultError` (`app/config/crypto.py`).
- Produces (Tasks 4):
  - `CATALOG_KEY = "admin:template_catalog"`, `CATALOG_TTL = timedelta(hours=6)`, `MISS_REFRESH_INTERVAL = timedelta(hours=1)`, `ATTEMPT_RETRY_INTERVAL = timedelta(minutes=5)`
  - `class WhatsAppNotConfigured(TemplateFetchError)`
  - `@dataclass(frozen=True) class CatalogSnapshot: templates: Catalog; fetched_at: datetime | None = None; last_attempt_at: datetime | None = None` with `to_json() -> str` and `@classmethod from_json(cls, raw: str | None) -> CatalogSnapshot` (corrupt/None -> empty snapshot)
  - `async def refresh_catalog(config: ConfigService, http: httpx.AsyncClient, *, now: datetime | None = None) -> CatalogSnapshot` (raises `WhatsAppNotConfigured`, `TemplateFetchError`, `VaultError`)
  - `async def get_catalog(config: ConfigService, http: httpx.AsyncClient, wanted: Collection[str], *, now: datetime | None = None) -> Catalog` (never raises for fetch/vault problems; returns stale cache on failure)
  - `def catalog_size(templates: Catalog) -> int` (number of name/language definitions)

Refresh rules (`_needs_refresh`): never inside `ATTEMPT_RETRY_INTERVAL` of the last attempt (bounds Graph calls when Meta is down); otherwise refresh if never fetched, or `now - fetched_at >= CATALOG_TTL`, or any wanted name is missing and `now - fetched_at >= MISS_REFRESH_INTERVAL`.

The fetch function is looked up on the module at call time (`fetch_template_catalog` global) so tests can `monkeypatch.setattr("app.admin.template_cache.fetch_template_catalog", fake)`.

- [ ] **Step 1: Write the failing tests**

Create `backend/tests/admin/test_template_cache.py`:

```python
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from app.admin import template_cache as tc
from app.channels.whatsapp_templates import MetaTemplateDef, TemplateFetchError
from app.config.crypto import SecretVault
from app.config.service import ConfigService
from app.store.memory import InMemoryConfigRepo

NOW = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)
HTTP = httpx.AsyncClient()


def _def(name: str = "order_shipped") -> MetaTemplateDef:
    return MetaTemplateDef(name=name, language="en", body="Hi {{1}}")


@pytest.fixture
def config(master_key: str) -> ConfigService:
    return ConfigService(InMemoryConfigRepo(), SecretVault(master_key))


async def _configure_whatsapp(config: ConfigService) -> None:
    for k in ("access_token", "app_secret", "verify_token"):
        await config.set_secret(f"whatsapp:{k}", "v")
    for k, v in (("phone_number_id", "1"), ("waba_id", "2"), ("api_version", "v23.0")):
        await config.set_plain(f"whatsapp:{k}", v)


class Fetcher:
    def __init__(self, result: object) -> None:
        self.result = result
        self.calls = 0

    async def __call__(self, http: httpx.AsyncClient, cfg: object) -> object:
        self.calls += 1
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


async def _seed(config: ConfigService, fetched_ago: timedelta, attempt_ago: timedelta | None = None,
                names: tuple[str, ...] = ("order_shipped",)) -> None:
    snap = tc.CatalogSnapshot(
        templates={n: {"en": _def(n)} for n in names},
        fetched_at=NOW - fetched_ago,
        last_attempt_at=None if attempt_ago is None else NOW - attempt_ago,
    )
    await config.set_plain(tc.CATALOG_KEY, snap.to_json())


def test_snapshot_round_trip_and_corrupt_input() -> None:
    snap = tc.CatalogSnapshot(templates={"a": {"en": _def("a")}}, fetched_at=NOW)
    assert tc.CatalogSnapshot.from_json(snap.to_json()) == snap
    for raw in (None, "", "not json", "[]", '{"templates": 5}'):
        empty = tc.CatalogSnapshot.from_json(raw)
        assert empty.templates == {} and empty.fetched_at is None


async def test_first_call_fetches_and_stores(config: ConfigService, monkeypatch) -> None:
    await _configure_whatsapp(config)
    fetch = Fetcher({"order_shipped": {"en": _def()}})
    monkeypatch.setattr(tc, "fetch_template_catalog", fetch)
    cat = await tc.get_catalog(config, HTTP, {"order_shipped"}, now=NOW)
    assert "order_shipped" in cat and fetch.calls == 1
    stored = tc.CatalogSnapshot.from_json(await config.get_plain(tc.CATALOG_KEY))
    assert stored.fetched_at == NOW


async def test_fresh_cache_is_served_without_fetch(config: ConfigService, monkeypatch) -> None:
    await _configure_whatsapp(config)
    await _seed(config, fetched_ago=timedelta(hours=1))
    fetch = Fetcher({})
    monkeypatch.setattr(tc, "fetch_template_catalog", fetch)
    cat = await tc.get_catalog(config, HTTP, {"order_shipped"}, now=NOW)
    assert "order_shipped" in cat and fetch.calls == 0


async def test_ttl_expiry_refreshes(config: ConfigService, monkeypatch) -> None:
    await _configure_whatsapp(config)
    await _seed(config, fetched_ago=timedelta(hours=7))
    fetch = Fetcher({"fresh": {"en": _def("fresh")}})
    monkeypatch.setattr(tc, "fetch_template_catalog", fetch)
    cat = await tc.get_catalog(config, HTTP, {"order_shipped"}, now=NOW)
    assert set(cat) == {"fresh"} and fetch.calls == 1


async def test_miss_refreshes_at_most_hourly(config: ConfigService, monkeypatch) -> None:
    await _configure_whatsapp(config)
    fetch = Fetcher({"order_shipped": {"en": _def()}})
    monkeypatch.setattr(tc, "fetch_template_catalog", fetch)
    await _seed(config, fetched_ago=timedelta(minutes=30))
    await tc.get_catalog(config, HTTP, {"retired_one"}, now=NOW)
    assert fetch.calls == 0  # missed, but fetched < 1h ago
    await _seed(config, fetched_ago=timedelta(minutes=61))
    await tc.get_catalog(config, HTTP, {"retired_one"}, now=NOW)
    assert fetch.calls == 1


async def test_failure_serves_stale_and_throttles_retries(
    config: ConfigService, monkeypatch
) -> None:
    await _configure_whatsapp(config)
    await _seed(config, fetched_ago=timedelta(hours=9))
    fetch = Fetcher(TemplateFetchError("meta error status=500"))
    monkeypatch.setattr(tc, "fetch_template_catalog", fetch)
    cat = await tc.get_catalog(config, HTTP, {"order_shipped"}, now=NOW)
    assert "order_shipped" in cat and fetch.calls == 1  # stale served
    again = await tc.get_catalog(config, HTTP, {"order_shipped"}, now=NOW + timedelta(minutes=1))
    assert "order_shipped" in again and fetch.calls == 1  # inside 5 min retry window
    await tc.get_catalog(config, HTTP, {"order_shipped"}, now=NOW + timedelta(minutes=6))
    assert fetch.calls == 2


async def test_not_configured_returns_empty_and_writes_nothing(
    config: ConfigService, monkeypatch
) -> None:
    fetch = Fetcher({})
    monkeypatch.setattr(tc, "fetch_template_catalog", fetch)
    assert await tc.get_catalog(config, HTTP, {"x"}, now=NOW) == {}
    assert fetch.calls == 0
    assert await config.get_plain(tc.CATALOG_KEY) is None


async def test_refresh_raises_when_not_configured(config: ConfigService) -> None:
    with pytest.raises(tc.WhatsAppNotConfigured):
        await tc.refresh_catalog(config, HTTP, now=NOW)


async def test_refresh_forces_fetch_even_when_fresh(config: ConfigService, monkeypatch) -> None:
    await _configure_whatsapp(config)
    await _seed(config, fetched_ago=timedelta(minutes=1), attempt_ago=timedelta(seconds=5))
    fetch = Fetcher({"a": {"en": _def("a"), "hi": _def("a")}})
    monkeypatch.setattr(tc, "fetch_template_catalog", fetch)
    snap = await tc.refresh_catalog(config, HTTP, now=NOW)
    assert fetch.calls == 1 and tc.catalog_size(snap.templates) == 2
```

- [ ] **Step 2: Run to verify it fails**

Run: `python -m pytest tests/admin/test_template_cache.py -q -p no:warnings`
Expected: collection error `ImportError: cannot import name 'template_cache'`.

- [ ] **Step 3: Write the implementation**

Create `backend/app/admin/template_cache.py`:

```python
"""app_config-backed cache of Meta's approved templates (admin display only, no secrets)."""

import json
import logging
from collections.abc import Collection
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta

import httpx

from app.channels.whatsapp_config import load_whatsapp_config
from app.channels.whatsapp_templates import (
    Catalog,
    MetaTemplateDef,
    TemplateFetchError,
    fetch_template_catalog,
)
from app.config.crypto import VaultError
from app.config.service import ConfigService

logger = logging.getLogger("app.admin.template_cache")

CATALOG_KEY = "admin:template_catalog"
CATALOG_TTL = timedelta(hours=6)
MISS_REFRESH_INTERVAL = timedelta(hours=1)
ATTEMPT_RETRY_INTERVAL = timedelta(minutes=5)


class WhatsAppNotConfigured(TemplateFetchError):
    """WhatsApp credentials are not set, so there is nothing to fetch."""


def catalog_size(templates: Catalog) -> int:
    return sum(len(by_lang) for by_lang in templates.values())


def _parse_dt(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


@dataclass(frozen=True)
class CatalogSnapshot:
    templates: Catalog
    fetched_at: datetime | None = None
    last_attempt_at: datetime | None = None

    def to_json(self) -> str:
        return json.dumps({
            "fetched_at": self.fetched_at.isoformat() if self.fetched_at else None,
            "last_attempt_at": self.last_attempt_at.isoformat() if self.last_attempt_at else None,
            "templates": {
                name: {lang: d.to_dict() for lang, d in by_lang.items()}
                for name, by_lang in self.templates.items()
            },
        })

    @classmethod
    def from_json(cls, raw: str | None) -> "CatalogSnapshot":
        if not raw:
            return cls(templates={})
        try:
            data = json.loads(raw)
        except ValueError:
            return cls(templates={})
        if not isinstance(data, dict):
            return cls(templates={})
        templates: Catalog = {}
        raw_templates = data.get("templates")
        if isinstance(raw_templates, dict):
            for name, by_lang in raw_templates.items():
                if not (isinstance(name, str) and isinstance(by_lang, dict)):
                    continue
                for lang, item in by_lang.items():
                    parsed = MetaTemplateDef.from_dict(item) if isinstance(item, dict) else None
                    if isinstance(lang, str) and parsed is not None:
                        templates.setdefault(name, {})[lang] = parsed
        return cls(
            templates=templates,
            fetched_at=_parse_dt(data.get("fetched_at")),
            last_attempt_at=_parse_dt(data.get("last_attempt_at")),
        )


async def refresh_catalog(
    config: ConfigService, http: httpx.AsyncClient, *, now: datetime | None = None
) -> CatalogSnapshot:
    """Fetch from Meta and store. Raises WhatsAppNotConfigured / TemplateFetchError / VaultError."""
    moment = now or datetime.now(UTC)
    cfg = await load_whatsapp_config(config)
    if cfg is None:
        raise WhatsAppNotConfigured("whatsapp not configured")
    templates = await fetch_template_catalog(http, cfg)
    snap = CatalogSnapshot(templates=templates, fetched_at=moment, last_attempt_at=moment)
    await config.set_plain(CATALOG_KEY, snap.to_json())
    return snap


def _needs_refresh(snap: CatalogSnapshot, wanted: Collection[str], now: datetime) -> bool:
    if snap.last_attempt_at is not None and now - snap.last_attempt_at < ATTEMPT_RETRY_INTERVAL:
        return False
    if snap.fetched_at is None:
        return True
    age = now - snap.fetched_at
    if age >= CATALOG_TTL:
        return True
    missing = any(name not in snap.templates for name in wanted)
    return missing and age >= MISS_REFRESH_INTERVAL


async def get_catalog(
    config: ConfigService,
    http: httpx.AsyncClient,
    wanted: Collection[str],
    *,
    now: datetime | None = None,
) -> Catalog:
    """Cached catalog, refreshing per the TTL/miss rules. Fetch/vault problems never propagate:
    the stale cache (possibly empty) is returned and only the exception TYPE is logged."""
    moment = now or datetime.now(UTC)
    snap = CatalogSnapshot.from_json(await config.get_plain(CATALOG_KEY))
    if not _needs_refresh(snap, wanted, moment):
        return snap.templates
    try:
        return (await refresh_catalog(config, http, now=moment)).templates
    except WhatsAppNotConfigured:
        return snap.templates
    except (TemplateFetchError, VaultError) as exc:
        logger.warning("template catalog refresh failed: type=%s", type(exc).__name__)
        await config.set_plain(CATALOG_KEY, replace(snap, last_attempt_at=moment).to_json())
        return snap.templates
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `python -m pytest tests/admin/test_template_cache.py -q -p no:warnings`
Expected: PASS. (`master_key` fixture comes from `tests/conftest.py`.)

- [ ] **Step 5: Gates and commit**

Run the three gates (green), then:

```bash
git add backend/app/admin/template_cache.py backend/tests/admin/test_template_cache.py
git commit -m "feat(admin): app_config cache for the Meta template catalog" -m "Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

---

### Task 3: Pure template renderer

**Files:**
- Create: `backend/app/admin/template_render.py`
- Test: `backend/tests/admin/test_template_render.py`

**Interfaces:**
- Consumes: `Catalog`, `MetaTemplateDef` (Task 1).
- Produces (Task 4):
  - `neutralize_value(value: object) -> str`
  - `safe_header_image_url(value: object) -> str | None`
  - `lookup_template(catalog: Catalog, name: str, language: object) -> MetaTemplateDef | None` (exact language, else same primary subtag, e.g. `en` matches `en_US`)
  - `@dataclass(frozen=True) class RenderedTemplate: text: str; header_format: str | None; header_text: str | None; header_image_url: str | None; footer: str | None; buttons: tuple[str, ...]` with `entry_fields() -> dict[str, object]` returning `{"header": {"format","text","image_url"} | None, "footer": str | None, "buttons": list[str]}`
  - `render_template_message(catalog: Catalog, payload_json: str) -> RenderedTemplate | None` (never raises; `None` for unknown template, malformed JSON, non-dict payload, odd param shapes)
- Neutralization contract (Task 5's tokenizer relies on it): each of `* _ ~ ` and backtick inside a VALUE is preceded by U+200B (zero-width space); the JS tokenizer never lets a marker adjacent to U+200B open or close formatting. Substitution is single-pass, so a value containing `{{2}}` is never re-substituted.

- [ ] **Step 1: Write the failing tests**

Create `backend/tests/admin/test_template_render.py`:

```python
import json

from app.admin.template_render import (
    neutralize_value,
    render_template_message,
    safe_header_image_url,
)
from app.channels.whatsapp_templates import MetaTemplateDef

ZW = "​"
SHIPPED = MetaTemplateDef(
    name="order_shipped", language="en",
    body="Hi {{1}},\n\nOrder *{{2}}* shipped via {{3}}. Track: {{4}}",
)
COD = MetaTemplateDef(
    name="cod_confirmation", language="en",
    body="Hi {{customer_name}}, confirm {{order_id}}", header_format="IMAGE",
    footer="Thetavas", buttons=("Confirm Order", "Cancel Order"),
    named_params=("customer_name", "order_id"),
)
CATALOG = {"order_shipped": {"en": SHIPPED}, "cod_confirmation": {"en": COD}}


def _payload(**kw: object) -> str:
    return json.dumps(kw)


def test_positional_substitution_keeps_paragraphs_and_markers() -> None:
    r = render_template_message(CATALOG, _payload(
        template="order_shipped", language="en", body_params=["Asha", "tavas9", "Delhivery", "u"]))
    assert r is not None
    assert r.text == "Hi Asha,\n\nOrder *tavas9* shipped via Delhivery. Track: u"
    assert r.header_format is None and r.buttons == ()
    assert r.entry_fields() == {"header": None, "footer": None, "buttons": []}


def test_named_substitution_header_footer_buttons() -> None:
    r = render_template_message(CATALOG, _payload(
        template="cod_confirmation", language="en",
        body_params={"customer_name": "Asha", "order_id": "tavas9"},
        image_url="https://cdn.shopify.com/s/files/1/x.jpg"))
    assert r is not None
    assert r.text == "Hi Asha, confirm tavas9"
    assert r.entry_fields() == {
        "header": {"format": "IMAGE", "text": None,
                   "image_url": "https://cdn.shopify.com/s/files/1/x.jpg"},
        "footer": "Thetavas", "buttons": ["Confirm Order", "Cancel Order"],
    }


def test_image_header_without_usable_url_gives_placeholder_shape() -> None:
    for url in (None, "http://cdn.shopify.com/x.jpg", "https://evil.example/x.jpg"):
        extra = {} if url is None else {"image_url": url}
        r = render_template_message(CATALOG, _payload(
            template="cod_confirmation", language="en",
            body_params={"customer_name": "A", "order_id": "B"}, **extra))
        assert r is not None
        assert r.entry_fields()["header"] == {"format": "IMAGE", "text": None, "image_url": None}


def test_header_image_url_key_fallback() -> None:
    r = render_template_message(CATALOG, _payload(
        template="cod_confirmation", language="en",
        body_params={"customer_name": "A", "order_id": "B"},
        header_image_url="https://cdn.shopify.com/a.jpg"))
    assert r is not None and r.header_image_url == "https://cdn.shopify.com/a.jpg"


def test_missing_and_extra_params_degrade_without_raising() -> None:
    r = render_template_message(CATALOG, _payload(
        template="order_shipped", language="en", body_params=["Asha"]))
    assert r is not None and r.text.startswith("Hi Asha,") and "{{2}}" in r.text
    r2 = render_template_message(CATALOG, _payload(
        template="order_shipped", language="en", body_params=["a", "b", "c", "d", "e", "f"]))
    assert r2 is not None and "Track: d" in r2.text


def test_unknown_template_malformed_and_odd_shapes_return_none() -> None:
    assert render_template_message(CATALOG, _payload(template="gone", language="en",
                                                     body_params=["a"])) is None
    assert render_template_message(CATALOG, "not json") is None
    assert render_template_message(CATALOG, "null") is None
    assert render_template_message(CATALOG, "[]") is None
    assert render_template_message(CATALOG, _payload(language="en")) is None
    assert render_template_message(CATALOG, _payload(
        template="order_shipped", language="en", body_params="oops")) is None
    assert render_template_message({}, _payload(template="order_shipped", language="en")) is None


def test_language_primary_subtag_match() -> None:
    cat = {"order_shipped": {"en_US": SHIPPED}}
    r = render_template_message(cat, _payload(template="order_shipped", language="en",
                                              body_params=["a", "b", "c", "d"]))
    assert r is not None


def test_hostile_values_stay_inert() -> None:
    r = render_template_message(CATALOG, _payload(
        template="order_shipped", language="en",
        body_params=["<script>alert(1)</script>", "*x*\n\n_y_", "~z~ `c`", "{{2}}" * 100]))
    assert r is not None
    # newlines inside values collapsed; markers neutralized; placeholders not re-substituted
    assert "*x*" not in r.text and "_y_" not in r.text and "~z~" not in r.text
    assert f"{ZW}*x{ZW}*" in r.text
    assert "Hi <script>alert(1)</script>," in r.text  # kept as text; frontend uses text nodes
    assert r.text.count("{{2}}") == 100 and "tavas" not in r.text
    assert "\n\n_" not in r.text


def test_value_length_cap_and_control_chars() -> None:
    out = neutralize_value("a" * 500)
    assert len(out) == 200
    assert neutralize_value("x\x00y\r\n\tz") == "xy z"
    assert neutralize_value(12345) == "12345"
    assert neutralize_value("a_b") == f"a{ZW}_b"


def test_safe_header_image_url_allowlist() -> None:
    ok = [
        "https://cdn.shopify.com/s/files/1/x.jpg",
        "https://shop.shopify.com/a.png",
        "https://cdn.shopifycdn.com/a.png",
    ]
    bad = [
        "http://cdn.shopify.com/x.jpg", "https://cdn.shopify.com.evil.com/x.jpg",
        "https://evil-shopify.com/x.jpg", "https://cdn.shopify.com@evil.com/x.jpg",
        "javascript:alert(1)", "", None, 5, "https://cdn.shopify.com/" + "a" * 2100,
    ]
    for url in ok:
        assert safe_header_image_url(url) == url
    for url in bad:
        assert safe_header_image_url(url) is None
```

- [ ] **Step 2: Run to verify it fails**

Run: `python -m pytest tests/admin/test_template_render.py -q -p no:warnings`
Expected: collection error, `ModuleNotFoundError: app.admin.template_render`.

- [ ] **Step 3: Write the implementation**

Create `backend/app/admin/template_render.py`:

```python
"""Pure rendering of a sent template into what the customer saw (admin display only).

Values come from Shopify/customer data (attacker-typed): they are capped, whitespace-collapsed and
have WhatsApp markup characters neutralized with a preceding zero-width space. The frontend renders
the result as DOM text nodes only.
"""

import json
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

from app.channels.whatsapp_templates import Catalog, MetaTemplateDef

VALUE_MAX = 200
_MAX_PARAMS = 30
_IMAGE_URL_MAX = 2048
_IMAGE_HOST_SUFFIXES = (".shopify.com", ".shopifycdn.com")
_IMAGE_HOST_APEXES = ("shopify.com", "shopifycdn.com")
_MARKERS = frozenset("*_~`")
_ZWSP = "​"
_CTRL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
_WS_RE = re.compile(r"\s+")
_PLACEHOLDER_RE = re.compile(r"\{\{\s*([A-Za-z0-9_]+)\s*\}\}")


def neutralize_value(value: object) -> str:
    text = _CTRL_RE.sub("", str(value))
    text = _WS_RE.sub(" ", text).strip()[:VALUE_MAX]
    return "".join(_ZWSP + ch if ch in _MARKERS else ch for ch in text)


def safe_header_image_url(value: object) -> str | None:
    if not isinstance(value, str) or not value or len(value) > _IMAGE_URL_MAX:
        return None
    parts = urlsplit(value)
    host = parts.hostname
    if parts.scheme != "https" or host is None:
        return None
    if host in _IMAGE_HOST_APEXES or host.endswith(_IMAGE_HOST_SUFFIXES):
        return value
    return None


def lookup_template(catalog: Catalog, name: str, language: object) -> MetaTemplateDef | None:
    by_lang = catalog.get(name)
    if not by_lang or not isinstance(language, str):
        return None
    if language in by_lang:
        return by_lang[language]
    primary = language.split("_")[0].lower()
    for code, definition in by_lang.items():
        if code.split("_")[0].lower() == primary:
            return definition
    return None


@dataclass(frozen=True)
class RenderedTemplate:
    text: str
    header_format: str | None
    header_text: str | None
    header_image_url: str | None
    footer: str | None
    buttons: tuple[str, ...]

    def entry_fields(self) -> dict[str, object]:
        header: dict[str, object] | None = None
        if self.header_format is not None:
            header = {
                "format": self.header_format,
                "text": self.header_text,
                "image_url": self.header_image_url,
            }
        return {"header": header, "footer": self.footer, "buttons": list(self.buttons)}


def _collect_params(raw: object) -> dict[str, str] | None:
    if raw is None:
        return {}
    if isinstance(raw, dict):
        return {str(k): neutralize_value(v) for k, v in list(raw.items())[:_MAX_PARAMS]}
    if isinstance(raw, list):
        return {str(i): neutralize_value(v) for i, v in enumerate(raw[:_MAX_PARAMS], start=1)}
    return None


def render_template_message(catalog: Catalog, payload_json: str) -> RenderedTemplate | None:
    try:
        data = json.loads(payload_json)
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    name = data.get("template")
    if not isinstance(name, str):
        return None
    definition = lookup_template(catalog, name, data.get("language"))
    if definition is None:
        return None
    params = _collect_params(data.get("body_params"))
    if params is None:
        return None
    text = _PLACEHOLDER_RE.sub(lambda m: params.get(m.group(1), m.group(0)), definition.body)
    image_url: str | None = None
    if definition.header_format == "IMAGE":
        image_url = safe_header_image_url(data.get("image_url") or data.get("header_image_url"))
    return RenderedTemplate(
        text=text,
        header_format=definition.header_format,
        header_text=definition.header_text,
        header_image_url=image_url,
        footer=definition.footer,
        buttons=definition.buttons,
    )
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `python -m pytest tests/admin/test_template_render.py -q -p no:warnings`
Expected: PASS. Note `test_hostile_values_stay_inert`: the 4th value is `"{{2}}"*100`, capped to 200 chars = 40 repeats; if the count assertion fails, change both the multiplier and the expected count to `40` consistently (the cap is the intended behavior: `"{{2}}" * 100` is 500 chars, cap 200 gives 40 occurrences). Use `r.text.count("{{2}}") == 40` and keep `"tavas" not in r.text`.

- [ ] **Step 5: Gates and commit**

Run the three gates (green), then:

```bash
git add backend/app/admin/template_render.py backend/tests/admin/test_template_render.py
git commit -m "feat(admin): pure renderer for sent templates" -m "Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

---

### Task 4: Wire the thread endpoint, refresh endpoint, pin the stored image key

**Files:**
- Modify: `backend/app/admin/router.py` (imports ~lines 13-40; the template_sent loop in `get_conversation_thread` ~lines 986-994; new route near `list_conversations` ~line 719)
- Test: `backend/tests/admin/test_thread_template_fidelity.py`

**Interfaces:**
- Consumes: `get_catalog`, `refresh_catalog`, `catalog_size`, `WhatsAppNotConfigured`, `CATALOG_KEY`, `CatalogSnapshot` (Task 2); `render_template_message` (Task 3); `TemplateFetchError`; `VaultError`; existing `require_admin`, `limiter`, `_audit`, `get_container`.
- Produces: `template_sent` thread entries gain optional keys `header` (`{"format","text","image_url"}` or `null`), `footer` (`str|null`), `buttons` (`list[str]`) ONLY when rendering succeeded; `text` becomes the rendered body in that case, else is unchanged. New route `POST /admin/templates/refresh` -> `200 {"ok": true, "templates": <int>}`, `409 {"ok": false, "error": "whatsapp not configured"}`, `502 {"ok": false, "error": "template fetch failed"}`, `401` unauthenticated. Task 5 reads those entry keys.

- [ ] **Step 1: Write the failing tests**

Create `backend/tests/admin/test_thread_template_fidelity.py`:

```python
import asyncio
import json
from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient

from app.admin import template_cache as tc
from app.channels.whatsapp_templates import MetaTemplateDef, TemplateFetchError
from app.deps import get_container
from tests.admin.test_views import _seed_outbound_at, _thread_id_for, login
from tests.admin.test_whatsapp_creds import FULL

PHONE = "+919876500090"
COD = MetaTemplateDef(
    name="cod_confirmation", language="en",
    body="Hi {{customer_name}},\n\nConfirm *{{order_id}}*", header_format="IMAGE",
    footer="Thetavas", buttons=("Confirm Order", "Cancel Order"),
    named_params=("customer_name", "order_id"),
)


def _seed_catalog(fetched_ago: timedelta = timedelta(minutes=5)) -> None:
    snap = tc.CatalogSnapshot(
        templates={"cod_confirmation": {"en": COD}},
        fetched_at=datetime.now(UTC) - fetched_ago,
    )
    asyncio.run(get_container().config.set_plain(tc.CATALOG_KEY, snap.to_json()))


def _cod_payload(**extra: object) -> str:
    return json.dumps({
        "template": "cod_confirmation", "language": "en",
        "body_params": {"customer_name": "Suman", "order_id": "tavas7"},
        "buttons": ["order:confirm:g", "order:cancel:g"], **extra,
    })


def _entry(client: TestClient) -> dict[str, object]:
    thread_id = _thread_id_for(client, PHONE)
    resp = client.get(f"/admin/conversations/{thread_id}")
    assert resp.status_code == 200
    return next(e for e in resp.json()["entries"] if e["type"] == "template_sent")


def test_entry_carries_rendered_fields_when_catalog_known(client: TestClient) -> None:
    login(client)
    _seed_catalog()
    _seed_outbound_at(PHONE, "gid://shopify/Order/fid1",
                      _cod_payload(image_url="https://cdn.shopify.com/s/files/1/a.jpg"))
    e = _entry(client)
    assert e["text"] == "Hi Suman,\n\nConfirm *tavas7*"
    assert e["header"] == {"format": "IMAGE", "text": None,
                           "image_url": "https://cdn.shopify.com/s/files/1/a.jpg"}
    assert e["footer"] == "Thetavas"
    assert e["buttons"] == ["Confirm Order", "Cancel Order"]
    assert e["status"] == "queued"


def test_old_row_without_image_url_gets_placeholder_shape(client: TestClient) -> None:
    login(client)
    _seed_catalog()
    _seed_outbound_at(PHONE, "gid://shopify/Order/fid2", _cod_payload())
    assert _entry(client)["header"] == {"format": "IMAGE", "text": None, "image_url": None}


def test_non_cdn_image_url_is_dropped_server_side(client: TestClient) -> None:
    login(client)
    _seed_catalog()
    _seed_outbound_at(PHONE, "gid://shopify/Order/fid3",
                      _cod_payload(image_url="https://evil.example/x.jpg"))
    assert _entry(client)["header"]["image_url"] is None  # type: ignore[index]


def test_fallback_when_catalog_empty_or_template_unknown(client: TestClient) -> None:
    login(client)
    _seed_outbound_at(PHONE, "gid://shopify/Order/fid4", _cod_payload())
    e = _entry(client)
    assert "header" not in e and "buttons" not in e and "footer" not in e
    assert "cod_confirmation" in str(e["text"]) or "Suman" in str(e["text"])


def test_stale_cache_served_when_meta_fails(client: TestClient, monkeypatch) -> None:
    login(client)
    _seed_catalog(fetched_ago=timedelta(hours=9))
    asyncio.run(_configure_whatsapp())

    async def boom(http: object, cfg: object) -> object:
        raise TemplateFetchError("meta error status=500")

    monkeypatch.setattr(tc, "fetch_template_catalog", boom)
    _seed_outbound_at(PHONE, "gid://shopify/Order/fid5", _cod_payload())
    assert _entry(client)["footer"] == "Thetavas"


async def _configure_whatsapp() -> None:
    config = get_container().config
    for k in ("access_token", "app_secret", "verify_token"):
        await config.set_secret(f"whatsapp:{k}", FULL[k])
    for k in ("phone_number_id", "waba_id", "api_version"):
        await config.set_plain(f"whatsapp:{k}", FULL[k])


def test_refresh_requires_auth(client: TestClient) -> None:
    assert client.post("/admin/templates/refresh").status_code == 401


def test_refresh_not_configured_is_409(client: TestClient) -> None:
    login(client)
    r = client.post("/admin/templates/refresh")
    assert r.status_code == 409 and r.json()["ok"] is False


def test_refresh_success_populates_cache(client: TestClient, monkeypatch) -> None:
    login(client)
    asyncio.run(_configure_whatsapp())

    async def fake(http: object, cfg: object) -> object:
        return {"cod_confirmation": {"en": COD}}

    monkeypatch.setattr(tc, "fetch_template_catalog", fake)
    r = client.post("/admin/templates/refresh")
    assert r.status_code == 200 and r.json() == {"ok": True, "templates": 1}
    stored = tc.CatalogSnapshot.from_json(
        asyncio.run(get_container().config.get_plain(tc.CATALOG_KEY)))
    assert "cod_confirmation" in stored.templates


def test_refresh_failure_is_502_without_detail(client: TestClient, monkeypatch) -> None:
    login(client)
    asyncio.run(_configure_whatsapp())

    async def boom(http: object, cfg: object) -> object:
        raise TemplateFetchError("meta error status=401; message=EAAleaked")

    monkeypatch.setattr(tc, "fetch_template_catalog", boom)
    r = client.post("/admin/templates/refresh")
    assert r.status_code == 502
    assert "EAAleaked" not in r.text and r.json()["error"] == "template fetch failed"
```

Add a regression test pinning the stored image key to the END of `backend/tests/test_shopify_webhook.py`? No: that file already asserts `params["image_url"]` (verified). Do NOT touch it; instead add this guard to the new test file (it documents the finding and fails if someone renames the key):

```python
def test_renderer_reads_the_key_the_webhook_actually_stores() -> None:
    # shopify_webhook.py writes template_params["image_url"]; tests/test_shopify_webhook.py asserts
    # it. If that key is ever renamed, this reader must follow (fidelity would silently regress).
    import inspect

    from app.channels import shopify_webhook

    src = inspect.getsource(shopify_webhook)
    assert 'template_params["image_url"]' in src
    from app.admin import template_render

    assert '"image_url"' in inspect.getsource(template_render)
```

- [ ] **Step 2: Run to verify it fails**

Run: `python -m pytest tests/admin/test_thread_template_fidelity.py -q -p no:warnings`
Expected: FAIL (`KeyError: 'header'`, 404 on `/admin/templates/refresh`).

- [ ] **Step 3: Modify `backend/app/admin/router.py`**

3a. Imports. After the line `from app.admin.template_catalog import TEMPLATE_CATALOG, resolve_template_defaults` add:

```python
from app.admin.template_cache import (
    WhatsAppNotConfigured,
    catalog_size,
    get_catalog,
    refresh_catalog,
)
from app.admin.template_render import render_template_message
```
After `from app.channels.whatsapp_sender import SendResult, WhatsAppSendError, send_text` add `from app.channels.whatsapp_templates import Catalog, TemplateFetchError`. After `from app.core.phone import normalize_phone` add `from app.config.crypto import VaultError` (keep isort order: `app.config.crypto` sorts before `app.core.*`; place it directly after the `app.channels...` imports and before `app.core.conversation`).

3b. Helper, inserted right after `_button_tap_text` (anchor: `def _button_tap_text(action: str, result: str) -> str:` / `return f"Tapped {action} → {result}"`):

```python
def _payload_template_name(payload_json: str) -> str | None:
    try:
        data = json.loads(payload_json)
    except (ValueError, TypeError):
        return None
    name = data.get("template") if isinstance(data, dict) else None
    return name if isinstance(name, str) else None


async def _template_catalog_for(c: object, payloads: list[str]) -> Catalog:
    """Cached Meta catalog for the templates in this thread. Display-only: ANY failure degrades to
    an empty catalog (the existing text fallback), never a 500 for the thread."""
    wanted = {n for n in map(_payload_template_name, payloads) if n}
    if not wanted:
        return {}
    container = get_container()
    try:
        return await get_catalog(container.config, container.http, wanted)
    except Exception as exc:  # display-only enrichment must never sink the thread
        logger.warning("template catalog unavailable: type=%s", type(exc).__name__)
        return {}
```
(Remove the unused `c: object` parameter: signature is `async def _template_catalog_for(payloads: list[str]) -> Catalog:` and the call below passes only `payloads`.)

3c. Replace the existing outbound loop in `get_conversation_thread`:

```python
    for row in await c.ingest.find_outbound_by_phone(user_id, limit=200):
        entries.append({
            "type": "template_sent",
            "timestamp": row.created_at,
            "text": _template_message_text(row.payload_json),
            "status": row.state,
            "delivery_status": row.delivery_status,
        })
```
with:

```python
    outbound_rows = await c.ingest.find_outbound_by_phone(user_id, limit=200)
    catalog = await _template_catalog_for([row.payload_json for row in outbound_rows])
    for row in outbound_rows:
        sent_entry: dict[str, object] = {
            "type": "template_sent",
            "timestamp": row.created_at,
            "text": _template_message_text(row.payload_json),
            "status": row.state,
            "delivery_status": row.delivery_status,
        }
        rendered = render_template_message(catalog, row.payload_json)
        if rendered is not None:
            # Additive: real approved copy + header/footer/buttons; `text` stays populated.
            sent_entry["text"] = rendered.text
            sent_entry.update(rendered.entry_fields())
        entries.append(sent_entry)
```

3d. New route, inserted immediately BEFORE `@admin_router.get("/conversations", dependencies=[Depends(require_admin)])`:

```python
@admin_router.post("/templates/refresh", dependencies=[Depends(require_admin)])
@limiter.limit("6/minute")
async def refresh_template_catalog(request: Request, response: Response) -> dict[str, object]:
    """Force a re-fetch of Meta's approved templates (primes/refreshes the admin display cache)."""
    c = get_container()
    try:
        snap = await refresh_catalog(c.config, c.http)
    except WhatsAppNotConfigured:
        _audit("admin_template_refresh", "failure", detail="not_configured")
        response.status_code = 409
        return {"ok": False, "error": "whatsapp not configured"}
    except (TemplateFetchError, VaultError) as exc:
        logger.warning("template refresh failed: type=%s", type(exc).__name__)
        _audit("admin_template_refresh", "failure")
        response.status_code = 502
        return {"ok": False, "error": "template fetch failed"}
    count = catalog_size(snap.templates)
    _audit("admin_template_refresh", "success", detail=f"templates={count}")
    return {"ok": True, "templates": count}
```

- [ ] **Step 4: Run tests to verify they pass, plus existing thread tests**

Run: `python -m pytest tests/admin/test_thread_template_fidelity.py tests/admin/test_views.py -q -p no:warnings`
Expected: PASS everywhere. The existing `test_conversation_thread_*template*` tests must pass UNCHANGED (no WhatsApp config in the in-memory container, so the catalog is empty and the fallback runs). If an existing test fails, do not edit it: the fallback path is broken.

- [ ] **Step 5: Gates and commit**

Run the three gates (green), then:

```bash
git add backend/app/admin/router.py backend/tests/admin/test_thread_template_fidelity.py
git commit -m "feat(admin): render real template copy in the thread view and add catalog refresh" -m "Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

---

### Task 5: Frontend rendering (tokenizer, bubbles, CSP)

**Files:**
- Create: `backend/app/admin/static/wa_format.js`
- Modify: `backend/app/admin/static/chats.js` (`renderBubble`, ~lines 308-351)
- Modify: `backend/app/admin/static/chats.html` (CSS ~lines 55-64; `<script>` tag ~line 194)
- Modify: `backend/app/admin/router.py` (`_ADMIN_SECURITY_HEADERS` CSP bytes, ~lines 99-104)
- Modify (deliberate): `backend/tests/admin/test_security_headers.py` (`CSP` constant)
- Test: `backend/tests/admin/test_wa_format_js.py`

**Interfaces:**
- Consumes: Task 4 entry keys `header`, `footer`, `buttons`; Task 3 neutralization contract (marker preceded by U+200B never formats).
- Produces: browser global `WaFormat` with `tokenize(text) -> Node[]` (`{t:"text", v}` or `{t:"strong"|"em"|"s"|"code", c: Node[]}`), `renderWhatsAppText(container, text, doc)` (`doc` defaults to `document`), `isAllowedImageUrl(url) -> boolean`; also `module.exports` under Node.
- Tokenizer rules (WhatsApp-like): `*`->strong, `_`->em, `~`->s, backtick->code (content not parsed further). A marker OPENS only if the next char exists, is not whitespace / U+200B / the same marker, and the previous char is start-of-text or neither a letter/digit nor U+200B. It CLOSES only if the previous char is not whitespace / U+200B / the same marker and the next char is end or not a letter/digit. Formatting never spans a newline. Unmatched markers stay literal. Nesting works (`*_x_*`).

- [ ] **Step 1: Write the failing tests**

Create `backend/tests/admin/test_wa_format_js.py`:

```python
import json
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

STATIC = Path(__file__).resolve().parents[2] / "app" / "admin" / "static"
WA_FORMAT = STATIC / "wa_format.js"
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node not installed")

RUNNER = """
const wf = require(process.argv[1]);
let s = ""; process.stdin.on("data", d => s += d).on("end", () => {
  const job = JSON.parse(s);
  let out;
  if (job.op === "tokenize") out = job.items.map(t => wf.tokenize(t));
  else if (job.op === "url") out = job.items.map(u => wf.isAllowedImageUrl(u));
  else {
    const mk = (tag) => ({ tag, children: [], appendChild(c) { this.children.push(c); } });
    const doc = { createElement: mk, createTextNode: (v) => ({ text: v }) };
    const root = mk("root");
    wf.renderWhatsAppText(root, job.items[0], doc);
    out = root;
  }
  console.log(JSON.stringify(out));
});
"""


def _run(op: str, items: list[object]) -> object:
    proc = subprocess.run(
        [NODE, "-e", RUNNER, str(WA_FORMAT)], input=json.dumps({"op": op, "items": items}),
        capture_output=True, text=True, timeout=20, check=True,
    )
    return json.loads(proc.stdout)


def T(v: str) -> dict[str, object]:
    return {"t": "text", "v": v}


@needs_node
def test_tokenizer_basic_formats() -> None:
    out = _run("tokenize", ["*b*", "_i_", "~s~", "`c`", "a *b* c"])
    assert out[0] == [{"t": "strong", "c": [T("b")]}]  # type: ignore[index]
    assert out[1] == [{"t": "em", "c": [T("i")]}]  # type: ignore[index]
    assert out[2] == [{"t": "s", "c": [T("s")]}]  # type: ignore[index]
    assert out[3] == [{"t": "code", "c": [T("c")]}]  # type: ignore[index]
    assert out[4] == [T("a "), {"t": "strong", "c": [T("b")]}, T(" c")]  # type: ignore[index]


@needs_node
def test_tokenizer_nesting_unmatched_and_word_boundaries() -> None:
    out = _run("tokenize", ["*_x_*", "*unclosed", "a*b*c", "snake_case_name", "* spaced *", "**"])
    assert out[0] == [{"t": "strong", "c": [{"t": "em", "c": [T("x")]}]}]  # type: ignore[index]
    assert out[1] == [T("*unclosed")]  # type: ignore[index]
    assert out[2] == [T("a*b*c")]  # type: ignore[index]
    assert out[3] == [T("snake_case_name")]  # type: ignore[index]
    assert out[4] == [T("* spaced *")]  # type: ignore[index]
    assert out[5] == [T("**")]  # type: ignore[index]


@needs_node
def test_tokenizer_does_not_span_newlines_and_keeps_emoji() -> None:
    out = _run("tokenize", ["*a\nb*", "Hi \U0001F60A *ok*\n\nnext"])
    assert out[0] == [T("*a\nb*")]  # type: ignore[index]
    assert out[1] == [T("Hi \U0001F60A "), {"t": "strong", "c": [T("ok")]}, T("\n\nnext")]  # type: ignore[index]


@needs_node
def test_zero_width_space_neutralized_markers_stay_literal() -> None:
    zw = "​"
    out = _run("tokenize", [f"{zw}*x{zw}*", f"a {zw}_y{zw}_ b"])
    assert out[0] == [T(f"{zw}*x{zw}*")]  # type: ignore[index]
    assert out[1] == [T(f"a {zw}_y{zw}_ b")]  # type: ignore[index]


@needs_node
def test_render_builds_text_nodes_never_html() -> None:
    root = _run("render", ["<script>alert(1)</script> *<b>x</b>*"])
    kids = root["children"]  # type: ignore[index]
    assert kids[0] == {"text": "<script>alert(1)</script> "}
    assert kids[1]["tag"] == "strong"
    assert kids[1]["children"] == [{"text": "<b>x</b>"}]
    assert "script" not in {k.get("tag") for k in kids}


@needs_node
def test_image_url_allowlist_matches_server() -> None:
    urls = [
        "https://cdn.shopify.com/s/files/1/x.jpg", "https://a.shopifycdn.com/x.png",
        "http://cdn.shopify.com/x.jpg", "https://cdn.shopify.com.evil.com/x.jpg",
        "https://cdn.shopify.com@evil.com/x.jpg", "javascript:alert(1)", "", None,
    ]
    assert _run("url", urls) == [True, True, False, False, False, False, False, False]


def test_wa_format_served_and_loaded_before_chats_js(client: TestClient) -> None:
    js = client.get("/admin/ui/wa_format.js")
    assert js.status_code == 200 and "tokenize" in js.text
    html = client.get("/admin/ui/chats.html").text
    assert html.index("wa_format.js") < html.index("chats.js")
    assert "white-space: pre-wrap" in html


def test_dom_builder_never_uses_innerhtml() -> None:
    src = WA_FORMAT.read_text(encoding="utf-8")
    assert "innerHTML" not in src and "outerHTML" not in src and "insertAdjacentHTML" not in src


def test_chats_js_renders_template_parts_safely(client: TestClient) -> None:
    js = client.get("/admin/ui/chats.js").text
    start = js.index("function renderBubble(entry)")
    end = js.index("function renderDateDivider")
    bubble = js[start:end]
    assert "renderWhatsAppText" in bubble
    assert "entry.header" in bubble and "entry.footer" in bubble and "entry.buttons" in bubble
    assert 'referrerPolicy = "no-referrer"' in bubble and 'loading = "lazy"' in bubble
    assert "isAllowedImageUrl" in bubble
    assert "innerHTML" not in bubble
    assert "3000" not in js
```

Also update the pinned CSP in `backend/tests/admin/test_security_headers.py` (deliberate change; the only existing assertion edited in this plan):

```python
CSP = (
    "default-src 'self'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' https://*.shopify.com https://*.shopifycdn.com; "
    "base-uri 'none'; frame-ancestors 'none'"
)
```

- [ ] **Step 2: Run to verify it fails**

Run: `python -m pytest tests/admin/test_wa_format_js.py tests/admin/test_security_headers.py -q -p no:warnings`
Expected: FAIL (node: `Cannot find module .../wa_format.js`; 404 for the served file; CSP mismatch).

- [ ] **Step 3: Implement**

3a. Create `backend/app/admin/static/wa_format.js`:

```js
// WhatsApp-style formatting for the chat panel. Dependency-free plain script (also CommonJS for
// tests). Builds DOM nodes only: message content must never reach innerHTML.
"use strict";

(function (root) {
  const ZWSP = "​";
  const MARKERS = { "*": "strong", "_": "em", "~": "s", "`": "code" };
  const IMAGE_SUFFIXES = [".shopify.com", ".shopifycdn.com"];
  const IMAGE_APEXES = ["shopify.com", "shopifycdn.com"];

  function isWordChar(ch) {
    return /[\p{L}\p{N}]/u.test(ch);
  }

  function canOpen(text, i) {
    const prev = i > 0 ? text[i - 1] : "";
    const next = text[i + 1];
    if (next === undefined || /\s/.test(next) || next === ZWSP || next === text[i]) return false;
    return prev === "" || (!isWordChar(prev) && prev !== ZWSP);
  }

  function canClose(text, j) {
    const prev = text[j - 1];
    const next = text[j + 1];
    if (prev === undefined || /\s/.test(prev) || prev === ZWSP || prev === text[j]) return false;
    return next === undefined || !isWordChar(next);
  }

  function findClose(text, i) {
    const marker = text[i];
    for (let j = i + 1; j < text.length; j++) {
      if (text[j] === "\n") return -1;
      if (text[j] === marker && canClose(text, j)) return j;
    }
    return -1;
  }

  function tokenize(text) {
    const out = [];
    let buf = "";
    let i = 0;
    const flush = () => {
      if (buf) out.push({ t: "text", v: buf });
      buf = "";
    };
    while (i < text.length) {
      const ch = text[i];
      const tag = MARKERS[ch];
      if (tag && canOpen(text, i)) {
        const j = findClose(text, i);
        if (j !== -1) {
          flush();
          const inner = text.slice(i + 1, j);
          out.push(
            tag === "code"
              ? { t: "code", c: [{ t: "text", v: inner }] }
              : { t: tag, c: tokenize(inner) }
          );
          i = j + 1;
          continue;
        }
      }
      buf += ch;
      i++;
    }
    flush();
    return out;
  }

  function appendNodes(parent, nodes, doc) {
    for (const node of nodes) {
      if (node.t === "text") {
        parent.appendChild(doc.createTextNode(node.v));
      } else {
        const elem = doc.createElement(node.t);
        appendNodes(elem, node.c, doc);
        parent.appendChild(elem);
      }
    }
  }

  function renderWhatsAppText(container, text, doc) {
    appendNodes(container, tokenize(String(text === null || text === undefined ? "" : text)),
      doc || document);
  }

  function isAllowedImageUrl(url) {
    if (typeof url !== "string" || !url || url.length > 2048) return false;
    let parsed;
    try {
      parsed = new URL(url);
    } catch (e) {
      return false;
    }
    if (parsed.protocol !== "https:") return false;
    const host = parsed.hostname;
    return IMAGE_APEXES.includes(host) || IMAGE_SUFFIXES.some((s) => host.endsWith(s));
  }

  const api = { tokenize, renderWhatsAppText, isAllowedImageUrl };
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  root.WaFormat = api;
})(typeof window !== "undefined" ? window : globalThis);
```

3b. `chats.html`. Change the `.bubble` rule (anchor: `.bubble { padding: .45rem .7rem; border-radius: 8px; max-width: 65%; font-size: .85rem;` / `word-break: break-word; box-shadow: 0 1px 1px rgba(0,0,0,.08); }`) to add `white-space: pre-wrap;`:

```css
    .bubble { padding: .45rem .7rem; border-radius: 8px; max-width: 65%; font-size: .85rem;
      word-break: break-word; white-space: pre-wrap; box-shadow: 0 1px 1px rgba(0,0,0,.08); }
```
Immediately after the `.bubble-image { ... }` rule add:

```css
    .tmpl-header-img { max-width: 240px; width: 100%; border-radius: 6px; display: block;
      margin-bottom: .35rem; }
    .tmpl-header-placeholder { background: #e9edef; color: #667781; border-radius: 6px;
      padding: 1.6rem .6rem; text-align: center; font-size: .75rem; margin-bottom: .35rem; }
    .tmpl-header-text { font-weight: 600; margin-bottom: .25rem; }
    .tmpl-footer { font-size: .72rem; color: #8696a0; margin-top: .3rem; }
    .tmpl-buttons { display: flex; flex-wrap: wrap; gap: .3rem; margin-top: .4rem; }
    .tmpl-button { border: 1px solid #00a884; color: #00a884; border-radius: 999px;
      padding: .15rem .7rem; font-size: .75rem; background: #fff; }
```
(`.bubble-label` and `.bubble-ts` keep working: they are DOM-built without stray whitespace text nodes.) Replace `<script src="chats.js"></script>` with:

```html
  <script src="wa_format.js"></script>
  <script src="chats.js"></script>
```

3c. `chats.js` `renderBubble`. Replace the block

```js
  } else {
    const text = document.createElement("div");
    text.textContent = entry.text;
    div.appendChild(text);
  }
```
with:

```js
  } else {
    if (entry.type === "template_sent" && entry.header) {
      div.appendChild(renderTemplateHeader(entry.header));
    }
    const text = document.createElement("div");
    WaFormat.renderWhatsAppText(text, entry.text);
    div.appendChild(text);
    if (entry.type === "template_sent" && entry.footer) {
      const footer = document.createElement("div");
      footer.className = "tmpl-footer";
      footer.textContent = entry.footer;
      div.appendChild(footer);
    }
    if (entry.type === "template_sent" && Array.isArray(entry.buttons) && entry.buttons.length) {
      const row = document.createElement("div");
      row.className = "tmpl-buttons";
      for (const label of entry.buttons) {
        const pill = document.createElement("span");
        pill.className = "tmpl-button";
        pill.textContent = label;
        row.appendChild(pill);
      }
      div.appendChild(row);
    }
  }
```
and insert, immediately BEFORE `function renderBubble(entry) {`, the helper (it is outside the `renderBubble` slice only for `entry.header` checks; the static test slices `renderBubble..renderDateDivider`, which includes it if the helper is placed AFTER renderBubble, so place the helper right after `renderBubble` and before `function renderDateDivider`):

```js
function renderTemplateHeader(header) {
  if (header.format === "IMAGE") {
    if (isRenderableImage(header.image_url)) {
      const img = document.createElement("img");
      img.className = "tmpl-header-img";
      img.referrerPolicy = "no-referrer";
      img.loading = "lazy";
      img.alt = "product photo";
      img.src = header.image_url;
      return img;
    }
    const ph = document.createElement("div");
    ph.className = "tmpl-header-placeholder";
    ph.textContent = "Product photo";
    return ph;
  }
  const textHeader = document.createElement("div");
  textHeader.className = "tmpl-header-text";
  textHeader.textContent = header.text || "";
  return textHeader;
}

function isRenderableImage(url) {
  return WaFormat.isAllowedImageUrl(url);
}
```
The static test requires `isAllowedImageUrl`, `referrerPolicy = "no-referrer"`, `loading = "lazy"`, `entry.header`, `entry.footer`, `entry.buttons` and no `innerHTML` within the `renderBubble`..`renderDateDivider` slice, so keep the two helper functions in that slice (as placed). Update the static test slice if you reorder: `isAllowedImageUrl` appears inside `isRenderableImage`, in the slice.

Also fold the new fields into the poll diff key so a catalog-driven re-render is picked up: in `threadEntriesKey`, change the final return to append `:` + `entries.map((e) => (e.header ? "h" : "") + (e.buttons ? e.buttons.length : 0)).join(",")`:

```js
  const shapes = entries.map((e) => (e.header ? "h" : "") + (e.buttons ? e.buttons.length : 0)).join(",");
  return entries.length + ":" + (last.timestamp || "") + ":" + statuses + ":" + deliveryStatuses + ":" + shapes;
```
Note: the cheap `/activity` precheck can still delay a re-render of an open thread until its signature changes; a manual refresh or reopening shows the new rendering. Acceptable and documented.

3d. CSP in `router.py`. Replace the `content-security-policy` bytes (anchor: `b"default-src 'self'; style-src 'self' 'unsafe-inline'; "` / `b"base-uri 'none'; frame-ancestors 'none'"`) with:

```python
        b"default-src 'self'; style-src 'self' 'unsafe-inline'; "
        b"img-src 'self' https://*.shopify.com https://*.shopifycdn.com; "
        b"base-uri 'none'; frame-ancestors 'none'",
```
Update the middleware docstring sentence to mention `img-src` allows only the Shopify image CDNs used by template headers.

- [ ] **Step 4: Run tests**

Run: `python -m pytest tests/admin -q -p no:warnings`
Expected: PASS (node tests run if `node` is on PATH, otherwise skipped; the dev machine has Node). Then open `/admin/ui/chats.html` is NOT required here (manual comparison is Task 6).

- [ ] **Step 5: Gates and commit**

Run the three gates (green), then:

```bash
git add backend/app/admin/static/wa_format.js backend/app/admin/static/chats.js backend/app/admin/static/chats.html backend/app/admin/router.py backend/tests/admin/test_wa_format_js.py backend/tests/admin/test_security_headers.py
git commit -m "feat(admin): WhatsApp-faithful template bubbles in the chat panel" -m "Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

---

### Task 6: Rollout (controller-run, NOT delegated)

**Files:** none (operational). The implementer subagents do not perform this task.

**Interfaces:**
- Consumes: Tasks 1-5 merged to `main` locally; explicit owner approval before any `git push` (Vercel auto-deploys from `main`).
- Produces: a verified production panel, or a rollback.

- [ ] **Step 1: Pre-flight (read-only)** From `backend/`: all three gates green on the final commit. Optionally confirm finding 1 with a read-only SQL via the Supabase tool: `select count(*) filter (where payload_json::jsonb ? 'image_url') as with_image, count(*) as total from outbound_messages where payload_json::jsonb->>'template' in ('cod_confirmation','prepaid_order');` Expect `with_image > 0` for recent rows (older or image-less orders legitimately lack it).
- [ ] **Step 2: Ask the owner for push approval** and push only after an explicit yes (project rule 7).
- [ ] **Step 3: Prime the cache.** After deploy, while logged in to the panel, run in the browser console on `/admin/ui/chats.html`: `fetch("/admin/templates/refresh",{method:"POST",credentials:"same-origin",headers:{"Content-Type":"application/json"},body:"{}"}).then(r=>r.json()).then(console.log)`. Expect `{ok: true, templates: N}` with N > 0. `409` means WhatsApp creds are not configured; `502` means Meta rejected the call (check the WABA id and token in the creds panel; the Vercel log line shows only the exception type).
- [ ] **Step 4: Compare against the phone.** Open threads containing: a `cod_confirmation` (header photo, bold, paragraphs, Confirm/Cancel pills), a `prepaid_order`, `order_shipped`, `order_delivered`, `cod_confirmmsg`/`cod_cancel`, and an old `order_confirmation_cod` row (must still show the old plain text, no error). Check that a customer value like `*x*` renders literally and that images load (CSP `img-src`). Old cod rows without `image_url` show the "Product photo" placeholder.
- [ ] **Step 5: Rollback if anything is wrong:** redeploy the previous commit (or `git revert` the five commits locally, then ask for push approval). No migration or data cleanup is needed; the `admin:template_catalog` key is inert and may stay.

---

## Self-Review

**1. Spec coverage**
- Spec 1 (catalog fetch, APPROVED-only, paging, timeout, redaction, `app_config` cache, 6h TTL, hourly miss, stale-on-failure, manual refresh): Task 1 (fetch/paging/redaction), Task 2 (cache rules, throttle), Task 4 (refresh endpoint, admin auth).
- Spec 2 (render function, positional/named, caps, neutralization, None for unknown, additive thread fields, `text` retained): Tasks 3 and 4.
- Spec 3 (header image persistence): deliberately NOT built; verified the URL is already persisted as `image_url` (see Verified findings 1); renderer reads it; CDN allowlist enforced server-side (Task 3) and client-side (Task 5); `referrerpolicy`/`loading` in Task 5; CSP gap discovered and fixed in Task 5.
- Spec 4 (tokenizer, pre-wrap for all bubbles, header/footer/buttons, entries without new fields unchanged): Task 5.
- Error handling (never 500, stale cache, malformed payloads): Tasks 2-4 tests.
- Security (token via `load_whatsapp_config`, `_safe_error` redaction, no new unauthenticated endpoint, no customer data in cache): Tasks 1, 2, 4.
- Testing list: every bullet has a task test; the Frontend tokenizer test uses Node via subprocess (documented choice, skips without Node).
- Rollout (no migration, prime cache, compare with phone, rollback): Task 6.

**2. Placeholder scan:** no TBD/TODO/"similar to" steps; all code blocks are complete. One in-step correction is spelled out (Task 3 Step 4, the cap makes 40 occurrences) and one signature cleanup (Task 4 3b, drop the unused parameter) so the implementer writes the final form directly.

**3. Type consistency:** `Catalog`, `MetaTemplateDef`, `TemplateFetchError`, `fetch_template_catalog(http, cfg)` (Task 1) are imported by name in Tasks 2-4; `CatalogSnapshot(templates, fetched_at, last_attempt_at)`, `get_catalog(config, http, wanted)`, `refresh_catalog(config, http)`, `catalog_size`, `WhatsAppNotConfigured`, `CATALOG_KEY` (Task 2) are used identically in Task 4 tests/router; `render_template_message(catalog, payload_json)` and `RenderedTemplate.entry_fields()` (Task 3) match Task 4's usage; entry keys `header{format,text,image_url}`, `footer`, `buttons` match Task 5's JS; `WaFormat.tokenize/renderWhatsAppText/isAllowedImageUrl` match the Task 5 tests and `chats.js`. The test fakes for `fetch_template_catalog` accept `(http, cfg)` exactly as `refresh_catalog` calls it.
