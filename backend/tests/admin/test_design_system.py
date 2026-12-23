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
    assert 'src="brand-mark.png"' in html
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
    assert "#order-panel h3" in css and "var(--font-display)" in css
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
