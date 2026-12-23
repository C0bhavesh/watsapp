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


def test_chats_page_has_brand_mark_and_no_whatsapp_green(client: TestClient) -> None:
    html = client.get("/admin/ui/chats.html").text
    css = client.get("/admin/ui/chats.css").text.lower()
    assert 'src="brand-mark.png"' in html
    # Only the shell/thread-list rules (before #chat-pane) are restyled so far;
    # conversation-pane and order-panel rules are migrated in Tasks 4-5.
    assert "#00a884" not in css.split("#chat-pane", 1)[0]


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
