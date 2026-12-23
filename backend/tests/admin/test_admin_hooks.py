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


@pytest.mark.parametrize(
    "page",
    [
        "chats.html",
        pytest.param(
            "",
            marks=pytest.mark.xfail(reason="settings page migrated in Task 8", strict=True),
        ),
    ],
)
def test_page_links_design_system_and_has_no_inline_style_block(
    client: TestClient, page: str
) -> None:
    html = client.get(f"/admin/ui/{page}").text
    assert 'href="tokens.css"' in html
    assert 'href="base.css"' in html
    assert "<style>" not in html
