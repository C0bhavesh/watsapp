import asyncio
import json
import time
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app.admin.controls import AdminControls
from app.channels.shopify_orders import order_from_webhook_payload
from app.deps import get_container
from app.store.base import MappingUpsert, OutboundDraft


def login(client: TestClient) -> None:
    r = client.post("/admin/login", json={"password": "test-admin-pass"})
    assert r.status_code == 200, r.text


def _ingest_one(order_gid: str) -> None:
    mapping = MappingUpsert(
        order_gid=order_gid,
        order_name="tavas1001",
        order_number_int=1001,
        phone_e164="+919999999999",
        customer_name="Test",
        email="t@example.com",
        language="en",
        financial_status_at_create="pending",
        is_cod=True,
    )
    outbound = OutboundDraft(
        dedupe_key=f"order_created:{order_gid}",
        kind="order_confirmation",
        phone_e164="+919999999999",
        payload_json="{}",
    )
    asyncio.run(
        get_container().ingest.ingest_order_created(
            "wh-1-" + order_gid, "orders/create", mapping, outbound
        )
    )


def test_views_require_auth(client: TestClient) -> None:
    assert client.get("/admin/mappings").status_code == 401
    assert client.get("/admin/outbox").status_code == 401


def test_mappings_and_outbox_views(client: TestClient) -> None:
    login(client)
    _ingest_one("gid://shopify/Order/1")
    _ingest_one("gid://shopify/Order/2")
    m = client.get("/admin/mappings")
    assert m.status_code == 200
    rows = m.json()
    assert len(rows) == 2
    assert {r["order_gid"] for r in rows} == {"gid://shopify/Order/1", "gid://shopify/Order/2"}
    assert rows[0]["status"] == "pending" and rows[0]["is_cod"] is True
    o = client.get("/admin/outbox")
    assert o.status_code == 200
    orows = o.json()
    assert len(orows) == 2 and orows[0]["state"] == "queued" and orows[0]["attempts"] == 0


def test_limit_validated(client: TestClient) -> None:
    login(client)
    assert client.get("/admin/mappings?limit=0").status_code == 422
    assert client.get("/admin/mappings?limit=501").status_code == 422


def _record_button_tap(order_gid: str, actor_wa_id: str) -> None:
    # Production writes actor_wa_id RAW (event.wa_id, no leading +) -- callers pass the raw form.
    asyncio.run(
        get_container().ingest.record_order_action(
            order_gid, "confirm", actor_wa_id, "wamid.1", "ok", None
        )
    )


def _send_ai_message(phone_e164: str, user_text: str, ai_text: str) -> None:
    # Production keys the conversation on the NORMALIZED phone (core/conversation.py stores via
    # get_or_create(normalize_phone(event.wa_id))) -- callers pass the +-prefixed E.164 form.
    async def _do() -> None:
        conv_id = await get_container().conversations.get_or_create(phone_e164)
        await get_container().conversations.append_message(conv_id, "user", user_text)
        await get_container().conversations.append_message(conv_id, "assistant", ai_text)

    asyncio.run(_do())


def _seed_outbound_at(phone_e164: str, order_gid: str, payload_json: str) -> None:
    mapping = MappingUpsert(
        order_gid=order_gid,
        order_name="tavaschat",
        order_number_int=2,
        phone_e164=phone_e164,
        customer_name="Suman",
        email=None,
        language="en",
        financial_status_at_create="PENDING",
        is_cod=True,
    )
    draft = OutboundDraft(
        dedupe_key=f"order_created:{order_gid}",
        kind="order_confirmation",
        phone_e164=phone_e164,
        payload_json=payload_json,
    )
    asyncio.run(
        get_container().ingest.ingest_order_created(
            f"wh-{order_gid}", "orders/create", mapping, draft
        )
    )


def _thread_id_for(client: TestClient, phone_e164: str) -> int:
    rows = client.get("/admin/conversations").json()["threads"]
    match = next(r for r in rows if r["phone"] == phone_e164)
    return int(match["thread_id"])


def test_conversations_list_requires_auth(client: TestClient) -> None:
    assert client.get("/admin/conversations").status_code == 401


def test_conversations_thread_requires_auth(client: TestClient) -> None:
    assert client.get("/admin/conversations/1").status_code == 401


def test_conversations_list_shows_recent_threads(client: TestClient) -> None:
    login(client)
    _send_ai_message("+919664290413", "hi", "hello there")

    resp = client.get("/admin/conversations")

    assert resp.status_code == 200
    rows = resp.json()["threads"]
    row = next(r for r in rows if r["phone"] == "+919664290413")
    assert isinstance(row["thread_id"], int)
    assert row["preview"]


def test_conversations_list_shows_unread_count_for_new_customer_message(
    client: TestClient,
) -> None:
    login(client)
    _send_ai_message("+919664290413", "hi", "hello there")
    thread_id = _thread_id_for(client, "+919664290413")
    # Opening the thread marks it read as of now; a message that arrives AFTER that must count.
    client.get(f"/admin/conversations/{thread_id}")
    # This machine's clock resolution is coarse enough that back-to-back datetime.now(UTC) calls
    # can tie (confirmed empirically -- consecutive calls returned the identical value in >99.9%
    # of a tight-loop sample), which would make the strict created_at > last_read_at comparison
    # in count_unread_messages silently miss this message. A small sleep guarantees the new
    # message's timestamp is unambiguously later than the mark_read stamp above.
    time.sleep(0.05)

    async def _new_customer_message() -> None:
        await get_container().conversations.append_message(thread_id, "user", "still there?")

    asyncio.run(_new_customer_message())

    rows = client.get("/admin/conversations").json()["threads"]
    row = next(r for r in rows if r["thread_id"] == thread_id)
    assert row["unread_count"] == 1


def test_opening_thread_clears_unread_count(client: TestClient) -> None:
    login(client)
    _send_ai_message("+919664290413", "hi", "hello there")
    thread_id = _thread_id_for(client, "+919664290413")
    # See the sibling test above for why this sleep is needed on this machine's coarse clock.
    time.sleep(0.05)

    async def _new_customer_message() -> None:
        await get_container().conversations.append_message(thread_id, "user", "still there?")

    asyncio.run(_new_customer_message())
    before = client.get("/admin/conversations").json()["threads"]
    row_before = next(r for r in before if r["thread_id"] == thread_id)
    assert row_before["unread_count"] >= 1

    # Same clock-tie risk as above, mirrored: the "after" assertion needs the mark_read stamp
    # below to land strictly after the message just appended, or the race described in
    # error_learnings.md (2026-08-19) could tie the two and make this assertion coincidentally
    # pass for the wrong reason (or flake on a machine with even coarser clock resolution).
    time.sleep(0.05)
    client.get(f"/admin/conversations/{thread_id}")

    after = client.get("/admin/conversations").json()["threads"]
    row_after = next(r for r in after if r["thread_id"] == thread_id)
    assert row_after["unread_count"] == 0


def test_conversations_list_reports_ai_paused_while_handed_off(client: TestClient) -> None:
    login(client)
    _send_ai_message("+919664290413", "hi", "hello there")
    thread_id = _thread_id_for(client, "+919664290413")
    future = datetime.now(UTC) + timedelta(hours=1)
    asyncio.run(get_container().conversations.pause_until(thread_id, future))

    rows = client.get("/admin/conversations").json()["threads"]
    row = next(r for r in rows if r["thread_id"] == thread_id)
    assert row["ai_paused"] is True


def test_conversations_list_reports_ai_not_paused_by_default(client: TestClient) -> None:
    login(client)
    _send_ai_message("+919664290413", "hi", "hello there")

    rows = client.get("/admin/conversations").json()["threads"]
    row = next(r for r in rows if r["phone"] == "+919664290413")
    assert row["ai_paused"] is False


def test_conversations_list_reports_exchange_processing_flags(client: TestClient) -> None:
    login(client)
    phone_unprocessed = "+919000000101"
    phone_processed_status = "+919000000102"
    phone_processed_tracking = "+919000000103"
    phone_no_exchange = "+919000000104"

    for phone in (
        phone_unprocessed,
        phone_processed_status,
        phone_processed_tracking,
        phone_no_exchange,
    ):
        _send_ai_message(phone, "hi", "hello there")

    c = get_container()
    asyncio.run(c.exchanges.create("gid://o/unproc", "tavasU", phone_unprocessed, "M"))

    processed_status = asyncio.run(
        c.exchanges.create("gid://o/procstat", "tavasP1", phone_processed_status, "M")
    )
    asyncio.run(c.exchanges.set_status(processed_status.id, "return_picked_up"))

    processed_tracking = asyncio.run(
        c.exchanges.create("gid://o/proctrack", "tavasP2", phone_processed_tracking, "L")
    )
    asyncio.run(
        c.exchanges.set_return_tracking_url(processed_tracking.id, "https://track.example/1")
    )

    rows = client.get("/admin/conversations").json()["threads"]
    by_phone = {r["phone"]: r for r in rows}

    assert by_phone[phone_unprocessed]["exchange_unprocessed"] is True
    assert by_phone[phone_unprocessed]["exchange_processed"] is False

    assert by_phone[phone_processed_status]["exchange_unprocessed"] is False
    assert by_phone[phone_processed_status]["exchange_processed"] is True

    assert by_phone[phone_processed_tracking]["exchange_unprocessed"] is False
    assert by_phone[phone_processed_tracking]["exchange_processed"] is True

    assert by_phone[phone_no_exchange]["exchange_unprocessed"] is False
    assert by_phone[phone_no_exchange]["exchange_processed"] is False


def test_conversations_list_includes_outbound_only_customer(client: TestClient) -> None:
    # A customer who ONLY ever received an order confirmation (no conversation row, no button tap)
    # must still surface as a thread -- the list unions all three sources, not just conversations.
    login(client)
    _seed_outbound_at("+918888888888", "gid://shopify/Order/outonly", "{}")

    rows = client.get("/admin/conversations").json()["threads"]

    outbound_thread = next(r for r in rows if r["phone"] == "+918888888888")
    assert isinstance(outbound_thread["thread_id"], int)


def test_conversations_list_does_not_corrupt_recency_on_reload(client: TestClient) -> None:
    # Regression: GET /admin/conversations used to bump every listed conversation's last_active_at
    # (via get_or_create) on EVERY page load, silently rewriting recency with no real activity.
    # Two back-to-back loads (no writes in between) must return byte-identical order AND leave every
    # conversation's last_active_at untouched.
    login(client)
    _send_ai_message("+919664290413", "hi", "hello there")
    _seed_outbound_at("+918888888888", "gid://shopify/Order/idem", "{}")
    c = get_container()

    # Warm-up load: the first-ever view legitimately CREATES the outbound-only thread's
    # conversation row (the intended one-time materialization, stamped DEFAULT now()). The bug
    # under test is recency being rewritten on EVERY subsequent load, so compare two steady-state
    # loads after the rows already exist.
    client.get("/admin/conversations")

    first = client.get("/admin/conversations").json()["threads"]
    # NOTE (2026-08-19): since recent_conversations() excludes message-less rows (the thread-list
    # sort-order fix), this store-level comparison only meaningfully covers the messaged thread
    # (+919664290413) -- the outbound-only thread (+918888888888) has no `messages` rows, so it is
    # correctly absent from both `before` and `after` here, degenerating to a no-op check for it.
    # `first == second` above/below is what still covers the outbound-only case, via
    # GET /admin/conversations' union of all three sources.
    before = {
        s.user_id: s.last_active_at for s in asyncio.run(c.conversations.recent_conversations(1000))
    }
    second = client.get("/admin/conversations").json()["threads"]
    after = {
        s.user_id: s.last_active_at for s in asyncio.run(c.conversations.recent_conversations(1000))
    }

    assert first == second
    assert before == after


def test_conversations_list_uses_max_last_active_not_first_wins(client: TestClient) -> None:
    # _add() must take the MAX last_active across sources, not first-non-None-wins: a stale
    # conversations.last_active_at must not mask a fresher outbound_messages stamp for the SAME
    # phone. P has a stale conversation row (2020) + a fresh outbound (05:00); Q is outbound-only at
    # 03:00. With MAX capture P outranks Q; first-wins would rank P by 2020 -> below Q.
    login(client)
    c = get_container()
    p = "+919000000001"
    q = "+919000000002"

    async def _stale_conv() -> None:
        conv_id = await c.conversations.get_or_create(p)
        c.conversations._last_active_at[conv_id] = datetime(2020, 1, 1, tzinfo=UTC)  # type: ignore[attr-defined]

    asyncio.run(_stale_conv())
    _seed_outbound_at(p, "gid://shopify/Order/pfresh", "{}")
    _seed_outbound_at(q, "gid://shopify/Order/qmid", "{}")
    meta = c.ingest._outbound_meta  # type: ignore[attr-defined]
    fresh = datetime(2026, 8, 17, 5, tzinfo=UTC)
    middle = datetime(2026, 8, 17, 3, tzinfo=UTC)
    meta["order_created:gid://shopify/Order/pfresh"].created_at = fresh
    meta["order_created:gid://shopify/Order/qmid"].created_at = middle

    rows = client.get("/admin/conversations").json()["threads"]
    order = [r["phone"] for r in rows if r["phone"] in (p, q)]

    assert order == [p, q]


def _seed_conv_at(phone_e164: str, when: datetime) -> int:
    async def _do() -> int:
        c = get_container()
        conv_id = await c.conversations.get_or_create(phone_e164)
        await c.conversations.append_message(conv_id, "user", "hi")
        c.conversations._last_active_at[conv_id] = when  # type: ignore[attr-defined]
        return conv_id

    return asyncio.run(_do())


def test_conversations_list_returns_envelope_with_pagination_fields(client: TestClient) -> None:
    login(client)
    _send_ai_message("+919664290413", "hi", "hello there")

    body = client.get("/admin/conversations").json()

    assert isinstance(body, dict)
    assert isinstance(body["threads"], list)
    assert "next_cursor" in body
    assert "has_more" in body


def test_conversations_list_paginates_older_with_cursor(client: TestClient) -> None:
    # The reported bug: only the 50 most-recent threads were reachable. Keyset paging must let a
    # second request fetch the strictly-older threads via the first page's next_cursor.
    login(client)
    _seed_conv_at("+919000000001", datetime(2026, 8, 10, tzinfo=UTC))
    _seed_conv_at("+919000000002", datetime(2026, 8, 11, tzinfo=UTC))
    _seed_conv_at("+919000000003", datetime(2026, 8, 12, tzinfo=UTC))

    page1 = client.get("/admin/conversations", params={"limit": 2}).json()
    phones1 = {t["phone"] for t in page1["threads"]}

    assert phones1 == {"+919000000003", "+919000000002"}
    assert page1["has_more"] is True
    assert page1["next_cursor"]

    page2 = client.get(
        "/admin/conversations",
        params={"limit": 2, "before_last_active_at": page1["next_cursor"]},
    ).json()
    phones2 = {t["phone"] for t in page2["threads"]}

    assert "+919000000001" in phones2
    assert "+919000000003" not in phones2
    assert page2["has_more"] is False


def test_conversations_list_pagination_surfaces_crowded_out_older_thread(
    client: TestClient,
) -> None:
    # Regression for the code-review "Major" finding: with a single union-boundary cursor, a phone
    # whose stamp straddles the cursor across sources can re-occupy a page slot and crowd out a
    # genuinely-unseen OLDER phone, producing a page that adds ZERO net-new threads while has_more
    # is still true. A client that stopped on the first zero-net-new page would PERMANENTLY hide the
    # crowded-out thread. Paging while has_more (the fixed client's auto-continue) must surface it.
    #
    # A and B: fresh outbound (page 1) + a lower conversation stamp that re-crowds page 2.
    # C: a conversation-only thread, older than A/B's outbound but NEWER than their conversation
    # stamps, so A/B's re-fetched conversation rows crowd it off page 2 under limit=2.
    login(client)
    c = get_container()
    _seed_conv_at("+919000000011", datetime(2026, 8, 20, 6, 5, tzinfo=UTC))  # A conv
    _seed_conv_at("+919000000012", datetime(2026, 8, 20, 6, 4, tzinfo=UTC))  # B conv
    _seed_conv_at("+919000000013", datetime(2026, 8, 20, 5, 0, tzinfo=UTC))  # C conv (the victim)
    _seed_outbound_at("+919000000011", "gid://shopify/Order/A", "{}")
    _seed_outbound_at("+919000000012", "gid://shopify/Order/B", "{}")
    meta = c.ingest._outbound_meta  # type: ignore[attr-defined]
    a_out = datetime(2026, 8, 20, 10, 0, tzinfo=UTC)
    b_out = datetime(2026, 8, 20, 9, 59, tzinfo=UTC)
    meta["order_created:gid://shopify/Order/A"].created_at = a_out
    meta["order_created:gid://shopify/Order/B"].created_at = b_out

    # Simulate the client's "Load older" loop: keep paging while the server reports has_more.
    seen: set[str] = set()
    cursor: str | None = None
    saw_zero_new_page_with_more = False
    for _ in range(20):
        params: dict[str, object] = {"limit": 2}
        if cursor is not None:
            params["before_last_active_at"] = cursor
        body = client.get("/admin/conversations", params=params).json()
        before = len(seen)
        seen.update(t["phone"] for t in body["threads"])
        if not body["has_more"]:
            break
        if len(seen) == before:
            saw_zero_new_page_with_more = True  # the crowding precondition actually occurred
        cursor = body["next_cursor"]
        if cursor is None:
            break

    # The crowded-out older thread is reachable, and only because we kept paging on has_more (a
    # stop-on-zero-new client would have quit at the page that surfaced nothing new).
    assert "+919000000013" in seen
    assert saw_zero_new_page_with_more


