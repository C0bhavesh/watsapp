# Admin Panel Redesign Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking. Per CLAUDE.md, all code is written by the `developer` agent, never by Main Claude.

**Goal:** Give both admin pages an editorial, Thetavas-brand look on a shared design-token foundation, chats page first, then settings.

**Architecture:** Presentation-only change in `backend/app/admin/static/`. Inline `<style>` blocks are moved verbatim into external CSS files (zero visual change, one commit), then restyled on top of `tokens.css` + `base.css`. Markup changes are limited to adding a brand bar and wrappers. No JS logic, backend, schema or deploy-config change. Selectors that JS emits (`.bubble`, `.thread-row`, `.oe-*`, `.oie-*`, `.ex-*`, `.tmpl-*`) are restyled, never renamed.

**Tech Stack:** Static HTML/CSS/vanilla JS served by FastAPI `StaticFiles` at `/admin/ui/`; pytest + `TestClient`; Fraunces (variable) + Inter as self-hosted woff2.

## Global Constraints

- Spec: `docs/superpowers/specs/2026-12-23-admin-redesign-design.md`. Order: tokens/fonts, then chats page, then settings page.
- CSP is `default-src 'self'; style-src 'self' 'unsafe-inline'` (`backend/app/admin/router.py:192`). No CDN, no remote fonts, no remote images. Do not edit the CSP.
- Brand tokens (verbatim): primary `#63182F`, secondary `#8A5F5A`, tertiary/gold `#B08D57`, page bg `#EDE2D0`, surface `#F7F1EA`, body text `#3D2F2A`, line `rgba(61,47,42,.12)`.
- Fonts: Fraunces for titles/section headings, Inter for all UI text.
- Every `id`, `data-*` and JS-emitted class stays. The new test `tests/admin/test_admin_hooks.py` enforces the ids.
- Secrets display "•••• configured"; never render plaintext. COD balance-due display logic stays server-side.
- WCAG AA contrast (4.5:1 body text, 3:1 large text/UI) on every text/background pair.
- Desktop-first; no dark theme, no mobile-first layouts, no new features.
- Run from `backend/`: `python -m pytest tests/admin -q` and `ruff check .` must be green before each commit. Conventional commits. Never push without explicit owner approval.
- Existing static files are served at `/admin/ui/<file>`; the tests use the `client` fixture from `tests/admin/conftest.py`.

---

## File Structure

| File | Action | Responsibility |
|---|---|---|
| `static/fonts/fraunces-var.woff2`, `static/fonts/inter-var.woff2` | Create | Self-hosted fonts |
| `static/tokens.css` | Create | `@font-face` + CSS custom properties only |
| `static/base.css` | Create | Reset, typography, shared components (`.btn`, `.field`, `.badge`, `.card`, `.tabs`, `.table`, `.modal`) |
| `static/chats.css` | Create | Chats page styles (moved from `chats.html`, then restyled) |
| `static/admin.css` | Create | Settings page styles (moved from `index.html`, then restyled) |
| `static/brand-mark.png` | Create | Logo copied from `D:\TAVAS Website\Tavas-logo.png` (resized) |
| `static/chats.html`, `static/index.html` | Modify | Link CSS, remove inline style, add brand bar/wrappers |
| `tests/admin/test_design_system.py` | Create | Assets served, no external URLs, tokens present |
| `tests/admin/test_admin_hooks.py` | Create | Id contract for both pages |

All paths under `backend/app/admin/static/` unless prefixed `tests/`.

---

### Task 0: Branch and baseline

**Files:** none.

- [ ] **Step 1:** From a clean `main`, create an isolated worktree and branch `feat/admin-redesign` (use superpowers:using-git-worktrees). The spec commit lives on `docs/admin-redesign-spec`; merge or cherry-pick it into the new branch so the spec travels with the work.
- [ ] **Step 2:** In `backend/`, run `python -m pytest tests/admin -q`. Record the pass count. Expected: all pass (Postgres-backed tests skip).
- [ ] **Step 3:** Run `ruff check .`. Expected: clean.

---

### Task 1: Fonts, tokens, base components

