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


@pytest.mark.parametrize("path", ["tokens.css", "base.css", "chats.css", "admin.css"])
def test_css_has_no_external_urls(client: TestClient, path: str) -> None:
    css = client.get(f"/admin/ui/{path}").text
    assert not re.search(r"https?://|//fonts\.", css)


LEGACY_PALETTE = (
    "#00a884",
    "#8fd3c4",
    "#d9fdd3",
    "#efeae2",
    "#f0f2f5",
    "#53bdeb",
    "#111b21",
    "#667781",
    "#3b4a54",
    "#e9edef",
    "#d1d7db",
    "#8696a0",
    "#b00020",
    "#00855f",
    "#dc2626",
)


def test_chats_page_has_brand_mark_and_no_whatsapp_green(client: TestClient) -> None:
    html = client.get("/admin/ui/chats.html").text
    css = client.get("/admin/ui/chats.css").text.lower()
    assert 'src="brand-mark-dark.png"' in html
    for legacy in LEGACY_PALETTE:
        assert legacy not in css


def _conversation_pane_css(client: TestClient) -> str:
    css = client.get("/admin/ui/chats.css").text
    return css.split("#chat-pane", 1)[1].split("#order-panel", 1)[0].lower()


def test_bubble_selectors_survive_restyle(client: TestClient) -> None:
    css = client.get("/admin/ui/chats.css").text
    for sel in (
        ".bubble-in",
        ".bubble-out",
        ".bubble-label",
        ".date-divider",
        ".tmpl-button",
        ".delivery-mark-read",
        "#reply-bar",
        "#template-dialog-inner",
    ):
        assert sel in css


def test_conversation_pane_uses_brand_not_whatsapp_palette(client: TestClient) -> None:
    pane = _conversation_pane_css(client)
    for legacy in ("#00a884", "#8fd3c4", "#d9fdd3", "#efeae2", "#f0f2f5", "#53bdeb"):
        assert legacy not in pane
    assert "var(--c-bg)" in pane
    assert "var(--font-display)" in pane


def _rule_body(css: str, selector_prefix: str) -> str:
    for block in css.split("}"):
        head, _, body = block.partition("{")
        if head.strip().startswith(selector_prefix) or selector_prefix in [
            h.strip() for h in head.split(",")
        ]:
            return body
    raise AssertionError(selector_prefix)


def test_read_tick_differs_from_delivered_by_more_than_colour(client: TestClient) -> None:
    css = client.get("/admin/ui/chats.css").text
    read = _rule_body(css, ".delivery-mark-read")
    delivered = _rule_body(css, ".delivery-mark-delivered")
    assert "font-weight: 700" in read
    assert "font-weight: 400" in delivered
    assert "opacity: .65" in delivered
    assert ".bubble-out .delivery-mark-delivered" not in css


def test_order_panel_uses_serif_headings(client: TestClient) -> None:
    css = client.get("/admin/ui/chats.css").text
    assert "#order-number" in css and "var(--font-display)" in css
    assert ".oe-section-head" in css and ".oe-status.oe-error" in css


def _rule_for(css: str, selector: str) -> str:
    """Body of the rule whose selector list is exactly `selector`."""
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    for block in css.split("}"):
        head, _, body = block.partition("{")
        if head.strip() == selector:
            return body
    raise AssertionError(selector)


def test_section_head_aligns_button_on_heading_baseline(client: TestClient) -> None:
    body = _rule_for(client.get("/admin/ui/chats.css").text, ".oe-section-head")
    assert "justify-content: space-between" in body and "align-items: baseline" in body


def test_cancel_order_confirm_is_danger_styled(client: TestClient) -> None:
    body = _rule_for(client.get("/admin/ui/chats.css").text, "#order-cancel .oe-save-btn")
    assert "var(--c-danger)" in body


def test_chats_js_marks_admin_sent_bubbles(client: TestClient) -> None:
    js = client.get("/admin/ui/chats.js").text
    assert re.search(r'entry\.sender === "admin"\) div\.classList\.add\("bubble-admin"\)', js)


def test_admin_bubble_has_gold_edge_and_readable_label(client: TestClient) -> None:
    css = client.get("/admin/ui/chats.css").text
    assert "border-left: 3px solid var(--c-gold)" in _rule_for(css, ".bubble-admin")
    assert "var(--c-gold-text)" in _rule_for(css, ".bubble-out.bubble-admin .bubble-label")
    assert re.search(r"--c-gold-text:\s*#[0-9a-f]{6}", client.get("/admin/ui/tokens.css").text)


def _token(client: TestClient, name: str) -> str:
    css = client.get("/admin/ui/tokens.css").text
    m = re.search(rf"{re.escape(name)}:\s*(#[0-9a-fA-F]{{6}})", css)
    assert m, name
    return m.group(1).lower()


