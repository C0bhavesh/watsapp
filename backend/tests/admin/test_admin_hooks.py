import re

import pytest
from fastapi.testclient import TestClient

CHATS_IDS = (
    "app chat-empty chat-header chat-header-actions chat-header-phone chat-messages chat-pane "
    "emoji-btn emoji-popup list-status load-older-btn no-ai-indicator no-more-ai-btn "
    "order-cancel order-customer order-detail order-empty order-exchange order-exchange-start "
    "order-fulfil order-items-edit order-number order-paid order-panel order-products "
    "order-return order-select order-tags refresh-btn reply-bar reply-input reply-send-btn "
    "reply-status resume-ai-btn template-btn template-dialog template-dialog-body "
    "template-dialog-close template-dialog-header template-dialog-inner thread-filters thread-list "
    "thread-list-header thread-list-pane thread-search thread-status "
    "app-bar queue-toolbar order-next-step order-pick order-body order-tabs "
    "tabbtn-customer tabbtn-items tabbtn-fulfilment tabbtn-tags "
    "tab-customer tab-items tab-fulfilment tab-tags "
    "chat-header-number bar-order bar-order-name bar-pay bar-amount bar-dots bar-stage "
    "bar-more bar-more-menu bar-primary"
).split()

INDEX_IDS = (
    "alias-add alias-card alias-key alias-name alias-scope alias-status alias-table biz-fields "
    "biz-note biz-save biz-status bv-content bv-save bv-status c-allowlist c-backup-model "
    "c-base-url c-delayed-days c-language c-owner-alert c-push-policy c-retention "
    "c-return-button c-rv-amount "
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
def test_page_links_design_system_and_has_no_inline_style_block(
    client: TestClient, page: str
) -> None:
    html = client.get(f"/admin/ui/{page}").text
    assert 'href="tokens.css"' in html
    assert 'href="base.css"' in html
    assert "<style>" not in html


def test_settings_page_links_admin_css_and_has_no_inline_style_attribute(
    client: TestClient,
) -> None:
    html = client.get("/admin/ui/").text
    assert 'href="admin.css"' in html
    assert not re.search(r"\sstyle=", html)


def test_settings_page_has_section_index_linking_every_card(client: TestClient) -> None:
    html = client.get("/admin/ui/").text
    assert '<nav class="section-index"' in html
    for card in (
        "shopify-card wa-card llm-card knowledge-card alias-card controls-card views-card"
    ).split():
        assert f'href="#{card}"' in html
        assert f'id="{card}"' in html
    assert html.count('class="card-desc"') == 7


def test_settings_page_uses_dark_brand_mark_with_dimensions(client: TestClient) -> None:
    html = client.get("/admin/ui/").text
    assert html.count('src="brand-mark-dark.png"') == 2
    assert 'src="brand-mark.png"' not in html
    assert client.get("/admin/ui/brand-mark-dark.png").status_code == 200


def test_section_index_script_is_served_and_registered(client: TestClient) -> None:
    assert 'src="section_index.js"' in client.get("/admin/ui/").text
    r = client.get("/admin/ui/section_index.js")
    assert r.status_code == 200
    js = r.text
    assert "IntersectionObserver" in js
    assert "fetch(" not in js and "XMLHttpRequest" not in js


def test_admin_css_keeps_js_toggled_classes_and_visible_focus(client: TestClient) -> None:
    css = client.get("/admin/ui/admin.css").text
    for sel in (
        ".screen.active",
        ".badge.on",
        ".status.ok",
        ".status.err",
        ".status.warn",
        ".tabs button.active",
        ".kn-pane.active",
        "button.small",
        ".row-size",
        ".section-index a.active",
    ):
        assert sel in css
    assert "outline: none" not in css and "outline:none" not in css
    assert "prefers-reduced-motion" in css


def test_settings_sections_are_restyled(client: TestClient) -> None:
    html = client.get("/admin/ui/").text
    css = client.get("/admin/ui/admin.css").text
    # kill switch is wrapped in a warning container; the select keeps its id
    assert re.search(
        r'<div class="kill-switch">\s*<div class="field"><label for="c-send-mode"', html
    )
    assert 'id="c-send-mode"' in html
    assert html.count('class="sub-heading"') >= 6
    assert ".kill-switch" in css and "border-left: 4px solid var(--c-warn)" in css
    assert "min-height: 220px" in css
    assert "#bv-content" in css and "ui-monospace" in css
    # long outbox ids/errors wrap fully (no hover-only reveal, no ellipsis, no layout shift)
    assert "overflow-wrap: anywhere" in css and "max-width: 22ch" in css
    assert "text-overflow" not in css and "14ch" not in css
    assert ":hover { max-width" not in css and "td:nth-child(1):hover" not in css
    assert html.count("scroll-activity") == 2  # max-height only on the two activity tables
    assert ".scroll-activity { max-height" in css and ".scroll { overflow: auto; }" in css
    assert 'class="skip-link" href="#main-content"' in html and 'id="main-content"' in html
    assert "auto-fill" in css  # size-chart rows wrap instead of overflowing


def test_section_index_band_reaches_short_last_card(client: TestClient) -> None:
    js = client.get("/admin/ui/section_index.js").text
    assert '"-15% 0px -50% 0px"' in js