**Files:**
- Create: `static/fonts/fraunces-var.woff2`, `static/fonts/inter-var.woff2`, `static/tokens.css`, `static/base.css`, `static/brand-mark.png`
- Test: `tests/admin/test_design_system.py`

**Interfaces:**
- Produces CSS custom properties used by every later task: `--c-primary`, `--c-secondary`, `--c-gold`, `--c-bg`, `--c-surface`, `--c-text`, `--c-muted`, `--c-line`, `--c-ok`, `--c-warn`, `--c-danger`, `--c-primary-tint`, `--c-gold-tint`, `--font-display`, `--font-ui`, `--r-sm|md|lg`, `--s-1..6`, `--shadow-1`.
- Produces classes: `.btn`, `.btn-primary`, `.btn-ghost`, `.btn-danger`, `.btn-sm`, `.field`, `.badge`, `.badge-ok|warn|danger|muted`, `.card`, `.tabs`, `.table`, `.modal`.

- [ ] **Step 1: Write the failing test** `tests/admin/test_design_system.py`:

```python
import re

import pytest
from fastapi.testclient import TestClient

ASSETS = [
    "tokens.css",
    "base.css",
    "fonts/fraunces-var.woff2",
    "fonts/inter-var.woff2",
    "brand-mark.png",
]


@pytest.mark.parametrize("path", ASSETS)
def test_design_asset_served(client: TestClient, path: str) -> None:
    r = client.get(f"/admin/ui/{path}")
    assert r.status_code == 200
    assert len(r.content) > 100


def test_tokens_define_brand_palette(client: TestClient) -> None:
    css = client.get("/admin/ui/tokens.css").text.lower()
    for value in ("#63182f", "#8a5f5a", "#b08d57", "#ede2d0", "#f7f1ea", "#3d2f2a"):
        assert value in css


@pytest.mark.parametrize("path", ["tokens.css", "base.css"])
def test_css_has_no_external_urls(client: TestClient, path: str) -> None:
    css = client.get(f"/admin/ui/{path}").text
    assert not re.search(r"https?://|//fonts\.", css)
```

- [ ] **Step 2:** Run `python -m pytest tests/admin/test_design_system.py -q`. Expected: FAIL (404s).

- [ ] **Step 3: Fetch the fonts and logo** (dev machine, one-off; files are committed):

```bash
cd backend/app/admin/static && mkdir -p fonts
curl -L -o fonts/fraunces-var.woff2 "https://cdn.jsdelivr.net/fontsource/fonts/fraunces:vf@latest/latin-wght-normal.woff2"
curl -L -o fonts/inter-var.woff2 "https://cdn.jsdelivr.net/fontsource/fonts/inter:vf@latest/latin-wght-normal.woff2"
cp "D:/TAVAS Website/Tavas-logo.png" brand-mark.png
```

Verify each font file is a real woff2 (first 4 bytes `wOF2`; size 20 KB to 200 KB) and open `brand-mark.png` to confirm it is a legible mark on cream. If a download fails or is HTML, stop and report. Do not substitute a CDN link. Keep `brand-mark.png` under 60 KB (downscale to about 320 px wide if larger).

- [ ] **Step 4: Create `static/tokens.css`:**

```css
@font-face {
  font-family: "Fraunces";
  src: url("fonts/fraunces-var.woff2") format("woff2");
  font-weight: 100 900;
  font-display: swap;
}
@font-face {
  font-family: "Inter";
  src: url("fonts/inter-var.woff2") format("woff2");
  font-weight: 100 900;
  font-display: swap;
}

:root {
  --c-primary: #63182f;
  --c-primary-hover: #4d1224;
  --c-primary-tint: rgba(99, 24, 47, 0.08);
  --c-secondary: #8a5f5a;
  --c-gold: #b08d57;
  --c-gold-tint: rgba(176, 141, 87, 0.18);
  --c-bg: #ede2d0;
  --c-surface: #f7f1ea;
  --c-text: #3d2f2a;
  --c-muted: #6f5e57;
  --c-line: rgba(61, 47, 42, 0.12);
  --c-ok: #2f6b3f;
  --c-warn: #8a5a12;
  --c-danger: #a3261f;
  --c-focus: #b08d57;

  --font-display: "Fraunces", Georgia, "Times New Roman", serif;
  --font-ui: "Inter", ui-sans-serif, system-ui, -apple-system, "Segoe UI", sans-serif;

  --r-sm: 6px;
  --r-md: 10px;
  --r-lg: 16px;
  --s-1: 0.25rem;
  --s-2: 0.5rem;
  --s-3: 0.75rem;
  --s-4: 1rem;
  --s-5: 1.5rem;
  --s-6: 2.5rem;
  --shadow-1: 0 1px 2px rgba(61, 47, 42, 0.08), 0 2px 8px rgba(61, 47, 42, 0.06);
}
```

