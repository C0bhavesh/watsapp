"""Typed "cancel" -> the existing two-phase cancel buttons (deterministic, never a mutation).

``is_cancel_request`` is a pure word check; ``offer_cancel`` resolves the sender's OWN orders
(phone ownership via order_resolver, re-fetched live) and only ever SENDS buttons/text. The only
mutation stays the ``order:cancel:confirm:{gid}`` tap in order_actions -- every test here asserts
the fake Shopify's ``add_tags``/``cancel_order`` were never called.
"""

from dataclasses import dataclass

import pytest

from app.channels.copy import copy_for
from app.channels.whatsapp_sender import SendResult
from app.config.crypto import SecretVault
from app.config.service import ConfigService
from app.core import order_actions
from app.core.cancel_offer import is_cancel_request, offer_cancel
from app.shopify.errors import ShopifyUnavailable
from app.shopify.models import Order
from app.store.base import MappingUpsert
from app.store.memory import (
    InMemoryConfigRepo,
    InMemoryConversationStore,
    InMemoryIngestStore,
)

OWNER = "919664290413"
OWNER_E164 = "+919664290413"
LANG = "en"


@pytest.mark.parametrize(
    "text",
    [
        "cancel",
        "Cancel please",
        "cancel my order",
        "order cancel karna hai",
        "कैंसल",
        "ऑर्डर रद्द करो",
        "don't cancel",
        "CANCEL!!",
        "कैंसिल कर दो",
    ],
)
def test_cancel_detected(text: str) -> None:
    assert is_cancel_request(text) is True


@pytest.mark.parametrize(
    "text",
    [
        "where is my order",
        "I cancelled my plans so I'm home all day, please deliver today itself if possible thanks",
        "cancellation policy?",
        "",
        "please please please please please please please please cancel",
        "mera order cancel kyu hua?",
        "why did you cancel my order",
        "cancel kar do warna consumer court",
        "cancel?",
        "order cancel kyun",
        "ऑर्डर कैंसल क्यों हुआ",
    ],
)
def test_cancel_not_detected(text: str) -> None:
    assert is_cancel_request(text) is False


def _order(
    gid: str,
    name: str,
    *,
    phone: str = OWNER_E164,
    created_at: str = "2026-12-01T10:00:00Z",
    cancelled_at: str | None = None,
    fulfillment_status: str | None = None,
    gateways: tuple[str, ...] = ("Cash on Delivery",),
) -> Order:
    return Order(
        gid=gid,
        name=name,
        email=None,
        phone=phone,
        shipping_phone=None,
        billing_phone=None,
        financial_status=None,
        fulfillment_status=fulfillment_status,
        cancelled_at=cancelled_at,
        tags=(),
        payment_gateway_names=gateways,
        total=None,
        customer_locale=None,
        created_at=created_at,
    )


class FakeShopify:
    """Orders by phone (customer-by-phone fallback); records any mutation attempt."""

    def __init__(self, orders: list[Order]) -> None:
        self._orders = orders
        self.add_tags_calls: list[object] = []
        self.cancel_calls: list[object] = []
        # gids whose live re-fetch fails, and whether the customer-by-phone lookup fails.
        self.failing_gids: set[str] = set()
        self.phone_lookup_fails = False

    async def get_order(self, gid: str) -> Order | None:
        if gid in self.failing_gids:
            raise ShopifyUnavailable("down")
        return next((o for o in self._orders if o.gid == gid), None)

    async def find_order_by_name(self, raw_name: str) -> Order | None:
        return None

    async def find_customer_orders_by_phone(self, phone_e164: str) -> list[Order]:
        if self.phone_lookup_fails:
            raise ShopifyUnavailable("down")
        return list(self._orders)

    async def add_tags(self, auth: object, tags: object) -> None:
        self.add_tags_calls.append(auth)

    async def cancel_order(self, auth: object, **kwargs: object) -> None:
        self.cancel_calls.append(auth)


@dataclass
class FakeContainer:
    config: ConfigService
    http: object
    shopify: FakeShopify
    ingest: InMemoryIngestStore
    conversations: InMemoryConversationStore


