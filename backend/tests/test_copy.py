import pytest

from app.channels.copy import SUPPORTED_LANGUAGES, copy_for

KEYS = (
    "order_confirmed",
    "cancel_confirm_prompt",
    "order_cancelled",
    "error_fallback",
)

# Phase 5 deterministic button-tap replies (confirm/cancel dispatch).
PHASE5_KEYS = (
    "confirm_success",
    "already_confirmed",
    "cancel_are_you_sure",
    "cancel_yes_title",
    "cancel_no_title",
    "cancel_requested",
    "cancel_kept",
    "cancel_too_late",
    "already_cancelled",
    "cancel_not_available_prepaid",
    "cancel_failed",
    "not_found",
)

CASE_KEYS = ("case_opened", "case_still_open")
INTAKE_KEYS = (
    "intake_sorry",
    "intake_ask_order",
    "intake_ask_product",
    "intake_ask_photo",
    "intake_ask_video",
    "intake_thanks",
    "emoji_sorry",
)
INTAKE_QUESTION_KEYS = (
    "intake_ask_order", "intake_ask_product", "intake_ask_photo", "intake_ask_video",
    "emoji_sorry",
)

# Reply-button titles Meta caps at 20 chars (send_buttons rejects longer).
BUTTON_TITLE_KEYS = ("cancel_yes_title", "cancel_no_title")

ALL_KEYS = KEYS + PHASE5_KEYS + CASE_KEYS + INTAKE_KEYS


def test_case_opened_promises_48_hours_in_every_language() -> None:
    from app.channels.copy import SUPPORTED_LANGUAGES, copy_for

    for lang in SUPPORTED_LANGUAGES:
        assert "48" in copy_for("case_opened", lang)


def test_case_opened_gujarati_uses_feminine_patience_agreement() -> None:
    assert "તમારી ધીરજ" in copy_for("case_opened", "gu")


@pytest.mark.parametrize("key", ALL_KEYS)
def test_every_key_has_every_language(key: str) -> None:
    for language in SUPPORTED_LANGUAGES:
        text = copy_for(key, language)
        assert isinstance(text, str) and text.strip()


@pytest.mark.parametrize("key", BUTTON_TITLE_KEYS)
def test_button_titles_within_meta_cap(key: str) -> None:
    for language in SUPPORTED_LANGUAGES:
        assert len(copy_for(key, language)) <= 20, (key, language)


def test_unsupported_language_falls_back_to_english() -> None:
    assert copy_for("order_confirmed", "ta") == copy_for("order_confirmed", "en")


def test_unknown_key_raises() -> None:
    with pytest.raises(KeyError):
        copy_for("no_such_key", "en")


@pytest.mark.parametrize("key", ("order_not_found", "refusal_other_order"))
def test_deleted_dead_copy_keys_raise(key: str) -> None:
    """order_not_found / refusal_other_order were dead code -- copy_for() keys with zero call
    sites anywhere in backend/app/ (confirmed 2026-08-23) -- removed as part of the
    unmatched-order-number fix, which needed no copy_for() usage since this reply path is
    LLM-composed for multi-language warmth, not a fixed-string send."""
    with pytest.raises(KeyError):
        copy_for(key, "en")


def test_no_emojis_in_any_copy() -> None:
    for key in ALL_KEYS:
        for language in SUPPORTED_LANGUAGES:
            text = copy_for(key, language)
            assert all(ord(ch) < 0x1F000 for ch in text), (key, language)


@pytest.mark.parametrize("key", INTAKE_QUESTION_KEYS)
def test_intake_questions_end_with_a_question_mark_near_the_end(key: str) -> None:
    # ack_detector only treats "ok" as an answer when "?" is in the last 120 chars of the bot's
    # message, so every intake question must keep its "?" inside that tail.
    for language in SUPPORTED_LANGUAGES:
        text = copy_for(key, language).format(orders="tavas1001, tavas1002")
        assert "?" in text[-120:], (key, language)


def test_intake_ask_order_lists_the_orders_in_every_language() -> None:
    for language in SUPPORTED_LANGUAGES:
        text = copy_for("intake_ask_order", language)
        assert "{orders}" in text, language
        assert "tavas1001" in text.format(orders="tavas1001")


def test_emoji_sorry_english_wording_is_exact() -> None:
    assert copy_for("emoji_sorry", "en") == "Sorry to hear that. What went wrong?"


def test_error_fallback_is_the_plain_retry_message() -> None:
    assert copy_for("error_fallback", "en") == (
        "Something went wrong on our end. Please try again shortly."
    )


def test_error_fallback_promises_no_handoff_in_any_language() -> None:
    # No case opens on a provider error any more, so the copy must not promise the team.
    for language in SUPPORTED_LANGUAGES:
        text = copy_for("error_fallback", language)
        assert not any(word in text.lower() for word in ("team", "टीम", "ટીમ")), language


MENU_KEYS = (
    "menu_body", "menu_button", "menu_section", "menu_row_track", "menu_row_return",
    "menu_row_buy", "menu_row_team", "menu_track_ask_order", "menu_buy", "menu_buy_no_link",
)


@pytest.mark.parametrize("key", MENU_KEYS)
def test_menu_key_has_every_language(key: str) -> None:
    for language in SUPPORTED_LANGUAGES:
        text = copy_for(key, language)
        assert isinstance(text, str) and text.strip(), (key, language)


@pytest.mark.parametrize(
    ("key", "limit"),
    [
        ("menu_button", 20), ("menu_section", 24), ("menu_row_track", 24),
        ("menu_row_return", 24), ("menu_row_buy", 24), ("menu_row_team", 24),
    ],
)
def test_menu_titles_fit_meta_list_limits(key: str, limit: int) -> None:
    for language in SUPPORTED_LANGUAGES:
        assert len(copy_for(key, language)) <= limit, (key, language)


def test_menu_buy_carries_the_store_link_slot_in_every_language() -> None:
    for language in SUPPORTED_LANGUAGES:
        assert "{store_link}" in copy_for("menu_buy", language)
        assert "{" not in copy_for("menu_buy_no_link", language)