Contrast notes the implementer must verify with a script (e.g. a 10-line WCAG ratio function) before committing: `--c-text` on `--c-bg` and `--c-surface`; `--c-muted` on `--c-surface`; white on `--c-primary`; `--c-danger`, `--c-ok`, `--c-warn` on `--c-surface`. Adjust the semantic hexes (not the brand hexes) until all pass 4.5:1.

- [ ] **Step 5: Create `static/base.css`:**

```css
*, *::before, *::after { box-sizing: border-box; margin: 0; padding: 0; }
body { font-family: var(--font-ui); background: var(--c-bg); color: var(--c-text);
  font-size: 0.9rem; line-height: 1.45; -webkit-font-smoothing: antialiased; }
h1, h2, h3 { font-family: var(--font-display); font-weight: 600; color: var(--c-primary);
  letter-spacing: -0.01em; }
:focus-visible { outline: 2px solid var(--c-focus); outline-offset: 2px; }

.btn { font: inherit; font-size: 0.85rem; font-weight: 500; padding: 0.5rem 1.1rem;
  border-radius: var(--r-sm); border: 1px solid transparent; cursor: pointer;
  background: var(--c-primary); color: #fff; transition: background 0.12s; }
.btn:hover:not(:disabled) { background: var(--c-primary-hover); }
.btn:disabled { opacity: 0.45; cursor: not-allowed; }
.btn-ghost { background: transparent; color: var(--c-primary); border-color: var(--c-primary); }
.btn-ghost:hover:not(:disabled) { background: var(--c-primary-tint); }
.btn-danger { background: var(--c-danger); }
.btn-danger:hover:not(:disabled) { background: #861f19; }
.btn-sm { padding: 0.25rem 0.7rem; font-size: 0.78rem; }

input, select, textarea { font: inherit; width: 100%; padding: 0.5rem 0.7rem;
  border: 1px solid var(--c-line); border-radius: var(--r-sm); background: #fff;
  color: var(--c-text); }
input:focus, select:focus, textarea:focus { border-color: var(--c-gold); outline: none;
  box-shadow: 0 0 0 3px var(--c-gold-tint); }
label { display: block; font-size: 0.8rem; font-weight: 500; color: var(--c-muted);
  margin-bottom: 0.3rem; }
.field { margin-bottom: var(--s-3); }

.card { background: var(--c-surface); border: 1px solid var(--c-line);
  border-radius: var(--r-md); box-shadow: var(--shadow-1); padding: var(--s-5); }

.badge { display: inline-block; font-size: 0.72rem; font-weight: 600; padding: 0.15rem 0.6rem;
  border-radius: 999px; background: var(--c-primary-tint); color: var(--c-muted); }
.badge-ok { background: rgba(47, 107, 63, 0.12); color: var(--c-ok); }
.badge-warn { background: rgba(138, 90, 18, 0.14); color: var(--c-warn); }
.badge-danger { background: rgba(163, 38, 31, 0.12); color: var(--c-danger); }
.badge-muted { background: var(--c-primary-tint); color: var(--c-muted); }

.tabs { display: flex; gap: var(--s-4); border-bottom: 1px solid var(--c-line);
  margin-bottom: var(--s-4); flex-wrap: wrap; }

.table { border-collapse: collapse; width: 100%; font-size: 0.82rem; }
.table th { position: sticky; top: 0; background: var(--c-surface); text-align: left;
  font-weight: 600; color: var(--c-muted); }
.table th, .table td { padding: 0.45rem 0.6rem; border-bottom: 1px solid var(--c-line); }

.modal { background: var(--c-surface); border-radius: var(--r-lg); box-shadow: var(--shadow-1);
  padding: var(--s-5); }

@media (prefers-reduced-motion: reduce) { * { transition: none !important; } }
```