def test_conversations_list_adversarial_cursor_does_not_500(client: TestClient) -> None:
    # Security regression: a NAIVE (no-offset) cursor used to raise TypeError (naive-vs-aware
    # datetime compare) in the in-memory list-source queries -> 500 on the live path whenever
    # DATABASE_URL is unset. A malformed/extreme cursor must degrade to page 1, never crash.
    login(client)
    _send_ai_message("+919664290413", "hi", "hello there")

    for cursor in ("2026-01-01T00:00:00", "not-a-timestamp", "9999-12-31T23:59:59-23:59"):
        resp = client.get("/admin/conversations", params={"before_last_active_at": cursor})
        assert resp.status_code == 200, cursor
        assert isinstance(resp.json()["threads"], list)


def test_conversations_list_search_finds_old_thread_by_order_name(client: TestClient) -> None:
    # Search must run server-side over the FULL order mirror, not just the loaded page -- so a
    # customer whose only footprint is a mirrored order (no chat / no button tap) is still findable.
    login(client)
    order = order_from_webhook_payload(
        {
            "admin_graphql_api_id": "gid://shopify/Order/searchme",
            "name": "tavas4156",
            "phone": "+919384880222",
            "updated_at": "2026-08-15T10:00:00+05:30",
            "customer": {
                "admin_graphql_api_id": "gid://shopify/Customer/searchme",
                "first_name": "Amita",
                "last_name": "Chadha",
            },
        }
    )
    assert order is not None
    asyncio.run(get_container().ingest.upsert_order_mirror(order))

    by_order = client.get("/admin/conversations", params={"q": "4156"}).json()
    assert "+919384880222" in {t["phone"] for t in by_order["threads"]}

    by_name = client.get("/admin/conversations", params={"q": "amita"}).json()
    assert "+919384880222" in {t["phone"] for t in by_name["threads"]}


def test_conversations_list_search_by_phone_substring(client: TestClient) -> None:
    login(client)
    _send_ai_message("+919664290413", "hi", "hello there")
    _send_ai_message("+917000000000", "hi", "hello there")

    body = client.get("/admin/conversations", params={"q": "6642"}).json()
    phones = {t["phone"] for t in body["threads"]}

    assert "+919664290413" in phones
    assert "+917000000000" not in phones


def test_conversation_thread_merges_all_three_sources(client: TestClient) -> None:
    login(client)
    normalized = "+919664290413"
    raw_wa_id = "919664290413"  # how core/order_actions.py writes actor_wa_id (no +)
    _ingest_one("gid://shopify/Order/chat1")  # unrelated order at +919999999999
    _seed_outbound_at(
        normalized,
        "gid://shopify/Order/chat2",
        json.dumps(
            {
                "template": "cod_confirmation",
                "language": "en",
                "body_params": {"customer_name": "Suman", "order_id": "tavaschat"},
            }
        ),
    )
    _send_ai_message(normalized, "where is my order", "let me check for you")
    _record_button_tap("gid://shopify/Order/chat2", raw_wa_id)

    thread_id = _thread_id_for(client, normalized)
    resp = client.get(f"/admin/conversations/{thread_id}")

    assert resp.status_code == 200
    entries = resp.json()["entries"]
    types = [e["type"] for e in entries]
    # Outbound templates + AI chat messages surface in ONE thread (both keyed NORMALIZED).
    assert "template_sent" in types
    assert "customer_message" in types
    assert "ai_reply" in types
    # Option A (2026-12-18): button taps are no longer rendered from the order_actions AUDIT rows;
    # dispatch_button persists taps/replies as ordinary user/assistant messages instead, so the
    # audit row seeded here must NOT appear as a separate "button_tap" entry (avoids double-showing
    # a successful tap, which now already shows as a customer_message/ai_reply pair).
    assert "button_tap" not in types
    template_entry = next(e for e in entries if e["type"] == "template_sent")
    assert "cod_confirmation" in template_entry["text"]


def test_persisted_button_tap_turn_shows_as_message_pair_not_button_tap(
    client: TestClient,
) -> None:
    # Option A (2026-12-18): dispatch_button persists the tap as a role="user" message and its
    # reply as role="assistant" (see tests/core/test_button_dispatch.py for the dispatch side).
    # Here we assert the VIEW contract: that pair renders as customer_message/ai_reply, and a
    # sibling order_actions AUDIT row for the same tap is NOT additionally rendered as button_tap
    # (which would double-show the tap).
    login(client)
    normalized = "+919664299999"
    raw_wa_id = "919664299999"

    async def _persist_tap_turn() -> None:
        conv_id = await get_container().conversations.get_or_create(normalized)
        await get_container().conversations.append_message(conv_id, "user", "Confirm")
        await get_container().conversations.append_message(
            conv_id, "assistant", "Your order tavas9 has been confirmed."
        )

    asyncio.run(_persist_tap_turn())
    _record_button_tap("gid://shopify/Order/tavas9", raw_wa_id)  # the audit row must stay hidden

    thread_id = _thread_id_for(client, normalized)
    entries = client.get(f"/admin/conversations/{thread_id}").json()["entries"]
    types = [e["type"] for e in entries]
    assert "button_tap" not in types
    customer = next(e for e in entries if e["type"] == "customer_message")
    assert customer["text"] == "Confirm"
    reply = next(e for e in entries if e["type"] == "ai_reply")
    assert "confirmed" in reply["text"]


def test_conversation_thread_template_entry_has_clean_text_and_status(
    client: TestClient,
) -> None:
    login(client)
    normalized = "+919876500020"
    _seed_outbound_at(
        normalized,
        "gid://shopify/Order/cleanbubble",
        json.dumps(
            {
                "template": "order_shipped",
                "language": "en",
                "body_params": [
                    "Chiranjiv",
                    "tavas4029",
                    "Delhivery Surface",
                    "https://ad2ship.com/track-order/57143610408612",
                ],
            }
        ),
    )

    thread_id = _thread_id_for(client, normalized)
    resp = client.get(f"/admin/conversations/{thread_id}")

    entry = next(e for e in resp.json()["entries"] if e["type"] == "template_sent")
    assert entry["status"] == "queued"
    assert "Chiranjiv" in entry["text"]
    assert "tavas4029" in entry["text"]
    assert "Delhivery Surface" in entry["text"]
    assert "https://ad2ship.com/track-order/57143610408612" in entry["text"]
    # The raw internal dump format ("template → param1, param2") must be gone.
    assert "→" not in entry["text"]
    assert "order_shipped" not in entry["text"]


def test_conversation_thread_unmapped_template_falls_back_cleanly(
    client: TestClient,
) -> None:
    login(client)
    normalized = "+919876500021"
    _seed_outbound_at(
        normalized,
        "gid://shopify/Order/unmapped",
        json.dumps(
            {
                "template": "some_future_template",
                "language": "en",
                "body_params": ["a", "b"],
            }
        ),
    )

    thread_id = _thread_id_for(client, normalized)
    resp = client.get(f"/admin/conversations/{thread_id}")

    entry = next(e for e in resp.json()["entries"] if e["type"] == "template_sent")
    assert entry["status"] == "queued"
    # Falls back to the pre-existing "template → params" format, still correct/non-crashing.
    assert entry["text"] == "some_future_template → a, b"


def test_conversation_thread_template_param_count_mismatch_falls_back(
    client: TestClient,
) -> None:
    login(client)
    normalized = "+919876500022"
    # order_shipped's map expects 4 positional params; this payload supplies only 1.
    _seed_outbound_at(
        normalized,
        "gid://shopify/Order/mismatch",
        json.dumps(
            {
                "template": "order_shipped",
                "language": "en",
                "body_params": ["OnlyOneParam"],
            }
        ),
    )

    thread_id = _thread_id_for(client, normalized)
    resp = client.get(f"/admin/conversations/{thread_id}")

    entry = next(e for e in resp.json()["entries"] if e["type"] == "template_sent")
    assert entry["text"] == "order_shipped → OnlyOneParam"


def test_conversation_thread_non_template_entries_have_no_status_key(
    client: TestClient,
) -> None:
    login(client)
    normalized = "+919876500023"
    raw_wa_id = normalized.lstrip("+")
    _send_ai_message(normalized, "where is my order", "let me check")
    _record_button_tap("gid://shopify/Order/nostatus", raw_wa_id)

    thread_id = _thread_id_for(client, normalized)
    resp = client.get(f"/admin/conversations/{thread_id}")

    entries = resp.json()["entries"]
    for entry in entries:
        if entry["type"] != "template_sent":
            assert "status" not in entry

    # A customer's own inbound text is never an outbound send, so it must never carry a
    # delivery_status field -- only ai_reply/template_sent entries can. (Guards the router's
    # per-entry shaping from ever leaking a delivery_status key onto an inbound bubble.)
    customer_entry = next(e for e in entries if e["type"] == "customer_message")
    assert "delivery_status" not in customer_entry


def test_conversation_thread_includes_customer_image_entry(client: TestClient) -> None:
    login(client)
    _send_ai_message("+919664290413", "hi", "hello there")
    thread_id = _thread_id_for(client, "+919664290413")

    async def _save_image() -> int:
        return await get_container().ingest.save_inbound_image(
            "+919664290413", "wamid.IMG1", "image/jpeg", b"\xff\xd8\xff\xe0fakejpeg"
        )

    image_id = asyncio.run(_save_image())

    resp = client.get(f"/admin/conversations/{thread_id}")
    entries = resp.json()["entries"]
    image_entry = next(e for e in entries if e["type"] == "customer_image")
    assert image_entry["image_id"] == image_id
    assert image_entry["mime_type"] == "image/jpeg"


def test_get_conversation_image_returns_bytes(client: TestClient) -> None:
    login(client)
    _send_ai_message("+919664290413", "hi", "hello there")
    thread_id = _thread_id_for(client, "+919664290413")

    async def _save_image() -> int:
        return await get_container().ingest.save_inbound_image(
            "+919664290413", "wamid.IMG1", "image/png", b"\x89PNGfakepng"
        )

    image_id = asyncio.run(_save_image())

    resp = client.get(f"/admin/conversations/{thread_id}/images/{image_id}")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "image/png"
    assert resp.content == b"\x89PNGfakepng"


def test_get_conversation_image_404s_for_wrong_thread(client: TestClient) -> None:
    login(client)
    _send_ai_message("+919664290413", "hi", "hello there")
    _send_ai_message("+919876500000", "hi", "hello there")
    thread_a = _thread_id_for(client, "+919664290413")

    async def _save_image() -> int:
        return await get_container().ingest.save_inbound_image(
            "+919876500000", "wamid.IMG2", "image/jpeg", b"other-customer-photo"
        )

    image_id = asyncio.run(_save_image())

    resp = client.get(f"/admin/conversations/{thread_a}/images/{image_id}")
    assert resp.status_code == 404


def test_get_conversation_image_404s_for_missing_id(client: TestClient) -> None:
    login(client)
    _send_ai_message("+919664290413", "hi", "hello there")
    thread_id = _thread_id_for(client, "+919664290413")

    resp = client.get(f"/admin/conversations/{thread_id}/images/999999")
    assert resp.status_code == 404


def test_get_conversation_image_404s_for_unknown_thread(client: TestClient) -> None:
    login(client)
    resp = client.get("/admin/conversations/999999/images/1")
    assert resp.status_code == 404


def test_conversation_thread_template_entry_includes_delivery_status(
    client: TestClient,
) -> None:
    login(client)
    normalized = "+919876500070"
    wamid = "wamid.dstatus1"
    # _seed_outbound_at does not set a template_wamid, so seed inline to capture the queued row's
    # id, mark it sent with a known wamid, then route a Meta "delivered" status by that wamid --
    # exactly the path a real status webhook takes to populate OutboundEntry.delivery_status.
    order_gid = "gid://shopify/Order/dstatus1"

    async def _seed_delivered() -> None:
        c = get_container()
        mapping = MappingUpsert(
            order_gid=order_gid,
            order_name="tavaschat",
            order_number_int=2,
            phone_e164=normalized,
            customer_name="Suman",
            email=None,
            language="en",
            financial_status_at_create="PENDING",
            is_cod=True,
        )
        draft = OutboundDraft(
            dedupe_key=f"order_created:{order_gid}",
            kind="order_confirmation",
            phone_e164=normalized,
            payload_json=json.dumps(
                {"template": "order_shipped", "language": "en", "body_params": ["A", "B", "C", "D"]}
            ),
        )
        result = await c.ingest.ingest_order_created(
            f"wh-{order_gid}", "orders/create", mapping, draft
        )
        assert result.outbound_id is not None
        await c.ingest.mark_outbound_sent(result.outbound_id, wamid)
        await c.ingest.apply_outbound_delivery_status(wamid, "delivered")

    asyncio.run(_seed_delivered())

    thread_id = _thread_id_for(client, normalized)
    resp = client.get(f"/admin/conversations/{thread_id}")

    entry = next(e for e in resp.json()["entries"] if e["type"] == "template_sent")
    assert entry["delivery_status"] == "delivered"


def test_conversation_thread_ai_reply_entry_includes_delivery_status_field(
    client: TestClient,
) -> None:
    login(client)
    normalized = "+919876500071"
    _send_ai_message(normalized, "hi", "hello there")

    thread_id = _thread_id_for(client, normalized)
    resp = client.get(f"/admin/conversations/{thread_id}")

    entry = next(e for e in resp.json()["entries"] if e["type"] == "ai_reply")
    assert "delivery_status" in entry
    assert entry["delivery_status"] is None  # no status ever reported for this test message


def test_conversation_thread_unknown_thread_id_returns_404(client: TestClient) -> None:
    login(client)

    resp = client.get("/admin/conversations/900000000000")

    assert resp.status_code == 404


def test_conversation_thread_reports_paused_until_when_paused(client: TestClient) -> None:
    login(client)
    normalized = "+919876500030"
    thread_id = asyncio.run(get_container().conversations.get_or_create(normalized))
    future = datetime.now(UTC) + timedelta(hours=24)
    asyncio.run(get_container().conversations.pause_until(thread_id, future))

    resp = client.get(f"/admin/conversations/{thread_id}")

    assert resp.status_code == 200
    paused_until = resp.json()["paused_until"]
    assert paused_until is not None
    assert paused_until.startswith(future.date().isoformat())


def test_conversation_thread_paused_until_null_when_not_paused(client: TestClient) -> None:
    login(client)
    normalized = "+919876500031"
    thread_id = asyncio.run(get_container().conversations.get_or_create(normalized))

    resp = client.get(f"/admin/conversations/{thread_id}")

    assert resp.status_code == 200
    assert resp.json()["paused_until"] is None


def test_resume_conversation_clears_the_pause(client: TestClient) -> None:
    login(client)
    normalized = "+919876500032"
    thread_id = asyncio.run(get_container().conversations.get_or_create(normalized))
    future = datetime.now(UTC) + timedelta(hours=24)
    asyncio.run(get_container().conversations.pause_until(thread_id, future))

    resp = client.post(f"/admin/conversations/{thread_id}/resume")

    assert resp.status_code == 200
    assert resp.json() == {"ok": True}
    cleared = asyncio.run(get_container().conversations.get_paused_until(thread_id))
    assert cleared is None or cleared <= datetime.now(UTC)


def test_resume_conversation_unknown_thread_id_returns_404(client: TestClient) -> None:
    login(client)

    resp = client.post("/admin/conversations/900000000001/resume")

    assert resp.status_code == 404


def test_resume_conversation_requires_auth(client: TestClient) -> None:
    resp = client.post("/admin/conversations/1/resume")

    assert resp.status_code == 401


def test_resume_conversation_on_unpaused_thread_is_a_harmless_noop(client: TestClient) -> None:
    login(client)
    normalized = "+919876500033"
    thread_id = asyncio.run(get_container().conversations.get_or_create(normalized))

    resp = client.post(f"/admin/conversations/{thread_id}/resume")

    assert resp.status_code == 200
    assert resp.json() == {"ok": True}


# --- "No more AI" per-chat mute (owner decision 2026-12-13) ---


def test_no_more_ai_mutes_the_chat(client: TestClient) -> None:
    login(client)
    normalized = "+919876500040"
    thread_id = asyncio.run(get_container().conversations.get_or_create(normalized))

    resp = client.post(f"/admin/conversations/{thread_id}/no-more-ai")

    assert resp.status_code == 200
    assert resp.json() == {"ok": True, "ai_muted": True}
    assert asyncio.run(get_container().conversations.get_ai_muted(thread_id)) is True


def test_no_more_ai_unknown_thread_id_returns_404(client: TestClient) -> None:
    login(client)
    resp = client.post("/admin/conversations/900000000002/no-more-ai")
    assert resp.status_code == 404


def test_no_more_ai_requires_auth(client: TestClient) -> None:
    resp = client.post("/admin/conversations/1/no-more-ai")
    assert resp.status_code == 401


def test_no_more_ai_is_idempotent(client: TestClient) -> None:
    login(client)
    normalized = "+919876500041"
    thread_id = asyncio.run(get_container().conversations.get_or_create(normalized))

    client.post(f"/admin/conversations/{thread_id}/no-more-ai")
    resp = client.post(f"/admin/conversations/{thread_id}/no-more-ai")

    assert resp.status_code == 200
    assert asyncio.run(get_container().conversations.get_ai_muted(thread_id)) is True


