# Admin Panel Template Fidelity — Design

Date: 2026-12-02. Status: design approved by owner (Bhavesh), including saving the product photo address
on new template sends.
Scope: piece 3 of the owner's chat-quality request. Pieces 1-2 (arrival-time storage, burst batching) are
in `2026-12-02-message-batching-design.md`.

## Problem

In the admin chat view a "TEMPLATE SENT" bubble shows a one-line approximation of the message
(`_TEMPLATE_MESSAGE_TEMPLATES` in `app/admin/router.py`), written by hand because Meta's approved copy
was never stored. The customer sees the real template: separate paragraphs, bold words, emoji, a product
photo header (`cod_confirmation`, `prepaid_order`) and quick-reply buttons (`Confirm Order` /
`Cancel Order`). Unmapped or retired templates (e.g. `order_confirmation_cod`, 68 sends, no longer in Meta's
list) show the raw `template -> a, b, c` fallback. Line breaks are also collapsed for every bubble.

## Goals

- The owner sees what the customer sees: the real approved body text with the real values filled in,
  line breaks, WhatsApp formatting (`*bold*`, `_italic_`, `~strike~`, ``` `mono` ```), header, footer,
  buttons.
- Customer/Shopify-supplied values are never interpreted as HTML or markup that could inject content.
- If Meta data is unavailable, the panel degrades to today's behavior and never errors.

## Non-goals

Editing templates, previewing unsent templates, rendering for languages not sent, WhatsApp Web pixel
perfection, changing what is sent to customers.

## Design

### 1. Template catalog (source of truth = Meta)

- New module `app/channels/whatsapp_templates.py` (Meta adapter): `fetch_template_catalog(http, cfg)` calls
  `GET /{api_version}/{waba_id}/message_templates?fields=name,language,status,components&limit=100`
  (following `paging.next` up to a sane cap) with a short timeout and the standard token redaction, and
  returns a pure data structure: `{name: {language: TemplateDef}}` where `TemplateDef` holds `body` text,
  `header_format` (`TEXT|IMAGE|VIDEO|DOCUMENT|None`), `header_text`, `footer`, `buttons` (labels only), and
  `named_params` (ordered list, empty for positional templates). Only `APPROVED` templates are kept.
- Cache in `app_config` as plain JSON under key `admin:template_catalog` (no secrets in it) together with a
  `fetched_at` timestamp. Refresh when the key is missing, older than 6 hours, or a requested template is
  not in it (at most once per hour for misses, to bound Graph calls). A refresh failure keeps serving the
  stale cache and logs the exception TYPE only. A manual `POST /admin/templates/refresh` (admin-authed)
  forces a refresh.

### 2. Rendering (server side, pure functions in `app/admin/template_render.py`)

`render_template_message(catalog, payload_json) -> RenderedTemplate | None`:
- Reads `template`, `language`, `body_params` (list for positional, dict for named) and optional
  `header_image_url` from the stored outbound payload.
- Substitutes `{{1}}..{{n}}` / `{{name}}` into the real body text. Unfilled or extra placeholders degrade
  (left as-is), never raise. Each substituted value is capped (existing 200 chars) and has any
  WhatsApp-markup control characters neutralized so a value cannot alter the formatting of the message.
- Returns `{text, header: {format, text, image_url}, footer, buttons}`. Returns `None` when the template is
  unknown, so the caller falls back to the existing reconstruction (`_template_message_text`).
- `get_conversation_thread` adds these fields to `template_sent` entries (additive; `text` stays populated
  with the plain fallback/body so older clients keep working).

### 3. Header photo (no send-path change needed)

- CORRECTION found while planning: `shopify_webhook.py` already resolves the product photo at ingest time
  and stores it in `outbound_messages.payload_json` under the key `image_url` (the key
  `outbox_drain.parse_payload` reads). No change to what is persisted or sent. The renderer reads
  `image_url` (falling back to `header_image_url`). Rows where the Shopify lookup failed, and admin-resend
  sends (which never send a header), have no key and show a "Product photo" placeholder.
- The panel renders the image only if the URL is `https` and its host is a Shopify CDN host
  (`cdn.shopify.com` or a `*.shopify.com` / `*.shopifycdn.com` host); otherwise the placeholder. The `<img>`
  uses `referrerpolicy="no-referrer"` and `loading="lazy"`.
- The admin page's Content-Security-Policy (`AdminSecurityHeadersMiddleware`) is `default-src 'self'`
  with no `img-src`, which blocks CDN images. Showing the real photo needs
  `img-src 'self' https://*.shopify.com https://*.shopifycdn.com` plus an updated pinned CSP assertion in
  `tests/admin/test_security_headers.py`. STATUS: this security-header change is PENDING explicit owner
  approval; the plan's frontend task must not run until the owner approves it (otherwise the panel keeps
  the placeholder and the CSP stays untouched).

### 4. Frontend (`app/admin/static/chats.js`, `chats.html`)

- New `renderWhatsAppText(container, text)` that tokenizes WhatsApp formatting and builds DOM nodes
  (`strong`, `em`, `s`, `code`, text nodes). NEVER `innerHTML` with message content.
- Bubble text uses `white-space: pre-wrap` so line breaks and blank lines render for every bubble type
  (template, AI reply, customer message).
- Template bubbles show the header block (image or placeholder, or header text), the formatted body, the
  footer in small grey text, and buttons as outlined pill labels below the bubble (read-only).
- `template_sent` entries without the new fields behave exactly as today.

## Error handling

- Catalog fetch/parse errors: serve stale cache or fall back to the existing text; never 500 the thread.
- Malformed `payload_json` or odd param shapes: `render_template_message` returns `None` (fallback).
- Everything in the thread endpoint stays inside its existing try/except posture.

## Security

- The catalog fetch uses the stored WhatsApp token via `load_whatsapp_config`; the token is never logged
  or returned; Meta error text goes through the existing `_safe_error` style redaction.
- All customer/Shopify-origin values are rendered as text nodes (frontend) after server-side length caps and
  markup neutralization; image URLs are https + CDN-host allowlisted. No new unauthenticated endpoint
  (`/admin/templates/refresh` is admin-authed like the rest of `/admin`).
- The cached catalog contains only template wording (no customer data, no secrets).

## Testing

- `fetch_template_catalog`: parses Meta's response shape (positional and named placeholders, IMAGE header,
  buttons, footer), keeps only APPROVED, handles paging, redacts the token on errors (MockTransport).
- `render_template_message`: positional and named substitution, missing/extra params, value capping and
  markup neutralization, unknown template -> None, header/footer/buttons passthrough, hostile values
  (`<script>`, `*x*`, newlines) stay inert.
- Thread endpoint: template_sent entries carry the rendered fields; fallback when catalog empty; stale
  cache served when Meta fails; refresh endpoint requires admin auth.
- Outbox send path: `header_image_url` is persisted for https links and omitted otherwise; existing sends
  and dedupe unchanged.
- Frontend: a small pure-JS tokenizer test (or Node-less DOM test) for `*bold*`, `_italic_`, `~strike~`,
  nesting, unmatched markers, and text-node (non-HTML) output.

## Rollout

Additive only: no migration (uses `app_config`), no schema change. Deploy, open a thread containing
shipped/delivered/COD templates, compare with the customer's phone; trigger the refresh endpoint once to
prime the cache. Rollback: redeploy the previous commit.