- [ ] **Step 6:** Run `python -m pytest tests/admin/test_design_system.py -q`. Expected: PASS.
- [ ] **Step 7:** Run `python -m pytest tests/admin -q` and `ruff check .`. Expected: green.
- [ ] **Step 8: Commit**

```bash
git add backend/app/admin/static backend/tests/admin/test_design_system.py
git commit -m "feat(admin): add design tokens, base components and self-hosted fonts"
```

---

### Task 2: Hook contract + move chats CSS out of the HTML (no visual change)

**Files:**
- Create: `static/chats.css`, `tests/admin/test_admin_hooks.py`
- Modify: `static/chats.html` (remove `<style>` block at lines 12-224, add links)

**Interfaces:**
- Produces: `tests/admin/test_admin_hooks.py` with `CHATS_IDS` / `INDEX_IDS` lists (later tasks must keep it green); `chats.css` as the only place chats styles live.

- [ ] **Step 1: Write the failing test** `tests/admin/test_admin_hooks.py` (id lists are the current ids, snapshot taken 2026-12-23):

```python
import pytest
from fastapi.testclient import TestClient

CHATS_IDS = (
    "app chat-empty chat-header chat-header-actions chat-header-phone chat-messages chat-pane "
    "emoji-btn emoji-popup list-status load-older-btn no-ai-indicator no-more-ai-btn "
    "order-cancel order-customer order-detail order-empty order-exchange order-exchange-start "
    "order-fulfil order-items-edit order-number order-paid order-panel order-products "
    "order-select order-tags refresh-btn reply-bar reply-input reply-send-btn reply-status "
    "resume-ai-btn template-btn template-dialog template-dialog-body template-dialog-close "
    "template-dialog-header template-dialog-inner thread-filters thread-list thread-list-header "
    "thread-list-pane thread-search thread-status"
).split()

INDEX_IDS = (
    "alias-add alias-card alias-key alias-name alias-scope alias-status alias-table biz-fields "
    "biz-note biz-save biz-status bv-content bv-save bv-status c-allowlist c-backup-model "
    "c-base-url c-delayed-days c-language c-owner-alert c-push-policy c-retention c-rv-amount "
    "c-rv-email c-rv-items c-rv-order c-rv-status c-rv-tracking c-save c-send-mode "
    "c-size-change c-staleness c-status c-tags-cancelled c-tags-confirmed c-tags-pending "
    "c-template-fallback-image c-vip-threshold controls-card faq-add faq-rows faq-save "
    "faq-status knowledge-card llm-badge llm-card llm-key llm-key-field llm-provider llm-save "
    "llm-status login-btn login-screen login-status mappings-table outbox-table pane-brand_voice "
    "pane-business pane-faq pane-patterns pane-size_chart panel-screen password pat-add pat-rows "
    "pat-save pat-status sc-add sc-note sc-rows sc-save sc-status sc-unit sh-client-id "
    "sh-client-secret sh-save sh-status sh-webhook-signing-secret shopify-badge shopify-card "
    "views-card views-refresh views-status wa-access-token wa-api-version wa-app-secret wa-badge "
    "wa-card wa-phone-number-id wa-save wa-status wa-verify-token wa-waba-id"
).split()


@pytest.mark.parametrize("page,ids", [("chats.html", CHATS_IDS), ("", INDEX_IDS)])
def test_page_keeps_js_hook_ids(client: TestClient, page: str, ids: list[str]) -> None:
    html = client.get(f"/admin/ui/{page}").text
    missing = [i for i in ids if f'id="{i}"' not in html]
    assert not missing, missing


@pytest.mark.parametrize("page", ["chats.html", ""])
def test_page_links_design_system_and_has_no_inline_style_block(client: TestClient, page: str) -> None:
    html = client.get(f"/admin/ui/{page}").text
    assert 'href="tokens.css"' in html
    assert 'href="base.css"' in html
    assert "<style>" not in html
```

