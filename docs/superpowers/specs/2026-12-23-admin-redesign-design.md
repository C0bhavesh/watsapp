# Admin Panel Redesign — Design Spec

Date: 2026-12-23 · Owner-directed (Bhavesh, sole decision-maker) · Status: design approved, build ON HOLD until the pending admin branches merge.

## Goal
Redesign both admin pages (`index.html` settings, `chats.html` inbox) with an editorial, Thetavas-brand-led look, built on a shared design-token foundation. Desktop-first (owner/support on desktop). Visual and markup work only.

## Decisions (owner-approved)
- Scope: full redesign of both pages.
- Approach: **A + token foundation** — editorial brand shell (nav, headings, settings, empty states) with a dense, calm workspace on the chats page.
- Sequencing: design and plan now; **build after** `feat/admin-order-actions`, `feat/admin-exchange-button` and `feat/admin-edit-order-details` are merged to `main` (all three edit `chats.js`/`chats.html`).
- Direction: editorial / brand-led, light theme. No dark theme, no mobile-first layouts in this pass.

## Brand source
From the storefront theme (`D:\TAVAS Website`):
- Primary burgundy `#63182F`, secondary dusty rose `#8A5F5A`, tertiary gold `#B08D57`
- Page background cream `#EDE2D0`, surface `#F7F1EA`, body text `#3D2F2A`, line `rgba(61,47,42,.12)`
- Font: Inter. Logos: `Tavas-logo*.png`, `bag logo.png`.

## Section 1 — Foundation
- New `static/tokens.css` (colour, type, spacing, radius, shadow) and `static/base.css` (buttons, inputs, cards, tabs, badges, tables, toasts, modals), linked from both pages. Inline `<style>` blocks and inline `style=` attributes are removed.
- Burgundy = actions/active/headings; gold = accents and focus rings only; cream = page; surface = cards/panes.
- Semantic success/warning/danger tones tuned so errors are not confused with the brand burgundy.
- Type: self-hosted serif display (Fraunces variable) for titles and section headings; Inter for all UI.
- Every text/background pair checked against WCAG AA.
- **CSP:** admin CSP is `default-src 'self'; style-src 'self' 'unsafe-inline'` (`backend/app/admin/router.py`). Fonts must be self-hosted woff2 in `static/`; no CDN. Inline styles are removed but the CSP is left unchanged.

## Section 2 — Settings page (`index.html`)
- Two-column layout: sticky section index (logo, Credentials, LLM, Knowledge, Pincode aliases, Controls, Activity; highlights current section) + sections in surface cards under serif headings with one-line descriptions.
- Login: centred card on cream, logo, serif title, inline error.
- Credentials: keep "•••• configured" (never plaintext); status badge (configured / not set / error); danger style plus confirm for clears.
- Knowledge: underlined editorial tabs, roomy textarea, monospace for JSON kinds, "unsaved changes" marker.
- Operational controls (incl. send_mode kill switch): large labelled toggles with state in words; kill switch in its own warning-toned card.
- Activity: compact sticky-header tables, status badges, monospace truncated ids with full value on hover.
- No `admin.js` logic change; ids that it uses stay stable.

## Section 3 — Chats page (`chats.html`)
- Three fixed-height panes, each scrolling independently: thread list (~340px), conversation (flex), order details (~360px). Slim top bar: logo, link to Settings, sign-out.
- Thread list: initials avatar (rose tint), semibold name/phone, one-line preview, time; unread = burgundy dot + heavier weight; "No more AI" / handoff badges; pill filter chips (active = burgundy); Template dropdown kept. Existing polling and `document.hidden` guard unchanged.
- Conversation: header (customer, phone, mute toggle); customer bubbles = surface, bot = soft burgundy tint, admin/manual = gold-edged; template messages keep fidelity rendering with a small serif "Template" label; date dividers; pinned composer with a labelled template-picker button.
- Order panel: serif subheadings (Order, Fulfillment Details, Items, Payment); COD balance due shown prominently **only** when the server sends the pre-decided field (money-gating logic stays in Python); grouped actions (Edit, Dispatch, Cancel, Mark as paid, Start exchange); Cancel uses the danger style and its existing confirm; calm empty state.
- Constraint: all `id`, `data-*` and class hooks used by `chats.js` and the order-action scripts stay stable. The merged branches' buttons and modals are built on the new `.btn` / `.modal` / `.badge` components.

## Section 4 — Delivery, testing, risk
Build order (each step shippable), on its own branch/worktree, code written by the `developer` agent:
1. Self-host fonts; add `tokens.css`, `base.css`.
2. Reskin login and settings page.
3. Reskin chats shell and thread list.
4. Reskin conversation pane and bubbles.
5. Reskin order panel and modals (including merged-branch markup).
6. Accessibility and responsive pass.

Testing:
- Existing admin tests stay green.
- New test asserting the DOM ids and `data-*` hooks that the JS depends on still exist in both HTML files.
- Browser check at 1280, 1440, 1920 and ~900px widths.
- WCAG AA contrast check on all text/background pairs.

Risks:
- Asset blocked by CSP — mitigated by self-hosting everything.
- Merge conflicts — mitigated by sequencing.
- Font weight on cold load — subset fonts, `font-display: swap`.
- Scope creep — no new features, backend change, schema change or deploy-config change; no mobile or dark theme this pass.

## Out of scope
New admin features, backend/API changes, migrations, deploy config, dark theme, mobile-first layouts.