def test_resume_conversation_also_clears_the_mute(client: TestClient) -> None:
    # Resume AI must clear the "No more AI" mute as well as the pause (and resolve the case).
    login(client)
    normalized = "+919876500042"
    thread_id = asyncio.run(get_container().conversations.get_or_create(normalized))
    asyncio.run(get_container().conversations.set_ai_muted(thread_id, True))

    resp = client.post(f"/admin/conversations/{thread_id}/resume")

    assert resp.status_code == 200
    assert asyncio.run(get_container().conversations.get_ai_muted(thread_id)) is False


def test_conversations_list_reports_ai_muted_flag(client: TestClient) -> None:
    login(client)
    _send_ai_message("+919876500043", "hi", "hello there")
    thread_id = _thread_id_for(client, "+919876500043")
    asyncio.run(get_container().conversations.set_ai_muted(thread_id, True))

    rows = client.get("/admin/conversations").json()["threads"]
    row = next(r for r in rows if r["thread_id"] == thread_id)
    assert row["ai_muted"] is True


def test_conversations_list_reports_ai_not_muted_by_default(client: TestClient) -> None:
    login(client)
    _send_ai_message("+919876500044", "hi", "hello there")

    rows = client.get("/admin/conversations").json()["threads"]
    row = next(r for r in rows if r["phone"] == "+919876500044")
    assert row["ai_muted"] is False


def test_conversation_thread_reports_ai_muted(client: TestClient) -> None:
    login(client)
    normalized = "+919876500045"
    thread_id = asyncio.run(get_container().conversations.get_or_create(normalized))
    asyncio.run(get_container().conversations.set_ai_muted(thread_id, True))

    resp = client.get(f"/admin/conversations/{thread_id}")

    assert resp.status_code == 200
    assert resp.json()["ai_muted"] is True


def test_conversation_activity_reports_ai_muted(client: TestClient) -> None:
    login(client)
    normalized = "+919876500046"
    thread_id = asyncio.run(get_container().conversations.get_or_create(normalized))
    asyncio.run(get_container().conversations.set_ai_muted(thread_id, True))

    resp = client.get(f"/admin/conversations/{thread_id}/activity")

    assert resp.status_code == 200
    assert resp.json()["ai_muted"] is True


def test_conversation_thread_non_dict_payload_degrades_not_500(client: TestClient) -> None:
    # A valid-but-non-dict payload_json ("null"/"42"/"[]") parses successfully but has no .get --
    # the thread must still return 200 with a degraded text for that one entry, not a 500.
    login(client)
    normalized = "+917777777777"
    _seed_outbound_at(normalized, "gid://shopify/Order/nondict", "null")

    thread_id = _thread_id_for(client, normalized)
    resp = client.get(f"/admin/conversations/{thread_id}")

    assert resp.status_code == 200
    template_entry = next(e for e in resp.json()["entries"] if e["type"] == "template_sent")
    assert "unreadable template payload" in template_entry["text"]


def test_conversation_thread_includes_order_summary(client: TestClient) -> None:
    login(client)
    normalized = "+919876543210"
    order = order_from_webhook_payload(
        {
            "admin_graphql_api_id": "gid://shopify/Order/orders1",
            "name": "tavas500",
            "phone": normalized,
            "financial_status": "paid",
            "fulfillment_status": "fulfilled",
            "cancelled_at": None,
            "tags": "vip, repeat",
            "payment_gateway_names": ["Cash on Delivery (COD)"],
            "total_price": "1299.00",
            "currency": "INR",
            "updated_at": "2026-08-17T10:00:00+05:30",
        }
    )
    assert order is not None
    asyncio.run(get_container().ingest.upsert_order_mirror(order))

    # A mirrored-order-only customer is NOT surfaced by /admin/conversations (that list unions
    # conversations + outbound + order_actions, never mirrored orders), so materialize the thread
    # id directly rather than resolving it via _thread_id_for.
    thread_id = asyncio.run(get_container().conversations.get_or_create(normalized))
    resp = client.get(f"/admin/conversations/{thread_id}")

    assert resp.status_code == 200
    orders = resp.json()["orders"]
    assert len(orders) == 1
    summary = orders[0]
    assert summary["order_name"] == "tavas500"
    assert summary["financial_status"] == "paid"
    assert summary["fulfillment_status"] == "fulfilled"
    assert summary["is_cod"] is True
    assert summary["total_amount"] == "1299.00"
    assert summary["total_currency"] == "INR"
    assert "vip" in summary["tags"]
    assert summary["tracking_company"] is None
    # Fully-unpaid COD (no advance paid): no distinct balance -> plain total, no due-on-delivery.
    assert summary["amount_due_on_delivery"] is None


def test_conversation_thread_order_summary_partial_cod_shows_balance_due(
    client: TestClient,
) -> None:
    login(client)
    normalized = "+919876540099"
    order = order_from_webhook_payload(
        {
            "admin_graphql_api_id": "gid://shopify/Order/orderspartialcod",
            "name": "tavas6581",
            "phone": normalized,
            "financial_status": "partially_paid",
            "fulfillment_status": None,
            "cancelled_at": None,
            "tags": "COD",
            "payment_gateway_names": ["Cash on Delivery (COD)"],
            "total_price": "1049.00",
            "total_outstanding": "950.00",
            "currency": "INR",
            "updated_at": "2026-12-22T10:00:00+05:30",
        }
    )
    assert order is not None
    asyncio.run(get_container().ingest.upsert_order_mirror(order))

    thread_id = asyncio.run(get_container().conversations.get_or_create(normalized))
    resp = client.get(f"/admin/conversations/{thread_id}")

    assert resp.status_code == 200
    summary = resp.json()["orders"][0]
    assert summary["total_amount"] == "1049.00"
    assert summary["total_currency"] == "INR"
    # ₹99 advance -> ₹950 still due on delivery, surfaced alongside the total.
    assert summary["amount_due_on_delivery"] == "950.00"


def test_conversation_thread_order_summary_includes_fulfillments(client: TestClient) -> None:
    login(client)
    normalized = "+919876500123"
    order_gid = "gid://shopify/Order/ordersfulfill1"
    order = order_from_webhook_payload(
        {
            "admin_graphql_api_id": order_gid,
            "name": "tavas700",
            "phone": normalized,
            "financial_status": "pending",
            "fulfillment_status": "fulfilled",
            "cancelled_at": None,
            "tags": "",
            "payment_gateway_names": ["Cash on Delivery (COD)"],
            "total_price": "999.00",
            "currency": "INR",
            "updated_at": "2026-08-17T10:00:00+05:30",
        }
    )
    assert order is not None
    asyncio.run(get_container().ingest.upsert_order_mirror(order))

    from app.shopify.models import Fulfillment

    fulfillment_gid = "gid://shopify/Fulfillment/70001"
    asyncio.run(
        get_container().ingest.upsert_fulfillment(
            order_gid,
            Fulfillment(
                gid=fulfillment_gid,
                status="success",
                tracking_company="Delhivery",
                tracking_number="AWB1",
                tracking_url="https://track.example/AWB1",
            ),
        )
    )
    asyncio.run(
        get_container().ingest.set_fulfillment_shipment_status(
            fulfillment_gid, "in_city", checked_at=datetime.now(UTC)
        )
    )

    thread_id = asyncio.run(get_container().conversations.get_or_create(normalized))
    resp = client.get(f"/admin/conversations/{thread_id}")

    assert resp.status_code == 200
    summary = resp.json()["orders"][0]
    fulfillments = summary["fulfillments"]
    assert len(fulfillments) == 1
    first = fulfillments[0]
    assert set(first.keys()) == {
        "courier",
        "tracking_number",
        "shipment_status",
        "tracking_checked_at",
    }
    assert first["courier"] == "Delhivery"
    assert first["tracking_number"] == "AWB1"
    assert first["shipment_status"] == "in_city"
    assert isinstance(first["tracking_checked_at"], str) and first["tracking_checked_at"]


def test_conversation_thread_order_summary_includes_line_items(client: TestClient) -> None:
    login(client)
    normalized = "+919876500001"
    order = order_from_webhook_payload(
        {
            "admin_graphql_api_id": "gid://shopify/Order/lineitems1",
            "name": "tavas600",
            "phone": normalized,
            "financial_status": "paid",
            "fulfillment_status": None,
            "cancelled_at": None,
            "tags": "",
            "payment_gateway_names": [],
            "total_price": "899.00",
            "currency": "INR",
            "updated_at": "2026-08-17T10:00:00+05:30",
            "line_items": [
                {
                    "title": "Classic Kurta",
                    "quantity": 2,
                    "variant_title": "Blue / L",
                    "price": "349.50",
                    "sku": "KUR-BLU-L",
                },
                {
                    "title": "Cotton Scarf",
                    "quantity": 1,
                    "variant_title": None,
                    "price": None,
                    "sku": None,
                },
            ],
        }
    )
    assert order is not None
    asyncio.run(get_container().ingest.upsert_order_mirror(order))

    thread_id = asyncio.run(get_container().conversations.get_or_create(normalized))
    resp = client.get(f"/admin/conversations/{thread_id}")

    assert resp.status_code == 200
    line_items = resp.json()["orders"][0]["line_items"]
    assert len(line_items) == 2
    assert line_items[0] == {
        "title": "Classic Kurta",
        "quantity": 2,
        "variant_title": "Blue / L",
        "price_amount": "349.50",
        "price_currency": "INR",
    }
    assert line_items[1] == {
        "title": "Cotton Scarf",
        "quantity": 1,
        "variant_title": None,
        "price_amount": None,
        "price_currency": None,
    }


def test_conversation_thread_includes_exchange_details_when_a_request_exists(
    client: TestClient,
) -> None:
    login(client)
    phone = "+919876500099"
    order = order_from_webhook_payload(
        {
            "admin_graphql_api_id": "gid://shopify/Order/exchange1",
            "name": "tavas9901",
            "phone": phone,
            "financial_status": "paid",
            "fulfillment_status": "fulfilled",
            "cancelled_at": None,
            "tags": "",
            "payment_gateway_names": [],
            "total_price": "999.00",
            "currency": "INR",
            "updated_at": "2026-08-20T10:00:00+05:30",
            "line_items": [],
        }
    )
    assert order is not None
    asyncio.run(get_container().ingest.upsert_order_mirror(order))
    created = asyncio.run(
        get_container().exchanges.create("gid://shopify/Order/exchange1", "tavas9901", phone, "M")
    )

    thread_id = asyncio.run(get_container().conversations.get_or_create(phone))
    resp = client.get(f"/admin/conversations/{thread_id}")

    assert resp.status_code == 200
    orders = resp.json()["orders"]
    assert len(orders) == 1
    assert orders[0]["exchange"] == {
        "id": created.id,
        "requested_size": "M",
        "status": "requested",
        "requested_at": created.requested_at,
        "return_tracking_url": None,
        "replacement_tracking_url": None,
    }


def test_conversation_thread_order_has_no_exchange_key_when_none_exists(
    client: TestClient,
) -> None:
    login(client)
    phone = "+919876500098"
    order = order_from_webhook_payload(
        {
            "admin_graphql_api_id": "gid://shopify/Order/no-exchange1",
            "name": "tavas9902",
            "phone": phone,
            "financial_status": "paid",
            "fulfillment_status": None,
            "cancelled_at": None,
            "tags": "",
            "payment_gateway_names": [],
            "total_price": "499.00",
            "currency": "INR",
            "updated_at": "2026-08-20T10:00:00+05:30",
            "line_items": [],
        }
    )
    assert order is not None
    asyncio.run(get_container().ingest.upsert_order_mirror(order))

    thread_id = asyncio.run(get_container().conversations.get_or_create(phone))
    resp = client.get(f"/admin/conversations/{thread_id}")

    assert resp.status_code == 200
    orders = resp.json()["orders"]
    assert len(orders) == 1
    assert "exchange" not in orders[0]