- [ ] **Step 2:** Run it. Expected: the id test PASSES (current ids), the link/inline test FAILS for both pages. Keep only the chats parametrisation active for now by marking the `""` case `pytest.mark.xfail(reason="settings page migrated in Task 8", strict=True)` on the second test; remove the xfail in Task 8.
- [ ] **Step 3:** Cut the whole `<style>...</style>` block from `chats.html` (verbatim, no edits) into `static/chats.css`. In `<head>` add, after the favicon links:

```html
<link rel="stylesheet" href="tokens.css" />
<link rel="stylesheet" href="base.css" />
<link rel="stylesheet" href="chats.css" />
```

Note: `base.css` resets body/inputs/buttons and will change some looks; that is expected and settled in Tasks 3-5. This task's goal is only the move.
- [ ] **Step 4:** Run `python -m pytest tests/admin -q`. Expected: PASS (xfail counts as expected).
- [ ] **Step 5: Commit** `refactor(admin): move chats inline CSS to chats.css and pin JS hook ids`

---

### Task 3: Chats shell, brand bar, thread list

**Files:**
- Modify: `static/chats.css`, `static/chats.html` (lines 222-233: thread-list header)
- Test: add to `tests/admin/test_design_system.py`

**Interfaces:**
- Consumes: tokens/base from Task 1; ids from Task 2 stay.
- Produces: `.brand-bar` markup inside `#thread-list-header` (logo + serif "Chats" + `#refresh-btn`).

- [ ] **Step 1: Failing test** (append to `test_design_system.py`):

```python
def test_chats_page_has_brand_mark_and_no_whatsapp_green(client: TestClient) -> None:
    html = client.get("/admin/ui/chats.html").text
    css = client.get("/admin/ui/chats.css").text.lower()
    assert 'src="brand-mark.png"' in html
    assert "#00a884" not in css
```

- [ ] **Step 2:** Run; expect FAIL.
- [ ] **Step 3:** In `chats.html` change the thread-list header to:

```html
<div id="thread-list-header">
  <span class="brand"><img src="brand-mark.png" alt="Thetavas" height="24" /><span>Chats</span></span>
  <button id="refresh-btn" class="btn btn-sm">Refresh</button>
</div>
```

- [ ] **Step 4:** In `chats.css`, replace the thread-list rules. Required outcomes: pane background `var(--c-surface)`; header background `var(--c-primary)`, white text, `.brand span` in `var(--font-display)` 1.15rem; `#refresh-btn` ghost-on-dark (`background: rgba(255,255,255,.16)`); `#thread-search` full-width input with surface fill and `--c-line` bottom border; `.filter-chip` pill with `--c-line` border, `.filter-chip.active` background `var(--c-primary)` white text; `.template-filter` styled like an input; `#load-older-btn` text button in `--c-muted`; `.thread-row`: padding `.75rem 1rem`, `.phone` weight 600 colour `--c-text`, `.preview` colour `--c-muted`, `.ts` colour `--c-muted` .7rem, `.thread-row:hover` `var(--c-primary-tint)`, `.thread-row.active` background `var(--c-primary-tint)` with `box-shadow: inset 3px 0 0 var(--c-primary)`; `.unread-badge` background `var(--c-primary)` white. `body` height 100vh, `overflow: hidden`, page background `var(--c-bg)`.
- [ ] **Step 5:** Run the app (see the `run` skill), open `/admin/ui/chats.html`, log in, and check: header shows logo and serif title, active thread has the burgundy edge, chips toggle, search works, polling still refreshes. Screenshot at 1440 px.
- [ ] **Step 6:** `python -m pytest tests/admin -q && ruff check .`; commit `feat(admin): restyle chats shell and thread list`.

---

### Task 4: Conversation pane, bubbles, composer, template dialog

**Files:** Modify `static/chats.css`; test additions in `test_design_system.py`.

