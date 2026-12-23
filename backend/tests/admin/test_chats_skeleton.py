"""Skeleton of the redesigned chats page: ids, tab wiring, scripts, CSP-safe markup."""

import re

from fastapi.testclient import TestClient

NEW_IDS = (
    "app-bar queue-toolbar order-next-step order-pick order-body order-tabs "
    "tabbtn-customer tabbtn-items tabbtn-fulfilment tabbtn-tags "
    "tab-customer tab-items tab-fulfilment tab-tags"
).split()

TAB_CONTENT = {
    "tab-customer": ["order-customer"],
    "tab-items": ["order-products", "order-items-edit"],
    "tab-fulfilment": [
        "order-detail",
        "order-fulfil",
        "order-paid",
        "order-exchange",
        "order-exchange-start",
        "order-return",
        "order-cancel",
    ],
    "tab-tags": ["order-tags"],
}


def _html(client: TestClient) -> str:
    return client.get("/admin/ui/chats.html").text


def test_new_skeleton_ids_present(client: TestClient) -> None:
    html = _html(client)
    assert [i for i in NEW_IDS if f'id="{i}"' not in html] == []


def test_each_tab_panel_contains_its_existing_sections(client: TestClient) -> None:
    html = _html(client)
    for panel, ids in TAB_CONTENT.items():
        start = html.index(f'id="{panel}"')
        nxt = html.find('role="tabpanel"', html.index(">", start))
        end = nxt if nxt != -1 else html.index("<script", start)
        chunk = html[start:end]
        for i in ids:
            assert f'id="{i}"' in chunk, (panel, i)


def test_tabs_are_aria_tabs(client: TestClient) -> None:
    html = _html(client)
    assert html.count('role="tab"') == 4
    assert html.count('role="tabpanel"') == 4
    assert 'role="tablist"' in html


def test_new_scripts_load_before_chats_js(client: TestClient) -> None:
    html = _html(client)
    order = [
        html.index(f'src="{s}"')
        for s in ("chat_state.js", "order_tabs.js", "chat_bar.js", "chats.js")
    ]
    assert order == sorted(order)
    for s in ("chat_state.js", "order_tabs.js", "chat_bar.js"):
        assert client.get(f"/admin/ui/{s}").status_code == 200


def test_page_has_no_inline_script_or_style_block(client: TestClient) -> None:
    html = _html(client)
    assert "<style>" not in html
    assert not re.search(r"<script(?![^>]*\ssrc=)[^>]*>", html)
    assert "Sign out" not in html


BAR_IDS = (
    "chat-header-phone chat-header-number bar-order bar-order-name bar-pay bar-amount "
    "bar-dots bar-stage bar-ai chat-header-actions no-more-ai-btn resume-ai-btn"
).split()


def test_header_bar_markup(client: TestClient) -> None:
    html = _html(client)
    assert [i for i in BAR_IDS if f'id="{i}"' not in html] == []
    pane = html[html.index('id="chat-pane"') : html.index('id="order-panel"')]
    header = pane[pane.index('id="chat-header"') : pane.index('id="chat-messages"')]
    ai = header[header.index('id="bar-ai"') :]
    assert ai.index('id="no-more-ai-btn"') < ai.index('id="resume-ai-btn"')  # No AI above Resume AI
    reply = pane[pane.index('id="reply-bar"') : pane.index('id="template-dialog"')]
    assert "-ai-btn" not in reply and 'id="ai-controls"' not in reply
    assert 'id="bar-primary"' not in html and 'id="no-ai-indicator"' not in html
    assert "bar-more" not in html


def test_header_bar_is_labelled_region_and_ai_buttons_start_hidden(
    client: TestClient,
) -> None:
    html = _html(client)
    assert 'id="chat-header"' in html and 'aria-label="Customer and order"' in html
    assert re.search(r'id="bar-ai"[^>]*\bhidden\b', html)


def test_queue_column_has_no_heading_row_or_refresh_button(client: TestClient) -> None:
    html = _html(client)
    js = client.get("/admin/ui/chats.js").text
    assert "Conversations" not in html and 'id="refresh-btn"' not in html
    assert "refresh-btn" not in js and "refreshFirstPage" not in js


def test_order_body_starts_hidden(client: TestClient) -> None:
    assert re.search(r'id="order-body"[^>]*\bhidden\b', _html(client))


def test_logo_sits_in_left_column_and_bar_tops_the_chat_pane(client: TestClient) -> None:
    html = _html(client)
    bar = html[html.index('<header id="app-bar">') : html.index("</header>")]
    assert "<img" in bar and "<nav" not in bar and "<a " not in bar
    assert 'id="chat-header"' not in bar
    pane = html[html.index('id="chat-pane"') : html.index('id="order-panel"')]
    assert pane.index('id="chat-header"') < pane.index('id="chat-messages"')
    assert 'aria-label="Customer and order"' in pane and 'id="bar-ai"' in pane
    order = [html.index(m) for m in ('id="app-bar"', 'id="queue-toolbar"', 'id="chat-header"',
             'id="no-more-ai-btn"', 'id="resume-ai-btn"', 'id="chat-messages"',
             'id="reply-input"', 'id="order-panel"')]
    assert order == sorted(order)


def test_chats_columns_run_full_height_and_scrollbars_are_slim(client: TestClient) -> None:
    css = re.sub(r"/\*.*?\*/", "", client.get("/admin/ui/chats.css").text, flags=re.S)
    assert re.search(r"#chat-pane \{[^}]*grid-row:\s*1 / -1", css)
    assert re.search(r"#order-panel \{[^}]*grid-row:\s*1 / -1", css)
    assert re.search(r"#app-bar \{[^}]*grid-column:\s*1;", css)
    assert re.search(r"::-webkit-scrollbar-button \{[^}]*display:\s*none", css)
    assert re.search(r"::-webkit-scrollbar \{[^}]*width:\s*6px", css)
    assert not re.search(r"(?<!\{\s)scrollbar-width", css.split("@supports")[0])


def test_filter_row_is_two_chips_plus_two_dropdowns(client: TestClient) -> None:
    js = client.get("/admin/ui/chats.js").text
    css = re.sub(r"/\*.*?\*/", "", client.get("/admin/ui/chats.css").text, flags=re.S)
    assert 'const CHIP_FILTER_IDS = ["all", "unread"];' in js
    assert 'setAttribute("aria-label", "More filters")' in js
    assert 'setAttribute("aria-label", "Template")' in js
    assert re.search(r"#thread-filters \{[^}]*flex-wrap:\s*nowrap", css)