class Sends:
    def __init__(self) -> None:
        self.texts: list[tuple[str, str]] = []
        self.buttons: list[tuple[str, str, list[tuple[str, str]]]] = []


@pytest.fixture
def sends(monkeypatch: pytest.MonkeyPatch) -> Sends:
    captured = Sends()

    async def _send_text(http, cfg, to, body, timeout=20.0) -> SendResult:  # type: ignore[no-untyped-def]
        captured.texts.append((to, body))
        return SendResult(ok=True, status_code=200, wamid="w", error=None)

    async def _send_buttons(http, cfg, to, body_text, buttons, timeout=20.0) -> SendResult:  # type: ignore[no-untyped-def]
        captured.buttons.append((to, body_text, list(buttons)))
        return SendResult(ok=True, status_code=200, wamid="w", error=None)

    # cancel_offer sends through order_actions' safe-send helpers, so patching there covers both.
    monkeypatch.setattr(order_actions, "send_text", _send_text)
    monkeypatch.setattr(order_actions, "send_buttons", _send_buttons)
    return captured


def _container(master_key: str, orders: list[Order]) -> FakeContainer:
    return FakeContainer(
        config=ConfigService(InMemoryConfigRepo(), SecretVault(master_key)),
        http=object(),
        shopify=FakeShopify(orders),
        ingest=InMemoryIngestStore(),
        conversations=InMemoryConversationStore(),
    )


def _assert_no_mutation(c: FakeContainer) -> None:
    assert c.shopify.add_tags_calls == []
    assert c.shopify.cancel_calls == []


async def test_single_eligible_cod_order_gets_two_phase_buttons(
    master_key: str, sends: Sends
) -> None:
    gid = "gid://shopify/Order/1"
    c = _container(master_key, [_order(gid, "tavas1")])

    handled = await offer_cancel(c, object(), OWNER, LANG)  # type: ignore[arg-type]

    assert handled is True
    assert sends.texts == []
    assert sends.buttons == [
        (
            OWNER,
            copy_for("cancel_are_you_sure_named", LANG).format(order_name="tavas1"),
            [
                (f"order:cancel:confirm:{gid}", copy_for("cancel_yes_title", LANG)),
                (f"order:cancel:abort:{gid}", copy_for("cancel_no_title", LANG)),
            ],
        )
    ]
    _assert_no_mutation(c)


async def test_cancelled_orders_are_ignored_when_one_eligible_remains(
    master_key: str, sends: Sends
) -> None:
    live = "gid://shopify/Order/2"
    c = _container(
        master_key,
        [
            _order("gid://shopify/Order/1", "tavas1", cancelled_at="2026-12-02T00:00:00Z"),
            _order(live, "tavas2", created_at="2026-11-01T00:00:00Z"),
        ],
    )

    assert await offer_cancel(c, object(), OWNER, LANG) is True  # type: ignore[arg-type]

    assert [b[0] for b in sends.buttons[0][2]] == [
        f"order:cancel:confirm:{live}",
        f"order:cancel:abort:{live}",
    ]
    _assert_no_mutation(c)


async def test_several_eligible_orders_get_one_pick_button_each(
    master_key: str, sends: Sends
) -> None:
    c = _container(
        master_key,
        [
            _order("gid://shopify/Order/1", "tavas1", created_at="2026-12-01T00:00:00Z"),
            _order("gid://shopify/Order/2", "tavas2", created_at="2026-12-03T00:00:00Z"),
        ],
    )

    assert await offer_cancel(c, object(), OWNER, LANG) is True  # type: ignore[arg-type]

    assert sends.buttons == [
        (
            OWNER,
            copy_for("cancel_pick_order", LANG),
            [
                ("order:cancel:gid://shopify/Order/2", "tavas2"),
                ("order:cancel:gid://shopify/Order/1", "tavas1"),
            ],
        )
    ]
    _assert_no_mutation(c)


async def test_more_than_three_eligible_orders_offer_the_newest_three(
    master_key: str, sends: Sends
) -> None:
    c = _container(
        master_key,
        [
            _order(f"gid://shopify/Order/{n}", f"tavas{n}", created_at=f"2026-12-0{n}T00:00:00Z")
            for n in range(1, 6)
        ],
    )

    assert await offer_cancel(c, object(), OWNER, LANG) is True  # type: ignore[arg-type]

    titles = [title for _id, title in sends.buttons[0][2]]
    assert titles == ["tavas5", "tavas4", "tavas3"]
    assert all(len(t) <= 20 for t in titles)
    _assert_no_mutation(c)