**Interfaces:** Consumes JS-emitted classes `.bubble .bubble-in .bubble-out .bubble-label .bubble-ts .bubble-status .bubble-status-error .bubble-image .tmpl-* .date-divider .delivery-mark-*` (do not rename).

- [ ] **Step 1: Failing test:**

```python
def test_bubble_selectors_survive_restyle(client: TestClient) -> None:
    css = client.get("/admin/ui/chats.css").text
    for sel in (".bubble-in", ".bubble-out", ".bubble-label", ".date-divider", ".tmpl-button",
                ".delivery-mark-read", "#reply-bar", "#template-dialog-inner"):
        assert sel in css
```

- [ ] **Step 2:** Run; expect PASS or FAIL depending on Task 2 move (selectors exist from the move, so this is a regression guard; keep it).
- [ ] **Step 3:** Restyle in `chats.css`: `#chat-pane` background `var(--c-bg)`; `#chat-header` surface with serif customer name (`#chat-header-phone` `var(--font-display)` 1.1rem, colour `--c-primary`); `#no-more-ai-btn` as `.btn-ghost`-look with `--c-danger` colour/border, `#resume-ai-btn` ghost primary, `#no-ai-indicator` as `.badge-danger` look; `.bubble` radius `var(--r-md)`, max-width 70%; `.bubble-in` (customer) `var(--c-surface)` with `--c-line` border; `.bubble-out` bot reply `rgba(99,24,47,.09)`; admin/manual outbound (if the JS marks it with `.bubble-label` text "Admin"/"Manual", style the label in `--c-gold` and give the bubble `border-left: 3px solid var(--c-gold)`; read `chats.js` to find the exact class or label the JS emits for manual sends before choosing the selector, and do not change the JS); `.bubble-label` uppercase .65rem `--c-muted` letter-spacing .06em; `.tmpl-button` pill with primary border; `.date-divider` small caps `--c-muted`; `#reply-bar` surface, top border `--c-line`; `#reply-input:disabled` background `var(--c-primary-tint)` and `--c-muted` text; `#reply-send-btn` primary button; `#template-btn` and `#emoji-btn` ghost icon buttons with a visible focus ring; `#template-dialog-inner` uses `.modal` look; `#template-dialog-header` serif; `.template-pick-row:hover` tint; `.template-field-row input` base input.
- [ ] **Step 4:** Browser check against the owner screenshot scenario: a thread with a template message and a "Confirm Order" button, a disabled composer ("Outside the 24-hour reply window"), the "No more AI" button, the template dialog. Confirm bubble tints are distinguishable and text contrast passes AA (run the contrast script on `.bubble-out` tint over `--c-bg`).
- [ ] **Step 5:** Tests + ruff; commit `feat(admin): restyle conversation pane, bubbles and composer`.

---

### Task 5: Order panel and order-action components

**Files:** Modify `static/chats.css`; read-only: `order_edit.js`, `order_fulfil.js`, `order_paid.js`, `order_cancel.js`, `order_items_edit.js`, `exchange_start.js`.

**Interfaces:** Consumes the shared classes the scripts emit: `.oe-section-head .oe-edit-btn .oe-field .oe-label .oe-input .oe-field-error .oe-actions .oe-save-btn .oe-cancel-btn .oe-add-btn .oe-status(.oe-ok|.oe-error) .oe-chips .oe-chip(-locked|-new|-removed) .oie-* .ex-* .product-row .order-field`.

- [ ] **Step 1: Failing test:**

```python
def test_order_panel_uses_serif_headings(client: TestClient) -> None:
    css = client.get("/admin/ui/chats.css").text
    assert "#order-panel h3" in css and "var(--font-display)" in css
    assert ".oe-section-head" in css and ".oe-status.oe-error" in css
```

