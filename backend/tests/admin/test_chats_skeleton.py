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


def test_app_bar_links_and_no_inline_script_or_style_block(client: TestClient) -> None:
    html = _html(client)
    assert 'href="/admin/ui/"' in html
    assert "<style>" not in html
    assert not re.search(r"<script(?![^>]*\ssrc=)[^>]*>", html)
    assert "Sign out" not in html


BAR_IDS = (
    "chat-header-phone chat-header-number bar-order bar-order-name bar-pay bar-amount "
    "bar-dots bar-stage bar-more bar-more-menu bar-primary chat-header-actions "
    "no-ai-indicator no-more-ai-btn resume-ai-btn"
).split()


def test_header_bar_markup(client: TestClient) -> None:
    html = _html(client)
    assert [i for i in BAR_IDS if f'id="{i}"' not in html] == []
    start = html.index('id="bar-more-menu"')
    end = html.index("</div>", start)
    menu = html[start:end]
    assert 'id="no-more-ai-btn"' in menu and 'id="resume-ai-btn"' in menu


def test_header_bar_is_labelled_region_and_primary_is_hidden_by_default(
    client: TestClient,
) -> None:
    html = _html(client)
    assert 'id="chat-header"' in html and 'aria-label="Customer and order"' in html
    assert re.search(r'id="bar-primary"[^>]*\bhidden\b', html)


def test_order_body_starts_hidden(client: TestClient) -> None:
    assert re.search(r'id="order-body"[^>]*\bhidden\b', _html(client))


def test_header_bar_lives_inside_app_bar_after_the_nav(client: TestClient) -> None:
    html = _html(client)
    bar_start = html.index('<header id="app-bar">')
    bar_end = html.index("</header>", bar_start)
    bar = html[bar_start:bar_end]
    assert bar.index("<img") < bar.index("<nav") < bar.index('id="chat-header"')
    assert 'aria-label="Customer and order"' in bar
    assert "Settings" in bar and 'id="bar-primary"' in bar


def test_chats_grid_has_no_separate_header_row(client: TestClient) -> None:
    css = re.sub(r"/\*.*?\*/", "", client.get("/admin/ui/chats.css").text, flags=re.S)
    assert re.search(r"grid-template-rows:\s*64px minmax\(0, 1fr\)", css)
    assert "grid-row: 3" not in css and "span 2" not in css