async def test_prepaid_typed_cancel_is_handed_to_a_human(
    master_key: str, sends: Sends, monkeypatch: pytest.MonkeyPatch
) -> None:
    # B2: a typed cancel on a PREPAID order never cancels anything via the bot -- it is handed to a
    # human (hand_over_to_team) and the customer gets the fixed handoff ack, NOT the old refusal.
    from app.admin.controls import AdminControls
    from app.core import case_handover
    from app.core.cancel_offer import _prepaid_cancel_alert

    handoffs: list[tuple[object, ...]] = []

    async def fake_handover(c, cfg, controls, wa_id, language, *, owner_alert_text=None):  # type: ignore[no-untyped-def]
        handoffs.append((wa_id, language, owner_alert_text))
        return True

    monkeypatch.setattr(case_handover, "hand_over_to_team", fake_handover)
    controls = AdminControls()
    c = _container(master_key, [_order("gid://shopify/Order/1", "tavas1", gateways=("razorpay",))])

    handled = await offer_cancel(c, object(), OWNER, LANG, controls=controls)  # type: ignore[arg-type]

    assert handled is True
    # Fix 5: the owner alert names the order by its internal Shopify name and says it is a prepaid
    # cancel to action manually -- and carries no customer address/email/phone.
    assert handoffs == [(OWNER, LANG, _prepaid_cancel_alert("tavas1"))]
    alert = handoffs[0][2]
    assert isinstance(alert, str)
    assert "tavas1" in alert and "prepaid" in alert.lower() and "manual" in alert.lower()
    assert "@" not in alert and OWNER not in alert and OWNER_E164 not in alert
    assert sends.buttons == []
    assert sends.texts == [(OWNER, copy_for("cancel_prepaid_handoff", LANG))]
    _assert_no_mutation(c)


async def test_one_cod_one_prepaid_typed_cancel_offers_cod_buttons(
    master_key: str, sends: Sends
) -> None:
    # Fix 6: a customer owning one eligible COD order and one prepaid order gets the normal COD
    # two-phase buttons (the eligible COD wins) -- no prepaid handoff, no refusal, no mutation.
    from app.admin.controls import AdminControls

    cod = "gid://shopify/Order/1"
    prepaid = "gid://shopify/Order/2"
    c = _container(
        master_key,
        [
            _order(cod, "tavas1", created_at="2026-12-01T00:00:00Z"),
            _order(prepaid, "tavas2", gateways=("razorpay",), created_at="2026-12-03T00:00:00Z"),
        ],
    )

    handled = await offer_cancel(c, object(), OWNER, LANG, controls=AdminControls())  # type: ignore[arg-type]

    assert handled is True
    assert [b[0] for b in sends.buttons[0][2]] == [
        f"order:cancel:confirm:{cod}",
        f"order:cancel:abort:{cod}",
    ]
    assert sends.texts == []
    _assert_no_mutation(c)


def test_cancel_prepaid_handoff_copy_in_all_languages() -> None:
    # Fix 6: the handoff ack exists and is non-empty in every supported language; the English
    # wording is the owner-approved string (do not change it).
    for lang in ("en", "hi", "hinglish", "gu"):
        assert copy_for("cancel_prepaid_handoff", lang).strip()
    assert copy_for("cancel_prepaid_handoff", "en") == "Our team will cancel your order for you."


def test_cancel_dispatched_handoff_copy_in_all_languages() -> None:
    # New owner decision 2026-12-22: the dispatched-prepaid insist hand-off ack exists, is
    # non-empty in every supported language, and promises a reply within 48 hours.
    for lang in ("en", "hi", "hinglish", "gu"):
        text = copy_for("cancel_dispatched_handoff", lang).format(order_name="tavas1")
        assert text.strip()
        assert "48" in text