- [ ] **Step 2:** Run; confirm the selectors are present, then proceed (guard test).
- [ ] **Step 3:** Restyle: `#order-panel` surface, left border `--c-line`, padding 1.25rem; `#order-panel h3` and `.oe-section-head` / `#order-items-edit h4` / `#order-exchange-start h4` in `var(--font-display)` 1rem `--c-primary`, with a 1px `--c-line` rule above each section and consistent 1.25rem spacing so "Courier & tracking" and "Payment" read as grouped sections with their buttons right-aligned on the same baseline (fixes the floating-heading look in the owner's screenshot; do it with `.oe-section-head { display:flex; justify-content:space-between; align-items:baseline }`; if a script emits the heading without that wrapper, read the script and extend the CSS to its real markup, do not edit JS); `.oe-edit-btn`, `.oe-add-btn`, `.oe-cancel-btn` as `.btn-ghost .btn-sm` look; `.oe-save-btn` primary; the cancel-order confirm button (find its class in `order_cancel.js`) `--c-danger`; `.oe-status.oe-ok` `--c-ok`, `.oe-status.oe-error` / `.oe-field-error` `--c-danger`; `.oe-chip` pill tints (locked muted, new ok, removed danger with line-through); `.ex-eligibility.ex-ok` / `.ex-warn` use `--c-ok` / `--c-warn` badge tints; `.order-field .label` `--c-muted`; `#order-empty` centred `--c-muted` serif italic; `.oie-*` inputs inherit base input styles.
- [ ] **Step 4:** Browser check with an order that has Edit, Edit items, Dispatch, Mark as paid, Cancel, and an exchange-eligible order. Open each editor (Edit, Edit items, Dispatch, Mark as paid, Cancel) and confirm nothing is unstyled, clipped or low-contrast. Do not submit mutations against real orders; use a test order or stop at the confirm step.
- [ ] **Step 5:** Tests + ruff; commit `feat(admin): restyle order details panel and order action components`.

---

### Task 6: Chats accessibility and responsive pass

**Files:** Modify `static/chats.css`, `static/chats.html`.

- [ ] **Step 1:** Run the contrast script across every text/background pair used in `chats.css`; fix any pair below 4.5:1 (3:1 for text 1.2rem+).
- [ ] **Step 2:** Check keyboard order and visible focus: thread rows (add `tabindex` only if the JS already handles Enter; otherwise do not change behaviour), filter chips, composer buttons, dialog close.
- [ ] **Step 3:** Check widths 1280, 1440, 1920 and about 900 px: panes must not overflow; below 1100 px reduce the order panel to 300 px and thread list to 280 px via one media query.
- [ ] **Step 4:** Invoke `web-design-guidelines` on `chats.html`/`chats.css` and fix real findings only.
- [ ] **Step 5:** Tests + ruff; commit `fix(admin): chats contrast, focus and width polish`.

---

### Task 7: Settings page shell, section index, login

**Files:** Create `static/admin.css`; modify `static/index.html`; add `static/admin.js` hook only if the section index needs scroll-spy (see Step 4).

**Interfaces:** Consumes tokens/base; keeps all `INDEX_IDS`.

- [ ] **Step 1:** Cut the `<style>` block (lines 7-50) from `index.html` verbatim into `admin.css`; link `tokens.css`, `base.css`, `admin.css` in `<head>`. Move the 15 inline `style=` attributes into named classes in `admin.css` (for example `.page-title`, `.sub-heading`). Remove the `xfail` marker added in Task 2 so the inline-style/link test now applies to `index.html`. Run tests; expected PASS.
- [ ] **Step 2:** Wrap `#panel-screen` content in a two-column grid: `<nav class="section-index">` (logo, links to `#shopify-card`, `#wa-card`, `#llm-card`, `#knowledge-card`, `#alias-card`, `#controls-card`, `#views-card`) and `<main class="sections">` holding the existing cards unchanged. Add a one-line `<p class="card-desc">` under each card `<h2>` (plain-language, no emoji).
- [ ] **Step 3:** CSS: `.section-index` sticky, top 2rem, width 220px, links in `--c-muted` with active link `--c-primary` and a gold left rule; `.card` from base; `.card h2` serif 1.2rem; login card centred on `--c-bg` with `brand-mark.png`, serif "Thetavas Admin", and `#login-status` inline under the field. Active-link highlighting uses `:target` and a small IntersectionObserver in a new `static/section_index.js` (only toggles a class on links; no network, no state); add a test asserting the file is served.
- [ ] **Step 4:** Browser check: login (wrong and right password), index links scroll to sections, layout at 1280/1440/1920.
- [ ] **Step 5:** Tests + ruff; commit `feat(admin): restyle settings shell, login and section index`.

---

### Task 8: Settings sections (credentials, knowledge, controls, activity)

**Files:** Modify `static/admin.css`, `static/index.html`.

- [ ] **Step 1:** Credentials cards: status badges use `.badge .badge-ok|.badge-muted` (the JS toggles `.badge.on` on `#shopify-badge`, `#wa-badge`, `#llm-badge`; style `.badge.on` as ok and the default as muted in `admin.css`, do not rename). Save buttons `.btn`; no plaintext secrets rendered (verify the markup and `admin.js` still show only the configured state).
- [ ] **Step 2:** Knowledge: `.tabs` underlined (active tab gets a `--c-primary` bottom border, no filled background); `textarea` min-height 220px; `#bv-content` and JSON-kind editors use a monospace stack; add the "unsaved changes" marker only if `admin.js` already tracks dirty state, otherwise skip it (no new behaviour; list it as a follow-up).
- [ ] **Step 3:** Controls card: large labelled controls; give `#c-send-mode`'s field wrapper a warning-toned container (`border-left: 4px solid var(--c-warn)`, tint background) via a wrapper `div` with a class; keep the id on the select.
- [ ] **Step 4:** Activity: `#mappings-table`, `#outbox-table` get the `.table` look (sticky header, 0.82rem), ids in a monospace stack with `max-width: 14ch; overflow: hidden; text-overflow: ellipsis` and a `title` attribute only where `admin.js` already sets cell text (do not change JS).
- [ ] **Step 5:** Browser check each section, including saving a harmless control (use a non-production environment or only inspect the form; do not toggle `send_mode` on production).
- [ ] **Step 6:** Contrast script over `admin.css`; `web-design-guidelines` pass on `index.html`; fix real findings.
- [ ] **Step 7:** Full `python -m pytest tests/admin -q`, whole-suite `python -m pytest -q`, `ruff check .`; commit `feat(admin): restyle settings sections`.

---

### Task 9: Verification and docs

- [ ] **Step 1:** superpowers:verification-before-completion: run the full test suite and ruff, load both pages in a browser with the network panel open and confirm zero requests to external hosts and zero CSP violations in the console.
- [ ] **Step 2:** Run the `no-secrets` compliance grep from `.claude/rules/python/no-secrets.md` against the changed files (expect empty).
- [ ] **Step 3:** code-reviewer on the changed files; security-reviewer is not required (no creds, auth, webhook or mutation logic changed) but confirm no JS changed beyond `section_index.js`.
- [ ] **Step 4:** doc-updater: update `docs/FR/_pipeline_status.md` (REVIEW, not pushed) and `docs/memory/component_registry.md` (new static assets), and append any non-obvious finding to `docs/memory/error_learnings.md`.
- [ ] **Step 5:** Ask the owner for explicit approval before any `git push`; Vercel auto-deploys from `main`.

---

## Self-Review

**Spec coverage:** Section 1 (tokens, fonts, CSP-safe, AA contrast) → Task 1, 6, 8. Section 2 (settings layout, login, credentials, knowledge, controls, activity, no JS logic change) → Tasks 7-8. Section 3 (chats three panes, thread list, bubbles, order panel, stable hooks) → Tasks 3-5 plus hook test in Task 2. Section 4 (build order, hook test, browser widths, contrast, risks) → Tasks 0, 2, 6, 9. Out of scope items are not planned.

**Deviation from the spec, deliberate:** the spec build order listed fonts/settings first; the owner chose chats first, so settings moved to Tasks 7-8. The unsaved-changes marker is conditional on existing JS state tracking, since the spec forbids JS logic changes.

**Type/name consistency:** token names (`--c-*`, `--font-*`, `--r-*`) and component classes defined in Task 1 are the only ones used later; `CHATS_IDS` / `INDEX_IDS` defined in Task 2 and referenced in Tasks 7-8.