def test_conversation_thread_survives_exchange_lookup_failure(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    login(client)
    phone = "+919876500097"
    order = order_from_webhook_payload(
        {
            "admin_graphql_api_id": "gid://shopify/Order/exch-fail1",
            "name": "tavas9903",
            "phone": phone,
            "financial_status": "paid",
            "fulfillment_status": None,
            "cancelled_at": None,
            "tags": "",
            "payment_gateway_names": [],
            "total_price": "599.00",
            "currency": "INR",
            "updated_at": "2026-08-20T10:00:00+05:30",
            "line_items": [],
        }
    )
    assert order is not None
    asyncio.run(get_container().ingest.upsert_order_mirror(order))

    async def _boom(_phone: str) -> list[object]:
        raise RuntimeError("exchange_requests table does not exist")

    monkeypatch.setattr(get_container().exchanges, "list_for_phone", _boom)

    thread_id = asyncio.run(get_container().conversations.get_or_create(phone))
    resp = client.get(f"/admin/conversations/{thread_id}")

    # The exchange lookup blew up, but entries/orders must still return -- the order is present
    # and simply carries no exchange details (empty fallback), never a 500.
    assert resp.status_code == 200
    orders = resp.json()["orders"]
    assert len(orders) == 1
    assert "exchange" not in orders[0]


def test_conversation_thread_survives_inbound_images_lookup_failure(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    login(client)
    phone = "+919876500098"
    order = order_from_webhook_payload(
        {
            "admin_graphql_api_id": "gid://shopify/Order/img-fail1",
            "name": "tavas9904",
            "phone": phone,
            "financial_status": "paid",
            "fulfillment_status": None,
            "cancelled_at": None,
            "tags": "",
            "payment_gateway_names": [],
            "total_price": "599.00",
            "currency": "INR",
            "updated_at": "2026-08-20T10:00:00+05:30",
            "line_items": [],
        }
    )
    assert order is not None
    asyncio.run(get_container().ingest.upsert_order_mirror(order))

    async def _boom(_phone: str, limit: int) -> list[object]:
        raise RuntimeError("inbound_images table does not exist")

    monkeypatch.setattr(get_container().ingest, "find_inbound_images_by_phone", _boom)

    thread_id = asyncio.run(get_container().conversations.get_or_create(phone))
    resp = client.get(f"/admin/conversations/{thread_id}")

    # The inbound images lookup blew up, but entries/orders must still return -- the order
    # is present and the entries list simply contains no photo bubbles (empty fallback),
    # never a 500.
    assert resp.status_code == 200
    orders = resp.json()["orders"]
    assert len(orders) == 1
    # Verify entries list exists and doesn't contain customer_image entries
    # (guard caught the error)
    entries = resp.json()["entries"]
    assert all(e["type"] != "customer_image" for e in entries)


def test_update_exchange_requires_auth(client: TestClient) -> None:
    resp = client.post("/admin/exchanges/1", json={"status": "return_picked_up"})
    assert resp.status_code == 401


def test_update_exchange_unknown_id_returns_404(client: TestClient) -> None:
    login(client)
    resp = client.post("/admin/exchanges/999999", json={"status": "return_picked_up"})
    assert resp.status_code == 404


def test_update_exchange_sets_status(client: TestClient) -> None:
    login(client)
    created = asyncio.run(
        get_container().exchanges.create("gid://o/1", "tavas1", "+919999999999", "M")
    )
    resp = client.post(f"/admin/exchanges/{created.id}", json={"status": "qc_passed"})
    assert resp.status_code == 200
    updated = asyncio.run(get_container().exchanges.get(created.id))
    assert updated is not None
    assert updated.status == "qc_passed"


def test_update_exchange_sets_return_tracking_url(client: TestClient) -> None:
    login(client)
    created = asyncio.run(
        get_container().exchanges.create("gid://o/2", "tavas2", "+919999999999", "L")
    )
    resp = client.post(
        f"/admin/exchanges/{created.id}", json={"return_tracking_url": "https://track/xyz"}
    )
    assert resp.status_code == 200
    updated = asyncio.run(get_container().exchanges.get(created.id))
    assert updated is not None
    assert updated.return_tracking_url == "https://track/xyz"


def test_update_exchange_sets_replacement_tracking_url(client: TestClient) -> None:
    login(client)
    created = asyncio.run(
        get_container().exchanges.create("gid://o/4", "tavas4", "+919999999999", "XL")
    )
    resp = client.post(
        f"/admin/exchanges/{created.id}",
        json={"replacement_tracking_url": "https://track/repl-xyz"},
    )
    assert resp.status_code == 200
    updated = asyncio.run(get_container().exchanges.get(created.id))
    assert updated is not None
    assert updated.replacement_tracking_url == "https://track/repl-xyz"


def test_update_exchange_store_lookup_failure_returns_503_not_500(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A store-level failure on the pre-update lookup (DB blip, schema drift) must surface as a
    # clean 503, matching this router's "store unavailable" convention -- never a raw 500.
    login(client)

    async def _boom(_id: int) -> object:
        raise RuntimeError("exchange_requests table does not exist")

    monkeypatch.setattr(get_container().exchanges, "get", _boom)

    resp = client.post("/admin/exchanges/1", json={"status": "return_picked_up"})

    assert resp.status_code == 503


def test_update_exchange_rejects_invalid_status(client: TestClient) -> None:
    login(client)
    created = asyncio.run(
        get_container().exchanges.create("gid://o/3", "tavas3", "+919999999999", "S")
    )
    resp = client.post(f"/admin/exchanges/{created.id}", json={"status": "not_a_real_status"})
    assert resp.status_code == 422


def test_conversation_thread_order_summary_empty_line_items(client: TestClient) -> None:
    login(client)
    normalized = "+919876500002"
    order = order_from_webhook_payload(
        {
            "admin_graphql_api_id": "gid://shopify/Order/nolineitems",
            "name": "tavas601",
            "phone": normalized,
            "financial_status": "paid",
            "fulfillment_status": None,
            "tags": "",
            "payment_gateway_names": [],
            "total_price": "100.00",
            "currency": "INR",
            "updated_at": "2026-08-17T10:00:00+05:30",
        }
    )
    assert order is not None
    asyncio.run(get_container().ingest.upsert_order_mirror(order))

    thread_id = asyncio.run(get_container().conversations.get_or_create(normalized))
    resp = client.get(f"/admin/conversations/{thread_id}")

    assert resp.json()["orders"][0]["line_items"] == []


def test_conversation_thread_no_orders_returns_empty_list(client: TestClient) -> None:
    login(client)
    _send_ai_message("+919111222333", "hi", "hello there")

    thread_id = _thread_id_for(client, "+919111222333")
    resp = client.get(f"/admin/conversations/{thread_id}")

    assert resp.status_code == 200
    assert resp.json()["orders"] == []


def test_conversation_thread_multiple_orders_sorted_most_recent_first(
    client: TestClient,
) -> None:
    login(client)
    normalized = "+919555666777"

    older = order_from_webhook_payload(
        {
            "admin_graphql_api_id": "gid://shopify/Order/older",
            "name": "tavas-older",
            "phone": normalized,
            "financial_status": "paid",
            "fulfillment_status": None,
            "tags": "",
            "payment_gateway_names": [],
            "total_price": "500.00",
            "currency": "INR",
            "updated_at": "2026-08-01T00:00:00+05:30",
        }
    )
    newer = order_from_webhook_payload(
        {
            "admin_graphql_api_id": "gid://shopify/Order/newer",
            "name": "tavas-newer",
            "phone": normalized,
            "financial_status": "pending",
            "fulfillment_status": None,
            "tags": "",
            "payment_gateway_names": [],
            "total_price": "700.00",
            "currency": "INR",
            "updated_at": "2026-08-15T00:00:00+05:30",
        }
    )
    assert older is not None and newer is not None
    asyncio.run(get_container().ingest.upsert_order_mirror(older))
    asyncio.run(get_container().ingest.upsert_order_mirror(newer))

    # See test_conversation_thread_includes_order_summary: mirrored-order-only customers are not in
    # the conversations list, so materialize the thread id directly.
    thread_id = asyncio.run(get_container().conversations.get_or_create(normalized))
    resp = client.get(f"/admin/conversations/{thread_id}")

    order_names = [o["order_name"] for o in resp.json()["orders"]]
    assert order_names == ["tavas-newer", "tavas-older"]


def test_conversations_list_includes_customer_name_and_order_names(
    client: TestClient,
) -> None:
    login(client)
    normalized = "+919876500010"
    older = order_from_webhook_payload(
        {
            "admin_graphql_api_id": "gid://shopify/Order/listname-older",
            "name": "tavas700",
            "phone": normalized,
            "financial_status": "paid",
            "fulfillment_status": None,
            "tags": "",
            "payment_gateway_names": [],
            "total_price": "100.00",
            "currency": "INR",
            "updated_at": "2026-08-01T00:00:00+05:30",
            "customer": {
                "admin_graphql_api_id": "gid://shopify/Customer/1",
                "first_name": "Priya",
                "last_name": "Shah",
            },
        }
    )
    newer = order_from_webhook_payload(
        {
            "admin_graphql_api_id": "gid://shopify/Order/listname-newer",
            "name": "tavas701",
            "phone": normalized,
            "financial_status": "pending",
            "fulfillment_status": None,
            "tags": "",
            "payment_gateway_names": [],
            "total_price": "200.00",
            "currency": "INR",
            "updated_at": "2026-08-15T00:00:00+05:30",
            "customer": {
                "admin_graphql_api_id": "gid://shopify/Customer/1",
                "first_name": "Priya",
                "last_name": "Shah",
            },
        }
    )
    assert older is not None and newer is not None
    asyncio.run(get_container().ingest.upsert_order_mirror(older))
    asyncio.run(get_container().ingest.upsert_order_mirror(newer))
    _send_ai_message(normalized, "hi", "hello")  # so this phone is listed at all

    rows = client.get("/admin/conversations").json()["threads"]

    row = next(r for r in rows if r["phone"] == normalized)
    assert row["customer_name"] == "Priya Shah"
    assert set(row["order_names"]) == {"tavas700", "tavas701"}


def test_conversations_list_no_orders_has_null_name_empty_order_names(
    client: TestClient,
) -> None:
    login(client)
    _send_ai_message("+919876500011", "hi", "hello")

    rows = client.get("/admin/conversations").json()["threads"]

    row = next(r for r in rows if r["phone"] == "+919876500011")
    assert row["customer_name"] is None
    assert row["order_names"] == []


def test_conversations_list_order_with_no_customer_name_parts(client: TestClient) -> None:
    login(client)
    normalized = "+919876500012"
    order = order_from_webhook_payload(
        {
            "admin_graphql_api_id": "gid://shopify/Order/noname",
            "name": "tavas702",
            "phone": normalized,
            "financial_status": "paid",
            "fulfillment_status": None,
            "tags": "",
            "payment_gateway_names": [],
            "total_price": "50.00",
            "currency": "INR",
            "updated_at": "2026-08-17T00:00:00+05:30",
        }
    )
    assert order is not None
    asyncio.run(get_container().ingest.upsert_order_mirror(order))
    _send_ai_message(normalized, "hi", "hello")

    rows = client.get("/admin/conversations").json()["threads"]

    row = next(r for r in rows if r["phone"] == normalized)
    assert row["customer_name"] is None
    assert row["order_names"] == ["tavas702"]


def test_conversation_thread_order_summary_includes_customer_address(client: TestClient) -> None:
    login(client)
    normalized = "+919876500040"
    order = order_from_webhook_payload(
        {
            "admin_graphql_api_id": "gid://shopify/Order/addr1",
            "name": "tavas800",
            "phone": normalized,
            "financial_status": "paid",
            "fulfillment_status": None,
            "tags": "",
            "payment_gateway_names": [],
            "total_price": "500.00",
            "currency": "INR",
            "updated_at": "2026-08-17T10:00:00+05:30",
            "customer": {
                "admin_graphql_api_id": "gid://shopify/Customer/40",
                "first_name": "Neha",
                "last_name": "Verma",
            },
            "shipping_address": {
                "address1": "12 MG Road",
                "address2": "Flat 3B",
                "city": "Pune",
                "province": "Maharashtra",
                "zip": "411001",
            },
        }
    )
    assert order is not None
    asyncio.run(get_container().ingest.upsert_order_mirror(order))

    thread_id = asyncio.run(get_container().conversations.get_or_create(normalized))
    resp = client.get(f"/admin/conversations/{thread_id}")

    summary = resp.json()["orders"][0]
    assert summary["customer_name"] == "Neha Verma"
    assert summary["address_line1"] == "12 MG Road"
    assert summary["address_line2"] == "Flat 3B"
    assert summary["city"] == "Pune"
    assert summary["state"] == "Maharashtra"
    assert summary["postal_code"] == "411001"


def test_conversation_thread_order_summary_no_customer_has_null_address(client: TestClient) -> None:
    login(client)
    normalized = "+919876500041"
    order = order_from_webhook_payload(
        {
            "admin_graphql_api_id": "gid://shopify/Order/noaddr",
            "name": "tavas801",
            "phone": normalized,
            "financial_status": "paid",
            "fulfillment_status": None,
            "tags": "",
            "payment_gateway_names": [],
            "total_price": "500.00",
            "currency": "INR",
            "updated_at": "2026-08-17T10:00:00+05:30",
        }
    )
    assert order is not None
    asyncio.run(get_container().ingest.upsert_order_mirror(order))

    thread_id = asyncio.run(get_container().conversations.get_or_create(normalized))
    resp = client.get(f"/admin/conversations/{thread_id}")

    summary = resp.json()["orders"][0]
    assert summary["customer_name"] is None
    assert summary["address_line1"] is None
    assert summary["city"] is None


class _FakeTextSender:
    def __init__(self, result: object) -> None:
        self.calls: list[dict[str, object]] = []
        self._result = result

    async def __call__(self, http, cfg, to, body, timeout=20.0):
        self.calls.append({"to": to, "body": body, "timeout": timeout})
        if isinstance(self._result, Exception):
            raise self._result
        return self._result


class _FakeTemplateSender:
    """Records send_template calls, for the template-resend endpoint's tests. Mirrors
    test_outbox_drain_job.py's FakeSender (same patch target, app.jobs.outbox_drain.send_template
    -- the admin router never calls send_template directly, only via send_inline_outbound)."""

    def __init__(self, result: object) -> None:
        self.calls: list[dict[str, object]] = []
        self._result = result

    async def __call__(
        self,
        http,
        cfg,
        to,
        template_name,
        language,
        body_params,
        button_payloads=(),
        header_image_url=None,
        url_button_suffix=None,
        timeout=20.0,
    ):
        self.calls.append(
            {
                "to": to,
                "template": template_name,
                "language": language,
                "body_params": body_params,
                "button_payloads": list(button_payloads),
                "header_image_url": header_image_url,
                "url_button_suffix": url_button_suffix,
                "timeout": timeout,
            }
        )
        if isinstance(self._result, Exception):
            raise self._result
        return self._result


def _seed_whatsapp_config() -> None:
    c = get_container()
    asyncio.run(c.config.set_secret("whatsapp:access_token", "tok"))
    asyncio.run(c.config.set_secret("whatsapp:app_secret", "sec"))
    asyncio.run(c.config.set_secret("whatsapp:verify_token", "ver"))
    asyncio.run(c.config.set_plain("whatsapp:phone_number_id", "1298805403309058"))
    asyncio.run(c.config.set_plain("whatsapp:waba_id", "2454816495000045"))
    asyncio.run(c.config.set_plain("whatsapp:api_version", "v23.0"))


def test_manual_reply_requires_auth(client: TestClient) -> None:
    resp = client.post("/admin/conversations/1/messages", json={"text": "hi"})
    assert resp.status_code == 401


def test_manual_reply_unknown_thread_id_returns_404(client: TestClient, monkeypatch) -> None:
    login(client)
    _seed_whatsapp_config()
    resp = client.post("/admin/conversations/900000000002/messages", json={"text": "hi"})
    assert resp.status_code == 404


def test_manual_reply_rejects_empty_text(client: TestClient) -> None:
    login(client)
    _seed_whatsapp_config()
    normalized = "+919876500040"
    thread_id = asyncio.run(get_container().conversations.get_or_create(normalized))
    resp = client.post(f"/admin/conversations/{thread_id}/messages", json={"text": "   "})
    assert resp.status_code == 400


def test_manual_reply_sends_persists_and_stamps_the_case(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.channels.whatsapp_sender import SendResult

    login(client)
    _seed_whatsapp_config()
    normalized = "+919876500041"
    thread_id = asyncio.run(get_container().conversations.get_or_create(normalized))

    fake = _FakeTextSender(SendResult(ok=True, status_code=200, wamid="wamid.MANUAL1", error=None))
    monkeypatch.setattr("app.admin.router.send_text", fake)

    resp = client.post(f"/admin/conversations/{thread_id}/messages", json={"text": "On its way!"})

    assert resp.status_code == 200
    assert resp.json() == {"ok": True, "wamid": "wamid.MANUAL1"}
    assert fake.calls == [{"to": normalized, "body": "On its way!", "timeout": 20.0}]

    messages = asyncio.run(
        get_container().conversations.find_messages_by_user_id(normalized, limit=10)
    )
    assert messages[-1].role == "assistant"
    assert messages[-1].content == "On its way!"
    assert messages[-1].sender == "admin"

    # Case tracking (not the 24h pause) now records the human takeover.
    case = asyncio.run(get_container().cases.get_open(thread_id))
    assert case is not None
    assert case.last_human_reply_at is not None


def test_manual_reply_marks_the_customers_unanswered_messages_answered(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.channels.whatsapp_sender import SendResult

    login(client)
    _seed_whatsapp_config()
    store = get_container().conversations
    thread_id = asyncio.run(store.get_or_create("+919876500043"))
    asyncio.run(store.append_inbound(thread_id, "where is it", None))
    asyncio.run(store.append_inbound(thread_id, "hello??", None))
    fake = _FakeTextSender(SendResult(ok=True, status_code=200, wamid="wamid.M3", error=None))
    monkeypatch.setattr("app.admin.router.send_text", fake)

    resp = client.post(f"/admin/conversations/{thread_id}/messages", json={"text": "On it"})

    assert resp.status_code == 200
    assert asyncio.run(store.unanswered_user_messages(thread_id)) == []


def test_leftover_clear_failure_after_a_sent_manual_reply_still_succeeds(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from app.channels.whatsapp_sender import SendResult

    login(client)
    _seed_whatsapp_config()
    store = get_container().conversations
    normalized = "+919876500045"
    thread_id = asyncio.run(store.get_or_create(normalized))
    fake = _FakeTextSender(SendResult(ok=True, status_code=200, wamid="wamid.M5", error=None))
    monkeypatch.setattr("app.admin.router.send_text", fake)

    async def boom(*args: object, **kwargs: object) -> None:
        raise RuntimeError("db blip secret-detail")

    attached: list[tuple[int, str]] = []
    real_attach = store.set_message_wamid

    async def spy_attach(message_id: int, wamid: str) -> None:
        attached.append((message_id, wamid))
        await real_attach(message_id, wamid)

    monkeypatch.setattr(store, "set_message_wamid", spy_attach)
    monkeypatch.setattr(store, "unanswered_user_messages", boom)
    monkeypatch.setattr(store, "mark_answered", boom)

    with caplog.at_level("INFO"):
        resp = client.post(f"/admin/conversations/{thread_id}/messages", json={"text": "On it"})

    assert resp.status_code == 200
    assert resp.json() == {"ok": True, "wamid": "wamid.M5"}
    assert [w for _, w in attached] == ["wamid.M5"]
    assert "admin_manual_reply" in caplog.text and "outcome=success" in caplog.text
    assert "secret-detail" not in caplog.text
    from datetime import UTC, datetime, timedelta

    count = asyncio.run(
        get_container().health.count_events(
            ["turn_fallback"], datetime.now(UTC) - timedelta(minutes=1)
        )
    )
    assert count == 1


def test_failed_manual_reply_leaves_the_customers_messages_unanswered(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.channels.whatsapp_sender import SendResult

    login(client)
    _seed_whatsapp_config()
    store = get_container().conversations
    thread_id = asyncio.run(store.get_or_create("+919876500044"))
    asyncio.run(store.append_inbound(thread_id, "where is it", None))
    fake = _FakeTextSender(SendResult(ok=False, status_code=500, wamid=None, error="boom"))
    monkeypatch.setattr("app.admin.router.send_text", fake)

    client.post(f"/admin/conversations/{thread_id}/messages", json={"text": "On it"})

    assert len(asyncio.run(store.unanswered_user_messages(thread_id))) == 1


def test_manual_reply_send_mode_off_still_sends(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A manual admin reply deliberately bypasses the send_mode kill switch (design decision)."""
    from app.channels.whatsapp_sender import SendResult

    login(client)
    _seed_whatsapp_config()
    normalized = "+919876500042"
    thread_id = asyncio.run(get_container().conversations.get_or_create(normalized))

    from app.admin.controls import save_controls

    asyncio.run(
        save_controls(
            get_container().config,
            AdminControls(
                send_mode="off",
                allowlist_phones=[],
                owner_alert_number="",
                default_language="en",
            ),
        )
    )

    fake = _FakeTextSender(SendResult(ok=True, status_code=200, wamid="wamid.MANUAL2", error=None))
    monkeypatch.setattr("app.admin.router.send_text", fake)

    resp = client.post(f"/admin/conversations/{thread_id}/messages", json={"text": "hello"})

    assert resp.status_code == 200
    assert len(fake.calls) == 1


def test_manual_reply_reports_send_failure(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.channels.whatsapp_sender import WhatsAppSendError

    login(client)
    _seed_whatsapp_config()
    normalized = "+919876500043"
    thread_id = asyncio.run(get_container().conversations.get_or_create(normalized))

    fake = _FakeTextSender(WhatsAppSendError("timeout"))
    monkeypatch.setattr("app.admin.router.send_text", fake)

    resp = client.post(f"/admin/conversations/{thread_id}/messages", json={"text": "hello"})

    assert resp.status_code == 502
    assert resp.json()["ok"] is False

    messages = asyncio.run(
        get_container().conversations.find_messages_by_user_id(normalized, limit=10)
    )
    assert messages[-1].content == "hello"
    assert messages[-1].sender == "admin"
    # A failed send (no wamid ever arrived) is marked "failed" so the UI shows the red "!" tick
    # instead of a misleading grey "sent" tick, and delivery_retry never treats it as sent.
    assert messages[-1].delivery_status == "failed"

    # A failed send must NOT pause/mute the AI (unlike the customer-initiated handoff path): a
    # persistently failing send would otherwise silently mute the AI for 24h with no owner alert.
    paused_until = asyncio.run(get_container().conversations.get_paused_until(thread_id))
    assert paused_until is None


def test_manual_reply_marks_failed_when_result_not_ok(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A non-ok SendResult (send returned but Meta rejected it) also marks the row failed and
    surfaces Meta's error, without pausing the AI."""
    from app.channels.whatsapp_sender import SendResult

    login(client)
    _seed_whatsapp_config()
    normalized = "+919876500045"
    thread_id = asyncio.run(get_container().conversations.get_or_create(normalized))

    fake = _FakeTextSender(
        SendResult(ok=False, status_code=400, wamid=None, error="invalid recipient")
    )
    monkeypatch.setattr("app.admin.router.send_text", fake)

    resp = client.post(f"/admin/conversations/{thread_id}/messages", json={"text": "hello"})

    assert resp.status_code == 502
    assert resp.json() == {"ok": False, "error": "invalid recipient"}

    messages = asyncio.run(
        get_container().conversations.find_messages_by_user_id(normalized, limit=10)
    )
    assert messages[-1].delivery_status == "failed"
    paused_until = asyncio.run(get_container().conversations.get_paused_until(thread_id))
    assert paused_until is None


def test_manual_reply_returns_503_and_marks_failed_when_whatsapp_unconfigured(
    client: TestClient,
) -> None:
    """With no WhatsApp config, the send can't happen: return 503 and mark the persisted row
    failed so it shows the red "!" tick and never looks like a delivered message."""
    login(client)
    # Deliberately do NOT call _seed_whatsapp_config() -> load_whatsapp_config returns None.
    normalized = "+919876500046"
    thread_id = asyncio.run(get_container().conversations.get_or_create(normalized))

    resp = client.post(f"/admin/conversations/{thread_id}/messages", json={"text": "hello"})

    assert resp.status_code == 503

    messages = asyncio.run(
        get_container().conversations.find_messages_by_user_id(normalized, limit=10)
    )
    assert messages[-1].content == "hello"
    assert messages[-1].delivery_status == "failed"
    paused_until = asyncio.run(get_container().conversations.get_paused_until(thread_id))
    assert paused_until is None


def test_manual_reply_row_visible_to_memory_and_retry(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End-to-end: a row CREATED BY THE ENDPOINT (via a real POST) must be visible to the AI's
    memory window (core/memory.history_for) and findable by delivery_retry's wamid lookup."""
    from app.channels.whatsapp_sender import SendResult
    from app.core.memory import history_for, open_conversation

    login(client)
    _seed_whatsapp_config()
    normalized = "+919876500047"
    thread_id = asyncio.run(get_container().conversations.get_or_create(normalized))

    fake = _FakeTextSender(
        SendResult(ok=True, status_code=200, wamid="wamid.MANUAL_E2E", error=None)
    )
    monkeypatch.setattr("app.admin.router.send_text", fake)

    resp = client.post(f"/admin/conversations/{thread_id}/messages", json={"text": "shipped today"})
    assert resp.status_code == 200

    # (1) The manually-sent row is replayed into the AI's memory window as an assistant turn.
    store = get_container().conversations
    history = asyncio.run(history_for(store, asyncio.run(open_conversation(store, normalized))))
    assert any(m.role == "assistant" and m.content == "shipped today" for m in history)

    # (2) The same row is findable by delivery_retry via its wamid (so a delivery-failure webhook
    # could resend it), proving the endpoint's output is on the standard retry path.
    info = asyncio.run(get_container().conversations.get_message_retry_info("wamid.MANUAL_E2E"))
    assert info is not None
    assert info.content == "shipped today"


def test_conversation_thread_reports_sender_on_manual_reply(client: TestClient) -> None:
    login(client)
    normalized = "+919876500044"
    thread_id = asyncio.run(get_container().conversations.get_or_create(normalized))
    asyncio.run(
        get_container().conversations.append_message(
            thread_id, "assistant", "manual text", sender="admin"
        )
    )

    resp = client.get(f"/admin/conversations/{thread_id}")

    assert resp.status_code == 200
    ai_entries = [e for e in resp.json()["entries"] if e["type"] == "ai_reply"]
    assert ai_entries[-1]["sender"] == "admin"


def _seed_order_for_thread(
    order_name: str = "tavas5001",
    phone: str = "+919876500050",
    order_gid: str = "gid://shopify/Order/50001",
    cancelled_at: str | None = None,
    fulfilled: bool = False,
    payment_gateway_names: list[str] | None = None,
    shipment_status: str | None = None,
    mapping_status: str = "pending",
    tracking_number: str | None = "AWB50001",
) -> int:
    gateways = (
        payment_gateway_names if payment_gateway_names is not None else ["Cash on Delivery (COD)"]
    )
    is_cod = any("cash on delivery" in g.lower() for g in gateways)
    # An order_mappings row (status pending by default) is needed for v2_cod's awaits-answer gate
    # (the Confirm-button template is only offered/sent while the order still awaits an answer).
    order_number = int(order_gid.rsplit("/", 1)[-1])
    asyncio.run(
        get_container().ingest.ingest_order_created(
            f"wh-seed-{order_gid}",
            "orders/create",
            MappingUpsert(
                order_gid=order_gid,
                order_name=order_name,
                order_number_int=order_number,
                phone_e164=phone,
                customer_name="Test",
                email=None,
                language="en",
                financial_status_at_create="pending",
                is_cod=is_cod,
            ),
            OutboundDraft(
                dedupe_key=f"order_created:{order_gid}",
                kind="order_confirmation",
                phone_e164=phone,
                payload_json="{}",
            ),
        )
    )
    if mapping_status != "pending":
        asyncio.run(get_container().ingest.set_mapping_status(order_gid, mapping_status))
    # NOTE: find_mirrored_orders_by_phone (used by both new endpoints) reads from the order
    # MIRROR (ingest.upsert_order_mirror), not from order_mappings -- ingest_order_created alone
    # (the pattern used by _ingest_one/_seed_outbound_at above) would leave the mirror empty and
    # every order lookup 404. Build a real Order via the same order_from_webhook_payload path
    # test_conversation_thread_includes_order_summary already uses, and mirror it directly.
    order = order_from_webhook_payload(
        {
            "admin_graphql_api_id": order_gid,
            "name": order_name,
            "phone": phone,
            "financial_status": "pending",
            "fulfillment_status": "fulfilled" if fulfilled else None,
            "cancelled_at": cancelled_at,
            "tags": "",
            "payment_gateway_names": (
                payment_gateway_names
                if payment_gateway_names is not None
                else ["Cash on Delivery (COD)"]
            ),
            "total_price": "999.00",
            "currency": "INR",
            "updated_at": "2026-08-19T10:00:00+05:30",
        }
    )
    assert order is not None
    asyncio.run(get_container().ingest.upsert_order_mirror(order))
    if fulfilled:
        from app.shopify.models import Fulfillment

        ff_gid = "gid://shopify/Fulfillment/50001"
        asyncio.run(
            get_container().ingest.upsert_fulfillment(
                order_gid,
                Fulfillment(
                    gid=ff_gid,
                    status="success",
                    tracking_company="Delhivery",
                    tracking_number=tracking_number,
                    tracking_url=(
                        f"https://track.example/{tracking_number}"
                        if tracking_number is not None
                        else None
                    ),
                ),
            )
        )
        if shipment_status is not None:
            asyncio.run(
                get_container().ingest.set_fulfillment_shipment_status(ff_gid, shipment_status)
            )
    return asyncio.run(get_container().conversations.get_or_create(phone))


def test_list_templates_requires_auth(client: TestClient) -> None:
    resp = client.get("/admin/conversations/1/templates")
    assert resp.status_code == 401


def test_list_templates_unknown_thread_returns_404(client: TestClient) -> None:
    login(client)
    resp = client.get("/admin/conversations/900000000003/templates")
    assert resp.status_code == 404


def _template_keys(resp) -> set[str]:
    return {t["key"] for t in resp.json()["orders"][0]["templates"]}


def test_list_templates_fulfilled_cod_order_offers_the_v2_set(client: TestClient) -> None:
    login(client)
    # A fulfilled (with AWB), non-cancelled COD order: v2_cod + the four URL-button fulfillment
    # templates + v2_delivered. NOT v2_prepaid (it is COD) and NOT v2_rto (not RTO).
    thread_id = _seed_order_for_thread(fulfilled=True)
    resp = client.get(f"/admin/conversations/{thread_id}/templates")
    assert resp.status_code == 200
    data = resp.json()
    assert len(data["orders"]) == 1
    assert _template_keys(resp) == {
        "v2_cod",
        "v2_dispatched",
        "v2_out_for_delivery",
        "v2_delivered",
        "v2_delayed",
        "v2_in_city",
    }
    cod = next(t for t in data["orders"][0]["templates"] if t["key"] == "v2_cod")
    assert cod["has_buttons"] is True
    order_id_field = next(f for f in cod["fields"] if f["key"] == "order_id")
    assert order_id_field["value"] == "tavas5001"
    # The pinned order-identity field is shown read-only in the dialog form.
    assert order_id_field["read_only"] is True


def test_list_templates_unfulfilled_cod_order_offers_only_v2_cod(client: TestClient) -> None:
    login(client)
    thread_id = _seed_order_for_thread(phone="+919876500061", fulfilled=False)
    resp = client.get(f"/admin/conversations/{thread_id}/templates")
    assert resp.status_code == 200
    # No fulfillment -> no fulfillment-status templates; COD gateway -> v2_cod, not v2_prepaid.
    assert _template_keys(resp) == {"v2_cod"}


def test_list_templates_prepaid_order_offers_v2_prepaid_not_v2_cod(client: TestClient) -> None:
    login(client)
    thread_id = _seed_order_for_thread(
        phone="+919876500062",
        payment_gateway_names=["Razorpay"],
    )
    resp = client.get(f"/admin/conversations/{thread_id}/templates")
    assert resp.status_code == 200
    # v2_cod carries the live Confirm button, so it is gated on the gateway-only COD check; a
    # prepaid order gets v2_prepaid instead (mutually exclusive, mirroring the automatic routing).
    assert _template_keys(resp) == {"v2_prepaid"}


def test_list_templates_cancelled_order_offers_nothing(client: TestClient) -> None:
    login(client)
    # Cancelled: no confirmation templates (their buttons make no sense) AND no fulfillment-status
    # templates (a cancelled order must not be told it is shipped/delivered).
    thread_id = _seed_order_for_thread(
        phone="+919876500060",
        cancelled_at="2026-08-19T09:00:00+05:30",
        fulfilled=True,
    )
    resp = client.get(f"/admin/conversations/{thread_id}/templates")
    assert resp.status_code == 200
    assert resp.json()["orders"][0]["templates"] == []


def test_list_templates_rto_order_offers_v2_rto(client: TestClient) -> None:
    login(client)
    thread_id = _seed_order_for_thread(
        phone="+919876500064",
        fulfilled=True,
        shipment_status="rto",
    )
    resp = client.get(f"/admin/conversations/{thread_id}/templates")
    assert resp.status_code == 200
    assert "v2_rto" in _template_keys(resp)


def test_list_templates_prefills_hindi_for_hindi_customer(client: TestClient) -> None:
    login(client)
    phone = "+919876500065"
    thread_id = _seed_order_for_thread(phone=phone, fulfilled=True)
    asyncio.run(get_container().ingest.set_customer_language(phone, "hi"))
    resp = client.get(f"/admin/conversations/{thread_id}/templates")
    assert resp.status_code == 200
    in_city = next(
        t for t in resp.json()["orders"][0]["templates"] if t["key"] == "v2_in_city"
    )
    delivery_date = next(f for f in in_city["fields"] if f["key"] == "delivery_date")
    # No expected date stored -> the Hindi "soon" phrase, proving the prefill uses the customer's
    # saved language (the English default would be "very soon").
    assert delivery_date["value"] == "जल्द ही"


def test_send_template_requires_auth(client: TestClient) -> None:
    resp = client.post(
        "/admin/conversations/1/templates",
        json={"order_name": "tavas1", "template": "v2_dispatched", "values": {}},
    )
    assert resp.status_code == 401


def test_send_template_rejects_unknown_template_key(client: TestClient) -> None:
    login(client)
    _seed_whatsapp_config()
    thread_id = _seed_order_for_thread(phone="+919876500051")
    resp = client.post(
        f"/admin/conversations/{thread_id}/templates",
        json={"order_name": "tavas5001", "template": "not_a_real_template", "values": {}},
    )
    assert resp.status_code == 400


def test_send_template_rejects_unknown_order_name(client: TestClient) -> None:
    login(client)
    _seed_whatsapp_config()
    thread_id = _seed_order_for_thread(phone="+919876500052", fulfilled=True)
    resp = client.post(
        f"/admin/conversations/{thread_id}/templates",
        json={"order_name": "tavas_does_not_exist", "template": "v2_dispatched", "values": {}},
    )
    assert resp.status_code == 404


def test_send_template_v2_cod_rejected_for_prepaid_order(client: TestClient) -> None:
    # The POST send path must re-apply the same tmpl.applies filter as the GET list endpoint. A
    # direct POST of v2_cod (the only template with a live Confirm button) for a PREPAID order must
    # be rejected outright with 400 rather than silently emit a dead order:confirm button.
    login(client)
    _seed_whatsapp_config()
    thread_id = _seed_order_for_thread(
        order_name="tavas5090",
        phone="+919876500090",
        payment_gateway_names=["Razorpay"],
    )
    resp = client.post(
        f"/admin/conversations/{thread_id}/templates",
        json={"order_name": "tavas5090", "template": "v2_cod", "values": {}},
    )
    assert resp.status_code == 400


def test_send_template_v2_rto_rejected_for_non_rto_order(client: TestClient) -> None:
    # v2_rto only applies once the courier has marked the parcel RTO; a manual RTO message to a
    # live parcel would mislead the customer, so a direct POST for a non-RTO order is 400.
    login(client)
    _seed_whatsapp_config()
    thread_id = _seed_order_for_thread(
        order_name="tavas5092",
        phone="+919876500092",
        fulfilled=True,
    )
    resp = client.post(
        f"/admin/conversations/{thread_id}/templates",
        json={"order_name": "tavas5092", "template": "v2_rto", "values": {}},
    )
    assert resp.status_code == 400


def test_send_template_v2_rto_succeeds_for_rto_order(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.admin.controls import AdminControls, save_controls
    from app.channels.whatsapp_sender import SendResult

    login(client)
    _seed_whatsapp_config()
    asyncio.run(save_controls(get_container().config, AdminControls(send_mode="live")))
    thread_id = _seed_order_for_thread(
        order_name="tavas5093",
        phone="+919876500093",
        fulfilled=True,
        shipment_status="rto",
    )
    fake = _FakeTemplateSender(SendResult(ok=True, status_code=200, wamid="w.RTO", error=None))
    monkeypatch.setattr("app.jobs.outbox_drain.send_template", fake)
    resp = client.post(
        f"/admin/conversations/{thread_id}/templates",
        json={"order_name": "tavas5093", "template": "v2_rto", "values": {}},
    )
    assert resp.status_code == 200
    assert resp.json() == {"ok": True, "status": "sent"}
    assert fake.calls[0]["template"] == "v2_rto"
    # RTO carries no URL button and no header image.
    assert fake.calls[0]["url_button_suffix"] is None
    assert fake.calls[0]["header_image_url"] is None


def test_send_template_v2_cod_confirm_button_uses_server_resolved_gid(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.admin.controls import AdminControls, save_controls
    from app.channels.whatsapp_sender import SendResult

    login(client)
    _seed_whatsapp_config()
    asyncio.run(save_controls(get_container().config, AdminControls(send_mode="live")))
    thread_id = _seed_order_for_thread(order_name="tavas5003", phone="+919876500054")

    fake = _FakeTemplateSender(SendResult(ok=True, status_code=200, wamid="w.TPL2", error=None))
    monkeypatch.setattr("app.jobs.outbox_drain.send_template", fake)

    # The request tries to smuggle an unrelated gid inside `values`; it must be ignored, since the
    # button payload is always the server-resolved order gid and `values` never carries a gid.
    resp = client.post(
        f"/admin/conversations/{thread_id}/templates",
        json={
            "order_name": "tavas5003",
            "template": "v2_cod",
            "values": {"gid": "gid://shopify/Order/ATTACKER"},
        },
    )
    assert resp.status_code == 200
    call = fake.calls[0]
    assert call["template"] == "v2_cod"
    # v2_cod emits a SINGLE Confirm button (matching the automatic v2 send), not confirm+cancel.
    assert call["button_payloads"] == ["order:confirm:gid://shopify/Order/50001"]
    # Named params: body_params is a dict keyed by the v2 param names.
    assert isinstance(call["body_params"], dict)
    assert call["body_params"]["order_id"] == "tavas5003"


def test_send_template_v2_dispatched_carries_server_awb_and_edited_courier(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.admin.controls import AdminControls, save_controls
    from app.channels.whatsapp_sender import SendResult

    login(client)
    _seed_whatsapp_config()
    asyncio.run(save_controls(get_container().config, AdminControls(send_mode="live")))
    thread_id = _seed_order_for_thread(
        order_name="tavas5002",
        phone="+919876500053",
        fulfilled=True,
    )

    fake = _FakeTemplateSender(SendResult(ok=True, status_code=200, wamid="w.TPL1", error=None))
    monkeypatch.setattr("app.jobs.outbox_drain.send_template", fake)

    resp = client.post(
        f"/admin/conversations/{thread_id}/templates",
        json={
            "order_name": "tavas5002",
            "template": "v2_dispatched",
            "values": {"courier_name": "BlueDart"},
        },
    )
    assert resp.status_code == 200
    assert resp.json() == {"ok": True, "status": "sent"}
    call = fake.calls[0]
    assert call["template"] == "v2_dispatched"
    assert isinstance(call["body_params"], dict)
    assert call["body_params"]["courier_name"] == "BlueDart"  # admin-edited override
    # The URL-button AWB suffix is server-built from the mirrored fulfillment, never from `values`.
    assert call["url_button_suffix"] == "AWB50001"
    assert call["button_payloads"] == []


def test_send_template_url_suffix_not_overridable_by_request(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.admin.controls import AdminControls, save_controls
    from app.channels.whatsapp_sender import SendResult

    login(client)
    _seed_whatsapp_config()
    asyncio.run(save_controls(get_container().config, AdminControls(send_mode="live")))
    thread_id = _seed_order_for_thread(
        order_name="tavas5099",
        phone="+919876500099",
        fulfilled=True,
    )
    fake = _FakeTemplateSender(SendResult(ok=True, status_code=200, wamid="w.U", error=None))
    monkeypatch.setattr("app.jobs.outbox_drain.send_template", fake)
    resp = client.post(
        f"/admin/conversations/{thread_id}/templates",
        json={
            "order_name": "tavas5099",
            "template": "v2_dispatched",
            # Try to smuggle a tracking suffix / url; neither is a template field, so both are
            # dropped and the server AWB wins.
            "values": {"url_suffix": "EVIL", "awb": "EVIL", "tracking_link": "EVIL"},
        },
    )
    assert resp.status_code == 200
    assert fake.calls[0]["url_button_suffix"] == "AWB50001"


def test_send_template_header_image_is_server_built(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.admin.controls import AdminControls, save_controls
    from app.channels.whatsapp_sender import SendResult

    login(client)
    _seed_whatsapp_config()
    asyncio.run(save_controls(get_container().config, AdminControls(send_mode="live")))
    # A configured fallback image is the server-built header when no product image is resolvable.
    asyncio.run(
        get_container().config.set_plain(
            "template_fallback_image_url", "https://cdn.example/logo.png"
        )
    )
    thread_id = _seed_order_for_thread(order_name="tavas5007", phone="+919876500058")
    fake = _FakeTemplateSender(SendResult(ok=True, status_code=200, wamid="w.IMG", error=None))
    monkeypatch.setattr("app.jobs.outbox_drain.send_template", fake)
    resp = client.post(
        f"/admin/conversations/{thread_id}/templates",
        json={
            "order_name": "tavas5007",
            "template": "v2_cod",
            # No image field exists on any template, so a smuggled image_url is simply dropped.
            "values": {"image_url": "https://evil.example/x.png"},
        },
    )
    assert resp.status_code == 200
    assert fake.calls[0]["header_image_url"] == "https://cdn.example/logo.png"


def test_send_template_edit_applies_only_to_sent_language_not_hindi(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An admin text edit applies only to the language actually sent. The stored body_params_hi
    keeps the order's own Hindi defaults, so a later Hindi language-switch resend never carries the
    admin's English free text."""
    from app.admin.controls import AdminControls, save_controls
    from app.admin.template_catalog import build_template_params
    from app.channels.whatsapp_sender import SendResult

    login(client)
    _seed_whatsapp_config()
    asyncio.run(save_controls(get_container().config, AdminControls(send_mode="live")))
    # An English customer (no stored language -> en). The seeded order carries no customer record,
    # so the derived customer_name default is the EMPTY placeholder, distinct from the edit.
    thread_id = _seed_order_for_thread(order_name="tavas5050", phone="+919876500050")

    drafts: list[object] = []
    real_enqueue = get_container().ingest.enqueue_outbound

    async def _capture(draft):
        drafts.append(draft)
        return await real_enqueue(draft)

    monkeypatch.setattr(get_container().ingest, "enqueue_outbound", _capture)
    fake = _FakeTemplateSender(SendResult(ok=True, status_code=200, wamid="w.LANG", error=None))
    monkeypatch.setattr("app.jobs.outbox_drain.send_template", fake)

    resp = client.post(
        f"/admin/conversations/{thread_id}/templates",
        json={
            "order_name": "tavas5050",
            "template": "v2_cod",
            "values": {"customer_name": "Edited Name"},
        },
    )
    assert resp.status_code == 200
    # The sent (English) body carries the edit.
    assert fake.calls[0]["language"] == "en"
    assert fake.calls[0]["body_params"]["customer_name"] == "Edited Name"
    # The stored Hindi copy equals the order's DERIVED Hindi default (NOT the English edit).
    order = asyncio.run(get_container().ingest.get_mirrored_order("gid://shopify/Order/50001"))
    assert order is not None
    _, derived_hi = build_template_params("v2_cod", order)
    payload = json.loads(drafts[0].payload_json)
    assert payload["body_params"]["customer_name"] == "Edited Name"
    assert payload["body_params_hi"]["customer_name"] == derived_hi["customer_name"]
    assert payload["body_params_hi"]["customer_name"] != "Edited Name"


def test_send_template_hindi_customer_edit_lands_in_hi_only(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Hindi customer's edit lands in the Hindi body (the sent language). build_payload stores
    only the sent-language body_params (+ body_params_hi), so the edit is confined to Hindi and the
    product fields keep their order-derived Hindi defaults."""
    from app.admin.controls import AdminControls, save_controls
    from app.admin.template_catalog import build_template_params
    from app.channels.whatsapp_sender import SendResult

    login(client)
    _seed_whatsapp_config()
    asyncio.run(save_controls(get_container().config, AdminControls(send_mode="live")))
    phone = "+919876500071"
    order_gid = "gid://shopify/Order/50071"
    thread_id = _seed_order_for_thread(order_name="tavas5071", phone=phone, order_gid=order_gid)
    asyncio.run(get_container().ingest.set_customer_language(phone, "hi"))

    drafts: list[object] = []
    real_enqueue = get_container().ingest.enqueue_outbound

    async def _capture(draft):
        drafts.append(draft)
        return await real_enqueue(draft)

    monkeypatch.setattr(get_container().ingest, "enqueue_outbound", _capture)
    fake = _FakeTemplateSender(SendResult(ok=True, status_code=200, wamid="w.HIEDIT", error=None))
    monkeypatch.setattr("app.jobs.outbox_drain.send_template", fake)

    resp = client.post(
        f"/admin/conversations/{thread_id}/templates",
        json={
            "order_name": "tavas5071",
            "template": "v2_cod",
            "values": {"customer_name": "संपादित नाम"},
        },
    )
    assert resp.status_code == 200
    assert fake.calls[0]["language"] == "hi"
    assert fake.calls[0]["body_params"]["customer_name"] == "संपादित नाम"
    # A non-edited product field keeps the order's own derived Hindi default (only the edited
    # customer_name changed).
    order = asyncio.run(get_container().ingest.get_mirrored_order(order_gid))
    assert order is not None
    _, derived_hi = build_template_params("v2_cod", order)
    payload = json.loads(drafts[0].payload_json)
    assert payload["body_params_hi"]["customer_name"] == "संपादित नाम"
    assert payload["body_params_hi"]["product_name"] == derived_hi["product_name"]


def test_send_template_hindi_customer_sends_hindi(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.admin.controls import AdminControls, save_controls
    from app.channels.whatsapp_sender import SendResult

    login(client)
    _seed_whatsapp_config()
    asyncio.run(save_controls(get_container().config, AdminControls(send_mode="live")))
    phone = "+919876500067"
    thread_id = _seed_order_for_thread(order_name="tavas5067", phone=phone, fulfilled=True)
    asyncio.run(get_container().ingest.set_customer_language(phone, "hi"))
    fake = _FakeTemplateSender(SendResult(ok=True, status_code=200, wamid="w.HI", error=None))
    monkeypatch.setattr("app.jobs.outbox_drain.send_template", fake)
    resp = client.post(
        f"/admin/conversations/{thread_id}/templates",
        json={"order_name": "tavas5067", "template": "v2_in_city", "values": {}},
    )
    assert resp.status_code == 200
    assert fake.calls[0]["language"] == "hi"
    assert fake.calls[0]["body_params"]["delivery_date"] == "जल्द ही"


def test_send_template_blank_field_sends_placeholder_not_empty_string(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Meta rejects an empty template body parameter, so a whitespace-only edit must collapse to
    EMPTY_PARAM_PLACEHOLDER, never be sent as ""."""
    from app.admin.controls import AdminControls, save_controls
    from app.channels.copy import EMPTY_PARAM_PLACEHOLDER
    from app.channels.whatsapp_sender import SendResult

    login(client)
    _seed_whatsapp_config()
    asyncio.run(save_controls(get_container().config, AdminControls(send_mode="live")))
    thread_id = _seed_order_for_thread(order_name="tavas5006", phone="+919876500057")

    fake = _FakeTemplateSender(SendResult(ok=True, status_code=200, wamid="w.TPL5", error=None))
    monkeypatch.setattr("app.jobs.outbox_drain.send_template", fake)

    resp = client.post(
        f"/admin/conversations/{thread_id}/templates",
        json={
            "order_name": "tavas5006",
            "template": "v2_cod",
            "values": {"customer_name": "   \n\t  "},
        },
    )
    assert resp.status_code == 200
    body_params = fake.calls[0]["body_params"]
    assert isinstance(body_params, dict)
    assert body_params["customer_name"] == EMPTY_PARAM_PLACEHOLDER
    assert "" not in body_params.values()


def test_send_template_order_id_pinned_to_server_value_ignoring_override(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The admin-editable order_id field must be force-overwritten with the server-resolved
    order.name, so the visible order text can never desync from the server-built button/URL."""
    from app.admin.controls import AdminControls, save_controls
    from app.channels.whatsapp_sender import SendResult

    login(client)
    _seed_whatsapp_config()
    asyncio.run(save_controls(get_container().config, AdminControls(send_mode="live")))
    thread_id = _seed_order_for_thread(order_name="tavas5007", phone="+919876500058")

    fake = _FakeTemplateSender(SendResult(ok=True, status_code=200, wamid="w.TPL6", error=None))
    monkeypatch.setattr("app.jobs.outbox_drain.send_template", fake)

    resp = client.post(
        f"/admin/conversations/{thread_id}/templates",
        json={
            "order_name": "tavas5007",
            "template": "v2_cod",
            "values": {"order_id": "some-other-order"},
        },
    )
    assert resp.status_code == 200
    body_params = fake.calls[0]["body_params"]
    assert isinstance(body_params, dict)
    assert body_params["order_id"] == "tavas5007"  # server value, NOT the submitted override


def test_send_template_drops_values_key_not_in_template_field_list(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A `values` key that is not one of the picked template's fields must never appear anywhere in
    the body_params sent to Meta."""
    from app.admin.controls import AdminControls, save_controls
    from app.channels.whatsapp_sender import SendResult

    login(client)
    _seed_whatsapp_config()
    asyncio.run(save_controls(get_container().config, AdminControls(send_mode="live")))
    thread_id = _seed_order_for_thread(order_name="tavas5008", phone="+919876500059")

    fake = _FakeTemplateSender(SendResult(ok=True, status_code=200, wamid="w.TPL7", error=None))
    monkeypatch.setattr("app.jobs.outbox_drain.send_template", fake)

    resp = client.post(
        f"/admin/conversations/{thread_id}/templates",
        json={
            "order_name": "tavas5008",
            "template": "v2_cod",
            "values": {
                "customer_name": "Legit",
                "gid": "gid://shopify/Order/999",
                "unexpected_key": "x",
            },
        },
    )
    assert resp.status_code == 200
    body_params = fake.calls[0]["body_params"]
    assert isinstance(body_params, dict)
    assert "gid" not in body_params
    assert "unexpected_key" not in body_params
    assert "gid://shopify/Order/999" not in body_params.values()
    assert "x" not in body_params.values()


def test_send_template_kill_switch_off_leaves_it_queued_not_failed(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unlike send_manual_reply's free text, a template resend respects send_mode -- the same
    pipeline as every automatic template send. send_inline_outbound leaves an 'off'-mode row queued
    for the backstop drain; enqueuing successfully is reported {"ok": true, "status": "queued"}."""
    from app.admin.controls import AdminControls, save_controls
    from app.channels.whatsapp_sender import SendResult

    login(client)
    _seed_whatsapp_config()
    thread_id = _seed_order_for_thread(
        order_name="tavas5004",
        phone="+919876500055",
        fulfilled=True,
    )
    asyncio.run(
        save_controls(
            get_container().config,
            AdminControls(
                send_mode="off",
                allowlist_phones=[],
                owner_alert_number="",
                default_language="en",
            ),
        )
    )

    fake = _FakeTemplateSender(SendResult(ok=True, status_code=200, wamid="w.TPL3", error=None))
    monkeypatch.setattr("app.jobs.outbox_drain.send_template", fake)

    resp = client.post(
        f"/admin/conversations/{thread_id}/templates",
        json={"order_name": "tavas5004", "template": "v2_delivered", "values": {}},
    )
    assert resp.status_code == 200
    assert resp.json() == {"ok": True, "status": "queued"}
    assert len(fake.calls) == 0  # never reached Meta -- send_mode="off" left the row queued


def test_send_template_mirror_read_failure_returns_503_no_send(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The template-resend read GATES a send (incl. v2_cod's live Confirm button). A store-level
    failure on the mirror read must surface as a clean 503 -- distinct from the 404 for a genuinely
    absent order -- and never enqueue/send."""
    from app.admin.controls import AdminControls, save_controls
    from app.channels.whatsapp_sender import SendResult

    login(client)
    _seed_whatsapp_config()
    thread_id = _seed_order_for_thread(
        order_name="tavas5006",
        phone="+919876500057",
        fulfilled=True,
    )
    asyncio.run(save_controls(get_container().config, AdminControls(send_mode="live")))

    fake = _FakeTemplateSender(SendResult(ok=True, status_code=200, wamid="w.TPL5", error=None))
    monkeypatch.setattr("app.jobs.outbox_drain.send_template", fake)

    async def _boom(phone: str, limit: int = 100) -> list[object]:
        raise RuntimeError("mirror column missing")

    monkeypatch.setattr(get_container().ingest, "find_mirrored_orders_by_phone", _boom)

    resp = client.post(
        f"/admin/conversations/{thread_id}/templates",
        json={"order_name": "tavas5006", "template": "v2_delivered", "values": {}},
    )
    assert resp.status_code == 503
    assert resp.json()["detail"] == "order store unavailable"
    assert len(fake.calls) == 0  # gated before any enqueue/send


def test_send_template_allowlist_miss_reports_success_not_failure(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A phone not on the allowlist is a POLICY-WITHHELD send (send_decision -> suppress ->
    OUTCOME_SUPPRESSED), not a failure -- same category as send_mode='off' leaving a queued row."""
    from app.admin.controls import AdminControls, save_controls
    from app.channels.whatsapp_sender import SendResult

    login(client)
    _seed_whatsapp_config()
    thread_id = _seed_order_for_thread(
        order_name="tavas5005",
        phone="+919876500056",
        fulfilled=True,
    )
    asyncio.run(
        save_controls(
            get_container().config,
            AdminControls(
                send_mode="allowlist",
                allowlist_phones=[],
                owner_alert_number="",
                default_language="en",
            ),
        )
    )

    fake = _FakeTemplateSender(SendResult(ok=True, status_code=200, wamid="w.TPL4", error=None))
    monkeypatch.setattr("app.jobs.outbox_drain.send_template", fake)

    resp = client.post(
        f"/admin/conversations/{thread_id}/templates",
        json={"order_name": "tavas5005", "template": "v2_delivered", "values": {}},
    )
    assert resp.status_code == 200
    assert resp.json() == {"ok": True, "status": "suppressed"}
    assert len(fake.calls) == 0  # never reached Meta -- suppressed by the empty allowlist


def test_send_template_writes_success_audit_row(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    from app.admin.controls import AdminControls, save_controls
    from app.channels.whatsapp_sender import SendResult

    login(client)
    _seed_whatsapp_config()
    asyncio.run(save_controls(get_container().config, AdminControls(send_mode="live")))
    thread_id = _seed_order_for_thread(order_name="tavas5095", phone="+919876500095")
    fake = _FakeTemplateSender(SendResult(ok=True, status_code=200, wamid="w.AUD", error=None))
    monkeypatch.setattr("app.jobs.outbox_drain.send_template", fake)

    with caplog.at_level(logging.INFO, logger="app.admin"):
        resp = client.post(
            f"/admin/conversations/{thread_id}/templates",
            json={"order_name": "tavas5095", "template": "v2_cod", "values": {}},
        )
    assert resp.status_code == 200
    lines = [r.getMessage() for r in caplog.records if r.name == "app.admin"]
    assert any(
        "action=admin_template_resend" in m and "outcome=success" in m for m in lines
    ), lines


def test_send_template_does_not_touch_order_mappings_status(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A resend uses the "admin_resend:" dedupe family (NOT the order-confirmation family), so a
    successful send must never advance order_mappings.status. The seed helper creates the mapping
    (status pending), which also satisfies v2_cod's awaits-answer gate."""
    from app.admin.controls import AdminControls, save_controls
    from app.channels.whatsapp_sender import SendResult

    login(client)
    _seed_whatsapp_config()
    asyncio.run(save_controls(get_container().config, AdminControls(send_mode="live")))
    order_gid = "gid://shopify/Order/50060"
    thread_id = _seed_order_for_thread(
        order_name="tavas5060",
        phone="+919876500062",
        order_gid=order_gid,
    )

    fake = _FakeTemplateSender(SendResult(ok=True, status_code=200, wamid="w.TPL8", error=None))
    monkeypatch.setattr("app.jobs.outbox_drain.send_template", fake)

    resp = client.post(
        f"/admin/conversations/{thread_id}/templates",
        json={"order_name": "tavas5060", "template": "v2_cod", "values": {}},
    )
    assert resp.status_code == 200
    assert resp.json() == {"ok": True, "status": "sent"}

    mappings = {m.order_gid: m for m in asyncio.run(get_container().ingest.recent_mappings(20))}
    assert mappings[order_gid].status == "pending"  # unchanged by the resend


def test_queued_admin_resend_row_drains_via_backstop_job(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A resend enqueued while send_mode='off' stays queued; once send_mode flips to 'live', the
    backstop run_outbox_drain must actually send the previously-queued admin_resend row -- proving
    the v2 payload shape (image/url-suffix/buttons/body_params_hi) is drain-compatible."""
    from app.admin.controls import AdminControls, save_controls
    from app.channels.whatsapp_sender import SendResult
    from app.jobs.outbox_drain import run_outbox_drain

    login(client)
    _seed_whatsapp_config()
    asyncio.run(
        save_controls(
            get_container().config,
            AdminControls(
                send_mode="off",
                allowlist_phones=[],
                owner_alert_number="",
                default_language="en",
            ),
        )
    )
    thread_id = _seed_order_for_thread(
        order_name="tavas5070",
        phone="+919876500063",
        fulfilled=True,
    )

    fake = _FakeTemplateSender(SendResult(ok=True, status_code=200, wamid="w.TPL9", error=None))
    monkeypatch.setattr("app.jobs.outbox_drain.send_template", fake)

    resp = client.post(
        f"/admin/conversations/{thread_id}/templates",
        json={"order_name": "tavas5070", "template": "v2_dispatched", "values": {}},
    )
    assert resp.status_code == 200
    assert resp.json() == {"ok": True, "status": "queued"}
    assert len(fake.calls) == 0  # off -> nothing sent inline

    # Flip to live and run the backstop drain: the queued admin_resend row now actually sends,
    # carrying its server-built AWB URL suffix end-to-end.
    asyncio.run(save_controls(get_container().config, AdminControls(send_mode="live")))
    summary = asyncio.run(run_outbox_drain(get_container()))
    assert summary["sent"] == 1
    assert len(fake.calls) == 1
    assert fake.calls[0]["template"] == "v2_dispatched"
    assert fake.calls[0]["url_button_suffix"] == "AWB50001"

def test_list_templates_money_fields_are_read_only(client: TestClient) -> None:
    """The money fields are server-pinned: order_amount (v2_cod) and payment_line
    (v2_out_for_delivery) must render read_only in the dialog so the admin cannot edit them."""
    login(client)
    thread_id = _seed_order_for_thread(phone="+919876500080", fulfilled=True)
    resp = client.get(f"/admin/conversations/{thread_id}/templates")
    assert resp.status_code == 200
    templates = resp.json()["orders"][0]["templates"]
    cod = next(t for t in templates if t["key"] == "v2_cod")
    amount = next(f for f in cod["fields"] if f["key"] == "order_amount")
    assert amount["read_only"] is True
    ofd = next(t for t in templates if t["key"] == "v2_out_for_delivery")
    payment = next(f for f in ofd["fields"] if f["key"] == "payment_line")
    assert payment["read_only"] is True


def test_send_template_ignores_money_field_edit_server_pinned(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """order_amount is read-only/server-pinned: an admin edit to it is dropped, and the sent body
    carries the order's own derived amount, never the submitted override."""
    from app.admin.controls import AdminControls, save_controls
    from app.admin.template_catalog import build_template_params
    from app.channels.whatsapp_sender import SendResult

    login(client)
    _seed_whatsapp_config()
    asyncio.run(save_controls(get_container().config, AdminControls(send_mode="live")))
    order_gid = "gid://shopify/Order/50081"
    thread_id = _seed_order_for_thread(
        order_name="tavas5081", phone="+919876500081", order_gid=order_gid
    )
    fake = _FakeTemplateSender(SendResult(ok=True, status_code=200, wamid="w.MONEY", error=None))
    monkeypatch.setattr("app.jobs.outbox_drain.send_template", fake)

    resp = client.post(
        f"/admin/conversations/{thread_id}/templates",
        json={
            "order_name": "tavas5081",
            "template": "v2_cod",
            "values": {"order_amount": "₹1"},
        },
    )
    assert resp.status_code == 200
    order = asyncio.run(get_container().ingest.get_mirrored_order(order_gid))
    assert order is not None
    params_en, _ = build_template_params("v2_cod", order)
    body_params = fake.calls[0]["body_params"]
    assert isinstance(body_params, dict)
    assert body_params["order_amount"] == params_en["order_amount"]  # server value
    assert body_params["order_amount"] != "₹1"


def test_list_templates_confirmed_order_does_not_offer_v2_cod(client: TestClient) -> None:
    """v2_cod carries the live Confirm button, so it is offered only while the order still awaits
    an answer. A confirmed order (status != pending/template_sent) must not be offered v2_cod."""
    login(client)
    thread_id = _seed_order_for_thread(
        phone="+919876500082",
        mapping_status="confirmed",
    )
    resp = client.get(f"/admin/conversations/{thread_id}/templates")
    assert resp.status_code == 200
    assert "v2_cod" not in _template_keys(resp)


def test_send_template_v2_cod_rejected_for_confirmed_order(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A direct POST of v2_cod for an already-confirmed order is rejected (400) and never sends -- a
    stale Confirm button must never go out."""
    from app.admin.controls import AdminControls, save_controls
    from app.channels.whatsapp_sender import SendResult

    login(client)
    _seed_whatsapp_config()
    asyncio.run(save_controls(get_container().config, AdminControls(send_mode="live")))
    thread_id = _seed_order_for_thread(
        order_name="tavas5083",
        phone="+919876500083",
        mapping_status="confirmed",
    )
    fake = _FakeTemplateSender(SendResult(ok=True, status_code=200, wamid="w.CNF", error=None))
    monkeypatch.setattr("app.jobs.outbox_drain.send_template", fake)

    resp = client.post(
        f"/admin/conversations/{thread_id}/templates",
        json={"order_name": "tavas5083", "template": "v2_cod", "values": {}},
    )
    assert resp.status_code == 400
    assert len(fake.calls) == 0


def test_list_templates_v2_cod_omitted_when_awaits_answer_check_fails(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The awaits-answer gate fails CLOSED: if the once-per-request mapping lookup raises, v2_cod is
    simply not offered (a stale Confirm button is worse than one missing template)."""
    login(client)
    thread_id = _seed_order_for_thread(phone="+919876500084")

    async def _boom(phone_e164, limit=20):
        raise RuntimeError("mappings read down")

    monkeypatch.setattr(get_container().ingest, "find_mappings_by_phone", _boom)
    resp = client.get(f"/admin/conversations/{thread_id}/templates")
    assert resp.status_code == 200
    assert "v2_cod" not in _template_keys(resp)


def test_send_template_reads_customer_language_exactly_once(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The send path reads the customer's language ONCE and threads it into the payload builder, so
    the language that received the admin's edit is exactly the one sent (no second lookup that could
    flip the language between edit-overlay and send)."""
    from app.admin.controls import AdminControls, save_controls
    from app.channels.whatsapp_sender import SendResult

    login(client)
    _seed_whatsapp_config()
    asyncio.run(save_controls(get_container().config, AdminControls(send_mode="live")))
    thread_id = _seed_order_for_thread(order_name="tavas5085", phone="+919876500085")

    calls = {"n": 0}

    async def _flipping(c, phone):
        # First read -> hi; any later read would flip to en, exposing a double-lookup bug.
        calls["n"] += 1
        return "hi" if calls["n"] == 1 else "en"

    monkeypatch.setattr("app.admin.router._customer_language_or_en", _flipping)
    fake = _FakeTemplateSender(SendResult(ok=True, status_code=200, wamid="w.ONCE", error=None))
    monkeypatch.setattr("app.jobs.outbox_drain.send_template", fake)

    resp = client.post(
        f"/admin/conversations/{thread_id}/templates",
        json={"order_name": "tavas5085", "template": "v2_cod", "values": {}},
    )
    assert resp.status_code == 200
    assert calls["n"] == 1  # read exactly once
    assert fake.calls[0]["language"] == "hi"  # the first (and only) read's value


def test_send_template_strips_control_and_format_chars_from_edit(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A spoofing/garbling vector: NUL (Cc) plus bidi/zero-width format chars (RLM, LRM, RLO, ZWSP)
    are stripped from an edited value before it goes to Meta (Meta also rejects control chars)."""
    from app.admin.controls import AdminControls, save_controls
    from app.channels.whatsapp_sender import SendResult

    login(client)
    _seed_whatsapp_config()
    asyncio.run(save_controls(get_container().config, AdminControls(send_mode="live")))
    thread_id = _seed_order_for_thread(order_name="tavas5086", phone="+919876500086")
    fake = _FakeTemplateSender(SendResult(ok=True, status_code=200, wamid="w.CTRL", error=None))
    monkeypatch.setattr("app.jobs.outbox_drain.send_template", fake)

    # NUL, RLM (U+200F), LRM (U+200E), RLO (U+202E), ZWSP (U+200B) interleaved with clean letters.
    dirty = "A\x00B\u200fC\u200eD\u202eE\u200bF"
    resp = client.post(
        f"/admin/conversations/{thread_id}/templates",
        json={"order_name": "tavas5086", "template": "v2_cod", "values": {"customer_name": dirty}},
    )
    assert resp.status_code == 200
    assert fake.calls[0]["body_params"]["customer_name"] == "ABCDEF"


def test_send_template_rejects_oversized_edit_value(client: TestClient) -> None:
    """Each editable value is capped near Meta's ~1024-char parameter limit; an oversized value is a
    clean 422 at the schema boundary, never an unbounded string riding into the send pipeline."""
    login(client)
    _seed_whatsapp_config()
    thread_id = _seed_order_for_thread(order_name="tavas5087", phone="+919876500087")
    resp = client.post(
        f"/admin/conversations/{thread_id}/templates",
        json={
            "order_name": "tavas5087",
            "template": "v2_cod",
            "values": {"customer_name": "x" * 1025},
        },
    )
    assert resp.status_code == 422


def test_send_template_out_for_delivery_header_image_is_server_built(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """v2_out_for_delivery is an image-header template: its header image is server-built (the
    configured fallback when no product image resolves), never taken from the request body."""
    from app.admin.controls import AdminControls, save_controls
    from app.channels.whatsapp_sender import SendResult

    login(client)
    _seed_whatsapp_config()
    asyncio.run(save_controls(get_container().config, AdminControls(send_mode="live")))
    asyncio.run(
        get_container().config.set_plain(
            "template_fallback_image_url", "https://cdn.example/ofd.png"
        )
    )
    thread_id = _seed_order_for_thread(
        order_name="tavas5088", phone="+919876500088", fulfilled=True
    )
    fake = _FakeTemplateSender(SendResult(ok=True, status_code=200, wamid="w.OFD", error=None))
    monkeypatch.setattr("app.jobs.outbox_drain.send_template", fake)
    resp = client.post(
        f"/admin/conversations/{thread_id}/templates",
        json={
            "order_name": "tavas5088",
            "template": "v2_out_for_delivery",
            "values": {"image_url": "https://evil.example/x.png"},
        },
    )
    assert resp.status_code == 200
    assert fake.calls[0]["header_image_url"] == "https://cdn.example/ofd.png"


def test_send_template_delivered_header_image_is_server_built(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """v2_delivered is an image-header template too: the same server-built fallback rule applies."""
    from app.admin.controls import AdminControls, save_controls
    from app.channels.whatsapp_sender import SendResult

    login(client)
    _seed_whatsapp_config()
    asyncio.run(save_controls(get_container().config, AdminControls(send_mode="live")))
    asyncio.run(
        get_container().config.set_plain(
            "template_fallback_image_url", "https://cdn.example/delivered.png"
        )
    )
    thread_id = _seed_order_for_thread(
        order_name="tavas5089", phone="+919876500089", fulfilled=True
    )
    fake = _FakeTemplateSender(SendResult(ok=True, status_code=200, wamid="w.DLV", error=None))
    monkeypatch.setattr("app.jobs.outbox_drain.send_template", fake)
    resp = client.post(
        f"/admin/conversations/{thread_id}/templates",
        json={
            "order_name": "tavas5089",
            "template": "v2_delivered",
            "values": {"image_url": "https://evil.example/x.png"},
        },
    )
    assert resp.status_code == 200
    assert fake.calls[0]["header_image_url"] == "https://cdn.example/delivered.png"


def test_list_templates_fulfilled_without_awb_omits_url_button_templates(
    client: TestClient,
) -> None:
    """A fulfilled parcel with no usable AWB cannot carry a tracking URL button, so the four
    URL-button templates are not offered -- but v2_delivered (no URL button) still is."""
    login(client)
    thread_id = _seed_order_for_thread(
        phone="+919876500090", fulfilled=True, tracking_number=None
    )
    resp = client.get(f"/admin/conversations/{thread_id}/templates")
    assert resp.status_code == 200
    keys = _template_keys(resp)
    assert "v2_dispatched" not in keys
    assert "v2_out_for_delivery" not in keys
    assert "v2_delayed" not in keys
    assert "v2_in_city" not in keys
    assert "v2_delivered" in keys  # delivered needs no AWB


def test_send_template_url_button_rejected_when_fulfillment_has_no_awb(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A direct POST of a URL-button template for a no-AWB fulfilled order is rejected (400): the
    template does not apply (choose_fulfillment finds no AWB-bearing parcel), and nothing sends."""
    from app.admin.controls import AdminControls, save_controls
    from app.channels.whatsapp_sender import SendResult

    login(client)
    _seed_whatsapp_config()
    asyncio.run(save_controls(get_container().config, AdminControls(send_mode="live")))
    thread_id = _seed_order_for_thread(
        order_name="tavas5091",
        phone="+919876500091",
        fulfilled=True,
        tracking_number=None,
    )
    fake = _FakeTemplateSender(SendResult(ok=True, status_code=200, wamid="w.NOAWB", error=None))
    monkeypatch.setattr("app.jobs.outbox_drain.send_template", fake)
    resp = client.post(
        f"/admin/conversations/{thread_id}/templates",
        json={"order_name": "tavas5091", "template": "v2_dispatched", "values": {}},
    )
    assert resp.status_code == 400
    assert len(fake.calls) == 0


def test_send_template_preserves_indic_zwj_and_zwnj(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ZWJ (U+200D) and ZWNJ (U+200C) are category Cf but are NOT stripped: Hindi/Gujarati
    conjunct and half-forms (and emoji ZWJ sequences) depend on them. A Devanagari string carrying
    both must reach the body param byte for byte."""
    from app.admin.controls import AdminControls, save_controls
    from app.channels.whatsapp_sender import SendResult

    login(client)
    _seed_whatsapp_config()
    asyncio.run(save_controls(get_container().config, AdminControls(send_mode="live")))
    thread_id = _seed_order_for_thread(order_name="tavas5092", phone="+919876500092")
    fake = _FakeTemplateSender(SendResult(ok=True, status_code=200, wamid="w.ZWJ", error=None))
    monkeypatch.setattr("app.jobs.outbox_drain.send_template", fake)

    # क + ZWJ + ष (half-form request) and न + ZWNJ + क (joiner suppressed).
    indic = "क\u200dष न\u200cक"
    resp = client.post(
        f"/admin/conversations/{thread_id}/templates",
        json={"order_name": "tavas5092", "template": "v2_cod", "values": {"customer_name": indic}},
    )
    assert resp.status_code == 200
    assert fake.calls[0]["body_params"]["customer_name"] == indic


def test_send_template_strips_bidi_zero_width_and_bom(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The dangerous invisibles are still removed: bidi isolate/override (U+2066, U+202E),
    zero-width space (U+200B), BOM (U+FEFF), word-joiner (U+2060) and soft hyphen (U+00AD)."""
    from app.admin.controls import AdminControls, save_controls
    from app.channels.whatsapp_sender import SendResult

    login(client)
    _seed_whatsapp_config()
    asyncio.run(save_controls(get_container().config, AdminControls(send_mode="live")))
    thread_id = _seed_order_for_thread(order_name="tavas5093", phone="+919876500093")
    fake = _FakeTemplateSender(SendResult(ok=True, status_code=200, wamid="w.BIDI", error=None))
    monkeypatch.setattr("app.jobs.outbox_drain.send_template", fake)

    dirty = "A\u2066B\u202eC\u200bD\ufeffE\u2060F\u00adG"
    resp = client.post(
        f"/admin/conversations/{thread_id}/templates",
        json={"order_name": "tavas5093", "template": "v2_cod", "values": {"customer_name": dirty}},
    )
    assert resp.status_code == 200
    assert fake.calls[0]["body_params"]["customer_name"] == "ABCDEFG"


def test_sanitize_edit_strips_lone_surrogate_and_private_use() -> None:
    """Defence in depth: should a lone surrogate (Cs, e.g. a decoded JSON \\ud800) or a private-use
    char (Co) ever reach _sanitize_edit, it is stripped so it can never be JSON-encoded to Meta."""
    from app.admin.router import _sanitize_edit

    assert _sanitize_edit("safe\ud800name") == "safename"
    assert _sanitize_edit("a\ue000b") == "ab"


def test_send_template_lone_surrogate_body_does_not_502(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A raw body carrying a lone-surrogate escape (\\ud800) must never 502: pydantic's JSON parser
    rejects it at the boundary (422), so it never reaches Meta or the JSON-encoder."""
    from app.admin.controls import AdminControls, save_controls
    from app.channels.whatsapp_sender import SendResult

    login(client)
    _seed_whatsapp_config()
    asyncio.run(save_controls(get_container().config, AdminControls(send_mode="live")))
    thread_id = _seed_order_for_thread(order_name="tavas5094", phone="+919876500094")
    fake = _FakeTemplateSender(SendResult(ok=True, status_code=200, wamid="w.SUR", error=None))
    monkeypatch.setattr("app.jobs.outbox_drain.send_template", fake)

    raw = (
        '{"order_name": "tavas5094", "template": "v2_cod",'
        ' "values": {"customer_name": "a\\ud800b"}}'
    )
    resp = client.post(
        f"/admin/conversations/{thread_id}/templates",
        content=raw.encode("ascii"),
        headers={"content-type": "application/json"},
    )
    assert resp.status_code != 502
    assert resp.status_code in (200, 422)
    if resp.status_code == 200:
        assert "\ud800" not in fake.calls[0]["body_params"]["customer_name"]
    else:
        assert len(fake.calls) == 0  # rejected at parse, never sent


def test_send_template_rejects_too_many_values(client: TestClient) -> None:
    """The values dict is bounded (max 16 entries) so no unbounded map rides the request body."""
    login(client)
    _seed_whatsapp_config()
    thread_id = _seed_order_for_thread(order_name="tavas5096", phone="+919876500096")
    resp = client.post(
        f"/admin/conversations/{thread_id}/templates",
        json={
            "order_name": "tavas5096",
            "template": "v2_cod",
            "values": {f"k{i}": "v" for i in range(17)},
        },
    )
    assert resp.status_code == 422


def test_send_template_rejects_oversized_value_key(client: TestClient) -> None:
    """Each values KEY is bounded (max 64 chars); an oversized key is a clean 422."""
    login(client)
    _seed_whatsapp_config()
    thread_id = _seed_order_for_thread(order_name="tavas5097", phone="+919876500097")
    resp = client.post(
        f"/admin/conversations/{thread_id}/templates",
        json={
            "order_name": "tavas5097",
            "template": "v2_cod",
            "values": {"k" * 65: "v"},
        },
    )
    assert resp.status_code == 422


def test_list_templates_fetches_mappings_once_for_several_cod_orders(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The v2_cod awaits-answer gate is checked per eligible COD order, but the phone's mappings are
    fetched ONCE per request -- not once per order (which would be O(orders) round-trips)."""
    login(client)
    phone = "+919876500098"
    thread_id = 0
    for i in range(3):
        thread_id = _seed_order_for_thread(
            order_name=f"tavas510{i}",
            phone=phone,
            order_gid=f"gid://shopify/Order/5010{i}",
        )

    calls = {"n": 0}
    real = get_container().ingest.find_mappings_by_phone

    async def _counting(phone_e164, limit=20):
        calls["n"] += 1
        return await real(phone_e164, limit=limit)

    monkeypatch.setattr(get_container().ingest, "find_mappings_by_phone", _counting)
    resp = client.get(f"/admin/conversations/{thread_id}/templates")
    assert resp.status_code == 200
    # Three COD orders each offer v2_cod; the mapping lookup must still be one call total.
    assert len(resp.json()["orders"]) == 3
    assert all("v2_cod" in {t["key"] for t in o["templates"]} for o in resp.json()["orders"])
    assert calls["n"] == 1


# --- Cheap thread-activity poll endpoint (2026-08-29 egress work) ---


def test_conversation_activity_requires_auth(client: TestClient) -> None:
    assert client.get("/admin/conversations/1/activity").status_code == 401


def test_conversation_activity_unknown_thread_404s(client: TestClient) -> None:
    login(client)
    assert client.get("/admin/conversations/999999/activity").status_code == 404


def test_conversation_activity_returns_latest_and_paused(client: TestClient) -> None:
    login(client)
    _send_ai_message("+919664290413", "hi", "hello there")
    thread_id = _thread_id_for(client, "+919664290413")

    body = client.get(f"/admin/conversations/{thread_id}/activity").json()
    assert body["latest"] is not None
    assert body["paused_until"] is None


def test_conversation_activity_signature_moves_on_new_message(client: TestClient) -> None:
    login(client)
    _send_ai_message("+919664290413", "hi", "hello there")
    thread_id = _thread_id_for(client, "+919664290413")
    before = client.get(f"/admin/conversations/{thread_id}/activity").json()

    time.sleep(0.05)

    async def _new_customer_message() -> None:
        await get_container().conversations.append_message(thread_id, "user", "still there?")

    asyncio.run(_new_customer_message())

    after = client.get(f"/admin/conversations/{thread_id}/activity").json()
    # A new inbound message must move the cheap signature so the client refetches the full thread.
    assert after["latest"] != before["latest"]


def test_conversation_activity_reflects_pause_change(client: TestClient) -> None:
    login(client)
    _send_ai_message("+919664290413", "hi", "hello there")
    thread_id = _thread_id_for(client, "+919664290413")
    before = client.get(f"/admin/conversations/{thread_id}/activity").json()
    assert before["paused_until"] is None

    future = datetime.now(UTC) + timedelta(hours=1)
    asyncio.run(get_container().conversations.pause_until(thread_id, future))

    after = client.get(f"/admin/conversations/{thread_id}/activity").json()
    # An AI-pause/resume change is carried in its own field so a future stamp never masks a message.
    assert after["paused_until"] is not None


def test_conversation_activity_reflects_button_tap(client: TestClient) -> None:
    login(client)
    _send_ai_message("+919664290413", "hi", "hello there")
    thread_id = _thread_id_for(client, "+919664290413")
    before = client.get(f"/admin/conversations/{thread_id}/activity").json()

    time.sleep(0.05)
    # actor_wa_id is written RAW (no +), the same key the endpoint queries via wa_ids candidates.
    _record_button_tap("gid://shopify/Order/1", "919664290413")

    after = client.get(f"/admin/conversations/{thread_id}/activity").json()
    assert after["latest"] != before["latest"]


def test_conversation_activity_reflects_inbound_image(client: TestClient) -> None:
    login(client)
    _send_ai_message("+919664290413", "hi", "hello there")
    thread_id = _thread_id_for(client, "+919664290413")
    before = client.get(f"/admin/conversations/{thread_id}/activity").json()

    time.sleep(0.05)

    async def _save_image() -> None:
        await get_container().ingest.save_inbound_image(
            "+919664290413", "wamid.IMG1", "image/jpeg", b"data"
        )

    asyncio.run(_save_image())

    after = client.get(f"/admin/conversations/{thread_id}/activity").json()
    assert after["latest"] != before["latest"]


def _ok_sender(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.channels.whatsapp_sender import SendResult

    _seed_whatsapp_config()
    fake = _FakeTextSender(SendResult(ok=True, status_code=200, wamid="wamid.CASE1", error=None))
    monkeypatch.setattr("app.admin.router.send_text", fake)


def _open_case(thread_id: int, phone: str) -> None:
    asyncio.run(
        get_container().cases.open_case(thread_id, phone, "damaged", "normal", datetime.now(UTC))
    )


def test_manual_reply_stamps_the_case_and_does_not_pause_the_ai(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    login(client)
    _ok_sender(monkeypatch)
    phone = "+919876500051"
    thread_id = asyncio.run(get_container().conversations.get_or_create(phone))
    _open_case(thread_id, phone)

    resp = client.post(f"/admin/conversations/{thread_id}/messages", json={"text": "Sorry!"})

    assert resp.status_code == 200
    assert asyncio.run(get_container().conversations.get_paused_until(thread_id)) is None
    case = asyncio.run(get_container().cases.get_open(thread_id))
    assert case is not None
    assert case.last_human_reply_at is not None
    assert case.awaiting_human_since is None


def test_manual_reply_without_a_case_opens_a_manual_case(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    login(client)
    _ok_sender(monkeypatch)
    phone = "+919876500052"
    thread_id = asyncio.run(get_container().conversations.get_or_create(phone))

    client.post(f"/admin/conversations/{thread_id}/messages", json={"text": "Hello"})

    case = asyncio.run(get_container().cases.get_open(thread_id))
    assert case is not None
    assert case.category == "manual"


def test_manual_reply_falls_back_to_the_24h_pause_when_cases_fail(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    login(client)
    _ok_sender(monkeypatch)
    phone = "+919876500053"
    thread_id = asyncio.run(get_container().conversations.get_or_create(phone))

    async def boom(*_a: object, **_k: object) -> None:
        raise RuntimeError("relation support_cases does not exist")

    monkeypatch.setattr(get_container().cases, "record_human_reply", boom)

    resp = client.post(f"/admin/conversations/{thread_id}/messages", json={"text": "Hello"})

    assert resp.status_code == 200
    assert resp.json()["ok"] is True
    paused = asyncio.run(get_container().conversations.get_paused_until(thread_id))
    assert paused is not None
    assert paused > datetime.now(UTC) + timedelta(hours=23)


def test_resume_resolves_the_open_case_and_clears_the_pause(client: TestClient) -> None:
    login(client)
    phone = "+919876500054"
    thread_id = asyncio.run(get_container().conversations.get_or_create(phone))
    _open_case(thread_id, phone)
    asyncio.run(
        get_container().conversations.pause_until(
            thread_id, datetime.now(UTC) + timedelta(hours=24)
        )
    )

    resp = client.post(f"/admin/conversations/{thread_id}/resume")

    assert resp.status_code == 200
    assert asyncio.run(get_container().cases.get_open(thread_id)) is None
    cleared = asyncio.run(get_container().conversations.get_paused_until(thread_id))
    assert cleared is None or cleared <= datetime.now(UTC)


def test_resume_still_succeeds_when_case_resolve_fails(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    login(client)
    thread_id = asyncio.run(get_container().conversations.get_or_create("+919876500055"))

    async def boom(*_a: object, **_k: object) -> bool:
        raise RuntimeError("no table")

    monkeypatch.setattr(get_container().cases, "resolve_open_for_conversation", boom)

    resp = client.post(f"/admin/conversations/{thread_id}/resume")

    assert resp.status_code == 200
    assert resp.json() == {"ok": True}


def test_thread_list_detail_and_activity_report_case_open(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    login(client)
    phone = "+919876500056"
    _send_ai_message(phone, "hi", "hello there")
    thread_id = _thread_id_for(client, phone)
    _open_case(thread_id, phone)

    def flags() -> tuple[object, object, object]:
        rows = client.get("/admin/conversations").json()["threads"]
        listed = next(r for r in rows if r["thread_id"] == thread_id)["case_open"]
        detail = client.get(f"/admin/conversations/{thread_id}").json()["case_open"]
        activity = client.get(f"/admin/conversations/{thread_id}/activity").json()["case_open"]
        return listed, detail, activity

    assert flags() == (True, True, True)

    client.post(f"/admin/conversations/{thread_id}/resume")
    assert flags() == (False, False, False)

    _open_case(thread_id, phone)

    async def boom(*_a: object, **_k: object) -> object:
        raise RuntimeError("no table")

    monkeypatch.setattr(get_container().cases, "get_open", boom)
    monkeypatch.setattr(get_container().cases, "open_case_conversation_ids", boom)
    assert flags() == (False, False, False)


def _seed_sent_template(phone_e164: str, order_gid: str, template: str) -> None:
    async def _do() -> None:
        c = get_container()
        mapping = MappingUpsert(
            order_gid=order_gid,
            order_name="tavastmpl",
            order_number_int=3,
            phone_e164=phone_e164,
            customer_name="Suman",
            email=None,
            language="en",
            financial_status_at_create="PENDING",
            is_cod=True,
        )
        draft = OutboundDraft(
            dedupe_key=f"order_created:{order_gid}",
            kind="order_confirmation",
            phone_e164=phone_e164,
            payload_json=json.dumps({"template": template}),
        )
        result = await c.ingest.ingest_order_created(
            f"wh-{order_gid}", "orders/create", mapping, draft
        )
        assert result.outbound_id is not None
        await c.ingest.mark_outbound_sent(result.outbound_id, f"wamid.{order_gid}")

    asyncio.run(_do())


def test_conversations_list_reports_templates_sent(client: TestClient) -> None:
    login(client)
    phone = "+919000000201"
    phone_none = "+919000000202"
    # two SENT templates + one QUEUED (never went out, must be excluded) for `phone`.
    _seed_sent_template(phone, "gid://o/tmpl1", "cod_confirmation")
    _seed_sent_template(phone, "gid://o/tmpl2", "prepaid_order")
    _seed_outbound_at(phone, "gid://o/tmpl3", json.dumps({"template": "order_shipped"}))  # queued
    _send_ai_message(phone_none, "hi", "hello there")

    rows = client.get("/admin/conversations").json()["threads"]
    by_phone = {r["phone"]: r for r in rows}

    assert by_phone[phone]["templates_sent"] == ["cod_confirmation", "prepaid_order"]
    assert by_phone[phone_none]["templates_sent"] == []


def test_conversations_list_degrades_when_templates_lookup_raises(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The batched templates_sent lookup touches outbound_messages, which can be mid-migration in
    # some environments. A failure there must drop the template badges (templates_sent == []), never
    # 500 the whole thread list -- same degrade-to-empty guard as exchanges / open cases.
    login(client)
    phone = "+919000000301"
    _seed_sent_template(phone, "gid://o/degrade1", "cod_confirmation")

    async def _boom(_phones: list[str]) -> dict[str, list[str]]:
        raise RuntimeError("outbound_messages unavailable")

    monkeypatch.setattr(get_container().ingest, "templates_sent_by_phones", _boom)

    resp = client.get("/admin/conversations")
    assert resp.status_code == 200
    by_phone = {r["phone"]: r for r in resp.json()["threads"]}
    assert by_phone[phone]["templates_sent"] == []


def _list_row(client: TestClient, phone: str) -> dict[str, object]:
    rows = client.get("/admin/conversations").json()["threads"]
    return next(r for r in rows if r["phone"] == phone)


def test_conversations_list_order_state_open_for_unfulfilled_order(client: TestClient) -> None:
    login(client)
    phone = "+919876500101"
    _seed_order_for_thread(
        order_name="tavas9101", phone=phone, order_gid="gid://shopify/Order/9101"
    )
    assert _list_row(client, phone)["order_state"] == "open"


def test_conversations_list_order_state_dispatched_for_fulfilled_order(client: TestClient) -> None:
    login(client)
    phone = "+919876500102"
    _seed_order_for_thread(
        order_name="tavas9102", phone=phone, order_gid="gid://shopify/Order/9102", fulfilled=True
    )
    assert _list_row(client, phone)["order_state"] == "dispatched"


def test_conversations_list_order_state_delivered_shipment_reads_dispatched(
    client: TestClient,
) -> None:
    login(client)
    phone = "+919876500103"
    _seed_order_for_thread(
        order_name="tavas9103",
        phone=phone,
        order_gid="gid://shopify/Order/9103",
        fulfilled=True,
        shipment_status="delivered",
    )
    assert _list_row(client, phone)["order_state"] == "dispatched"


def test_conversations_list_order_state_cancelled_wins(client: TestClient) -> None:
    login(client)
    phone = "+919876500104"
    _seed_order_for_thread(
        order_name="tavas9104",
        phone=phone,
        order_gid="gid://shopify/Order/9104",
        cancelled_at="2026-08-20T10:00:00+05:30",
        fulfilled=True,
        shipment_status="delivered",
    )
    assert _list_row(client, phone)["order_state"] == "cancelled"


def test_conversations_list_order_state_null_without_an_order(client: TestClient) -> None:
    login(client)
    phone = "+919876500105"
    _send_ai_message(phone, "hi", "hello")
    assert _list_row(client, phone)["order_state"] is None


def test_thread_detail_orders_carry_confirmation_status(client: TestClient) -> None:
    login(client)
    thread_id = _seed_order_for_thread(
        order_name="tavas9201",
        phone="+919876500201",
        order_gid="gid://shopify/Order/9201",
        mapping_status="confirmed",
    )
    order = client.get(f"/admin/conversations/{thread_id}").json()["orders"][0]
    assert order["confirmation_status"] == "confirmed"


def test_thread_detail_confirmation_status_pending_by_default(client: TestClient) -> None:
    login(client)
    thread_id = _seed_order_for_thread(
        order_name="tavas9202", phone="+919876500202", order_gid="gid://shopify/Order/9202"
    )
    order = client.get(f"/admin/conversations/{thread_id}").json()["orders"][0]
    assert order["confirmation_status"] == "pending"


def test_thread_detail_confirmation_status_degrades_when_lookup_raises(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    login(client)
    thread_id = _seed_order_for_thread(
        order_name="tavas9203", phone="+919876500203", order_gid="gid://shopify/Order/9203"
    )

    async def _boom(_gid: str) -> str | None:
        raise RuntimeError("order_mappings unavailable")

    monkeypatch.setattr(get_container().ingest, "get_mapping_status", _boom)

    resp = client.get(f"/admin/conversations/{thread_id}")
    assert resp.status_code == 200
    assert resp.json()["orders"][0]["confirmation_status"] is None