async def test_dispatched_prepaid_first_cancel_refuses_without_handoff(
    master_key: str, sends: Sends, monkeypatch: pytest.MonkeyPatch
) -> None:
    # New owner decision 2026-12-22: a typed cancel on an already-DISPATCHED prepaid order does NOT
    # hand off on the first request -- it only refuses (naming the order), and records that refusal
    # so a later insist can be detected. No mutation.
    from app.admin.controls import AdminControls
    from app.core import case_handover
    from app.core.cancel_offer import _PREPAID_DISPATCHED_REFUSAL_ACTION

    handoffs: list[object] = []

    async def fake_handover(*args, **kwargs):  # type: ignore[no-untyped-def]
        handoffs.append(args)
        return True

    monkeypatch.setattr(case_handover, "hand_over_to_team", fake_handover)
    gid = "gid://shopify/Order/1"
    c = _container(
        master_key,
        [_order(gid, "tavas1", gateways=("razorpay",), fulfillment_status="FULFILLED")],
    )

    handled = await offer_cancel(c, object(), OWNER, LANG, controls=AdminControls())  # type: ignore[arg-type]

    assert handled is True
    assert handoffs == []  # no hand-over on the first request
    assert sends.buttons == []
    assert sends.texts == [
        (OWNER, copy_for("cancel_too_late_named", LANG).format(order_name="tavas1"))
    ]
    _assert_no_mutation(c)
    recorded = await c.ingest.find_order_actions_by_order_gid(
        gid, _PREPAID_DISPATCHED_REFUSAL_ACTION
    )
    assert len(recorded) == 1


async def test_dispatched_prepaid_insist_hands_to_human_with_48h_reply(
    master_key: str, sends: Sends, monkeypatch: pytest.MonkeyPatch
) -> None:
    # New owner decision 2026-12-22: when the customer INSISTS (a second typed cancel for the same
    # dispatched prepaid order), the case is handed to a human and the customer is told they will
    # get a reply within 48 hours. The owner alert names the order and says it is dispatched and
    # the customer insists -- with no customer PII. Still no bot mutation.
    from app.admin.controls import AdminControls
    from app.core import case_handover
    from app.core.cancel_offer import _prepaid_dispatched_alert

    handoffs: list[tuple[object, ...]] = []

    async def fake_handover(c, cfg, controls, wa_id, language, *, owner_alert_text=None):  # type: ignore[no-untyped-def]
        handoffs.append((wa_id, language, owner_alert_text))
        return True

    monkeypatch.setattr(case_handover, "hand_over_to_team", fake_handover)
    gid = "gid://shopify/Order/1"
    c = _container(
        master_key,
        [_order(gid, "tavas1", gateways=("razorpay",), fulfillment_status="FULFILLED")],
    )
    controls = AdminControls()

    # First request only refuses; second is the insist that hands off.
    await offer_cancel(c, object(), OWNER, LANG, controls=controls)  # type: ignore[arg-type]
    await offer_cancel(c, object(), OWNER, LANG, controls=controls)  # type: ignore[arg-type]

    assert len(handoffs) == 1
    wa_id, language, owner_alert = handoffs[0]
    assert wa_id == OWNER and language == LANG
    assert owner_alert == _prepaid_dispatched_alert("tavas1")
    assert isinstance(owner_alert, str)
    assert "tavas1" in owner_alert and "dispatched" in owner_alert.lower()
    assert "insist" in owner_alert.lower()
    assert "@" not in owner_alert and OWNER not in owner_alert and OWNER_E164 not in owner_alert
    # The customer's last message is the 48-hour hand-off ack (naming the order).
    assert sends.texts[-1] == (
        OWNER,
        copy_for("cancel_dispatched_handoff", LANG).format(order_name="tavas1"),
    )
    _assert_no_mutation(c)