def _luminance(hex_colour: str) -> float:
    channels = [int(hex_colour[i : i + 2], 16) / 255 for i in (1, 3, 5)]
    r, g, b = (c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in channels)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def _contrast(a: str, b: str) -> float:
    hi, lo = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


@pytest.mark.parametrize("token", ["--c-focus", "--c-input-border"])
def test_non_text_indicator_tokens_reach_3_to_1(client: TestClient, token: str) -> None:
    colour = _token(client, token)
    for surface in ("--c-bg", "--c-surface"):
        assert _contrast(colour, _token(client, surface)) >= 3.0
    assert _contrast(colour, "#ffffff") >= 3.0


def test_focus_ring_is_not_decorative_gold(client: TestClient) -> None:
    assert _token(client, "--c-focus") != _token(client, "--c-gold")


def test_form_controls_use_input_border_token(client: TestClient) -> None:
    base = client.get("/admin/ui/base.css").text
    assert "var(--c-input-border)" in _rule_for(base, "input, select, textarea")
    chats = client.get("/admin/ui/chats.css").text
    for sel in ("#reply-input", ".template-order-select", ".template-field-row input"):
        assert "var(--c-input-border)" in _rule_for(chats, sel)


def test_thread_search_focus_underline_uses_focus_token(client: TestClient) -> None:
    css = client.get("/admin/ui/chats.css").text
    assert "var(--c-focus)" in _rule_for(css, "#thread-search:focus-visible")
    assert "var(--c-gold)" not in _rule_for(css, "#thread-search:focus-visible")


def test_narrow_viewport_media_query_shrinks_side_panes(client: TestClient) -> None:
    css = re.sub(r"/\*.*?\*/", "", client.get("/admin/ui/chats.css").text, flags=re.S)
    m = re.search(r"@media \(max-width: 1100px\)\s*\{(.*)\}\s*$", css, flags=re.S)
    assert m
    body = m.group(1)
    assert "#thread-list-pane" not in body  # column widths live in the grid, see 1180px rule
    assert re.search(
        r"@media \(max-width: 1180px\)\s*\{\s*#app\s*\{\s*grid-template-columns:"
        r"\s*290px minmax\(0, 1fr\) 320px",
        css,
    )


def test_base_inputs_keep_a_visible_focus_ring(client: TestClient) -> None:
    css = re.sub(r"/\*.*?\*/", "", client.get("/admin/ui/base.css").text, flags=re.S)
    assert "outline: none" not in css
    ring = _rule_for(css, "input:focus-visible, select:focus-visible, textarea:focus-visible")
    assert "outline: 2px solid var(--c-focus)" in ring


def test_chats_css_never_removes_outline_without_replacement(client: TestClient) -> None:
    css = re.sub(r"/\*.*?\*/", "", client.get("/admin/ui/chats.css").text, flags=re.S)
    assert "outline: none" in _rule_for(css, "#thread-search")  # replaced by inset underline
    assert "inset 0 -2px 0 var(--c-focus)" in _rule_for(css, "#thread-search:focus-visible")


def test_action_section_heads_have_gap_to_content(client: TestClient) -> None:
    css = re.sub(r"/\*.*?\*/", "", client.get("/admin/ui/chats.css").text, flags=re.S)
    for block in css.split("}"):
        head, _, body = block.partition("{")
        if "#order-fulfil .oe-section-head" in head:
            for sel in ("#order-paid", "#order-cancel"):
                assert f"{sel} .oe-section-head" in head
            assert "margin-bottom: var(--s-3)" in body
            return
    raise AssertionError("no spacing rule for fulfil/paid/cancel heads")


def test_danger_hover_colour_lives_only_in_tokens(client: TestClient) -> None:
    assert _token(client, "--c-danger-hover") == "#861f19"
    for path in ("base.css", "chats.css", "admin.css"):
        assert "#861f19" not in client.get(f"/admin/ui/{path}").text.lower()
    assert "var(--c-danger-hover)" in client.get("/admin/ui/base.css").text
    assert "var(--c-danger-hover)" in client.get("/admin/ui/chats.css").text


def test_every_knowledge_tab_button_carries_the_data_kind_admin_js_reads(
    client: TestClient,
) -> None:
    js = client.get("/admin/ui/admin.js").text
    html = client.get("/admin/ui/index.html").text
    assert '"pane-" + btn.dataset.kind' in js
    tabs = re.search(r'<div class="tabs">(.*?)</div>', html, flags=re.S)
    assert tabs
    buttons = re.findall(r"<button\b[^>]*>", tabs.group(1))
    assert buttons
    for tag in buttons:
        m = re.search(r'data-kind="([a-z_]+)"', tag)
        assert m, tag
        assert f'id="pane-{m.group(1)}"' in html