async def test_dispatched_prepaid_repeated_insist_does_not_pile_up_state(
    master_key: str, sends: Sends, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The insist signal is the single recorded refusal: repeated insists keep handing off (so the
    # real hand_over_to_team can suppress re-paging on its already-open case) WITHOUT recording a
    # second refusal row -- no new fragile state that grows per message.
    from app.admin.controls import AdminControls
    from app.core import case_handover
    from app.core.cancel_offer import _PREPAID_DISPATCHED_REFUSAL_ACTION

    handoffs: list[object] = []

    async def fake_handover(*args, **kwargs):  # type: ignore[no-untyped-def]
        handoffs.append(args)
        return True

    monkeypatch.setattr(case_handover, "hand_over_to_team", fake_handover)
    gid = "gid://shopify/Order/1"
    c = _container(
        master_key,
        [_order(gid, "tavas1", gateways=("razorpay",), fulfillment_status="FULFILLED")],
    )
    controls = AdminControls()

    # First refuses; the next two are insists that each hand off.
    await offer_cancel(c, object(), OWNER, LANG, controls=controls)  # type: ignore[arg-type]
    await offer_cancel(c, object(), OWNER, LANG, controls=controls)  # type: ignore[arg-type]
    await offer_cancel(c, object(), OWNER, LANG, controls=controls)  # type: ignore[arg-type]

    assert len(handoffs) == 2  # both insists route to a hand-over
    recorded = await c.ingest.find_order_actions_by_order_gid(
        gid, _PREPAID_DISPATCHED_REFUSAL_ACTION
    )
    assert len(recorded) == 1  # still exactly one refusal row -- no per-message growth
    _assert_no_mutation(c)


async def test_dispatched_prepaid_insist_lookup_error_falls_back_to_refusal(
    master_key: str, sends: Sends, monkeypatch: pytest.MonkeyPatch
) -> None:
    # If the insist lookup fails (store error), fail to the plain refusal -- never a spurious
    # hand-over on a read error.
    from app.admin.controls import AdminControls
    from app.core import case_handover

    handoffs: list[object] = []

    async def fake_handover(*args, **kwargs):  # type: ignore[no-untyped-def]
        handoffs.append(args)
        return True

    async def boom(order_gid, action, limit=100):  # type: ignore[no-untyped-def]
        raise RuntimeError("store down")

    monkeypatch.setattr(case_handover, "hand_over_to_team", fake_handover)
    gid = "gid://shopify/Order/1"
    c = _container(
        master_key,
        [_order(gid, "tavas1", gateways=("razorpay",), fulfillment_status="FULFILLED")],
    )
    monkeypatch.setattr(c.ingest, "find_order_actions_by_order_gid", boom)

    handled = await offer_cancel(c, object(), OWNER, LANG, controls=AdminControls())  # type: ignore[arg-type]

    assert handled is True
    assert handoffs == []
    assert sends.texts == [
        (OWNER, copy_for("cancel_too_late_named", LANG).format(order_name="tavas1"))
    ]
    _assert_no_mutation(c)


async def test_dispatched_newest_order_gets_too_late(master_key: str, sends: Sends) -> None:
    c = _container(
        master_key,
        [
            _order("gid://shopify/Order/1", "tavas1", fulfillment_status="FULFILLED"),
            _order(
                "gid://shopify/Order/0",
                "tavas0",
                gateways=("razorpay",),
                created_at="2026-10-01T00:00:00Z",
            ),
        ],
    )

    assert await offer_cancel(c, object(), OWNER, LANG) is True  # type: ignore[arg-type]

    assert sends.buttons == []
    assert sends.texts == [
        (OWNER, copy_for("cancel_too_late_named", LANG).format(order_name="tavas1"))
    ]
    _assert_no_mutation(c)


async def test_no_orders_gets_not_found(master_key: str, sends: Sends) -> None:
    c = _container(master_key, [])

    assert await offer_cancel(c, object(), OWNER, LANG) is True  # type: ignore[arg-type]

    assert sends.texts == [(OWNER, copy_for("not_found", LANG))]
    _assert_no_mutation(c)


async def test_another_phones_order_is_never_offered(master_key: str, sends: Sends) -> None:
    c = _container(master_key, [_order("gid://shopify/Order/9", "tavas9", phone="+919000000000")])

    assert await offer_cancel(c, object(), OWNER, LANG) is True  # type: ignore[arg-type]

    assert sends.buttons == []
    assert sends.texts == [(OWNER, copy_for("not_found", LANG))]
    _assert_no_mutation(c)


async def test_only_cancelled_orders_say_already_cancelled(master_key: str, sends: Sends) -> None:
    c = _container(
        master_key,
        [_order("gid://shopify/Order/1", "tavas1", cancelled_at="2026-12-02T00:00:00Z")],
    )

    assert await offer_cancel(c, object(), OWNER, LANG) is True  # type: ignore[arg-type]

    assert sends.texts == [
        (OWNER, copy_for("already_cancelled_named", LANG).format(order_name="tavas1"))
    ]
    _assert_no_mutation(c)


async def test_hindi_reply_uses_the_given_language(master_key: str, sends: Sends) -> None:
    c = _container(master_key, [_order("gid://shopify/Order/1", "tavas1")])

    await offer_cancel(c, object(), OWNER, "hi")  # type: ignore[arg-type]

    assert sends.buttons[0][1] == copy_for("cancel_are_you_sure_named", "hi").format(
        order_name="tavas1"
    )
    _assert_no_mutation(c)


def test_named_cancel_copy_names_the_order_in_english_and_hindi() -> None:
    for key in (
        "cancel_are_you_sure_named",
        "already_cancelled_named",
        "cancel_not_available_prepaid_named",
        "cancel_too_late_named",
    ):
        for lang in ("en", "hi"):
            assert "{order_name}" in copy_for(key, lang)


async def test_full_shopify_outage_declines_the_turn(master_key: str, sends: Sends) -> None:
    c = _container(master_key, [_order("gid://shopify/Order/1", "tavas1")])
    c.shopify.phone_lookup_fails = True
    before: list[str] = []

    async def mark() -> None:
        before.append("marked")

    handled = await offer_cancel(c, object(), OWNER, LANG, before_send=mark)  # type: ignore[arg-type]

    assert handled is False
    assert before == []
    assert sends.texts == [] and sends.buttons == []
    _assert_no_mutation(c)


async def test_partial_shopify_outage_declines_the_turn(master_key: str, sends: Sends) -> None:
    ok, down = "gid://shopify/Order/1", "gid://shopify/Order/2"
    c = _container(master_key, [_order(ok, "tavas1"), _order(down, "tavas2")])
    for n, (gid, name) in enumerate(((ok, "tavas1"), (down, "tavas2")), start=1):
        mapping = MappingUpsert(
            order_gid=gid,
            order_name=name,
            order_number_int=n,
            phone_e164=OWNER_E164,
            customer_name="A",
            email=None,
            language="en",
            financial_status_at_create="PENDING",
            is_cod=True,
        )
        await c.ingest.ingest_order_created(f"wh-{n}", "orders/create", mapping, None)
    c.shopify.failing_gids = {down}

    handled = await offer_cancel(c, object(), OWNER, LANG)  # type: ignore[arg-type]

    assert handled is False
    assert sends.texts == [] and sends.buttons == []
    _assert_no_mutation(c)


async def test_before_send_runs_once_before_the_reply(master_key: str, sends: Sends) -> None:
    c = _container(master_key, [_order("gid://shopify/Order/1", "tavas1")])
    order_of: list[str] = []

    async def mark() -> None:
        order_of.append(f"mark:{len(sends.buttons)}")

    assert await offer_cancel(c, object(), OWNER, LANG, before_send=mark) is True  # type: ignore[arg-type]

    assert order_of == ["mark:0"]
    assert len(sends.buttons) == 1


async def test_typed_cancel_prompt_is_persisted_to_the_chat_thread(
    master_key: str, sends: Sends
) -> None:
    # A typed "cancel" routes through offer_cancel -> safe_send_buttons, which now persists the
    # "are you sure?" prompt as an assistant message so the admin chat view shows it (it was
    # invisible before -- this path returns before run_turn's own persist_turn).
    gid = "gid://shopify/Order/1"
    c = _container(master_key, [_order(gid, "tavas1")])

    assert await offer_cancel(c, object(), OWNER, LANG) is True  # type: ignore[arg-type]

    rows = await c.conversations.find_messages_by_user_id(OWNER_E164)
    msgs = [(m.role, m.content) for m in rows]
    prompt = copy_for("cancel_are_you_sure_named", LANG).format(order_name="tavas1")
    assert ("assistant", prompt) in msgs
    _assert_no_mutation(c)
