import pytest

from app.channels.copy import SUPPORTED_LANGUAGES, copy_for
from app.channels.whatsapp_sender import MAX_BUTTON_TITLE_LEN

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
    "intake_ask_order",
    "intake_ask_product",
    "intake_ask_photo",
    "intake_ask_video",
    "emoji_sorry",
)

# Reply-button titles Meta caps at 20 chars (send_buttons rejects longer).
BUTTON_TITLE_KEYS = (
    "cancel_yes_title",
    "cancel_no_title",
    "address_update_title",
    "pincode_review_title",
)

# Pre-dispatch size change (2026-12-10): fixed copy, never LLM-written.
SIZE_KEYS = (
    "size_change_ask",
    "size_change_confirm_title",
    "size_change_keep_title",
    "size_change_done",
    "size_change_kept",
    "size_change_failed",
    "size_change_unavailable",
    "size_change_not_possible",
    "size_change_too_late",
    "size_change_already",
    "size_change_same",
    "size_change_ask_which",
)

ALL_KEYS = KEYS + PHASE5_KEYS + CASE_KEYS + INTAKE_KEYS + SIZE_KEYS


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
    "menu_body",
    "menu_button",
    "menu_section",
    "menu_row_track",
    "menu_row_return",
    "menu_row_buy",
    "menu_row_team",
    "menu_track_ask_order",
    "menu_buy",
    "menu_buy_no_link",
)


@pytest.mark.parametrize("key", MENU_KEYS)
def test_menu_key_has_every_language(key: str) -> None:
    for language in SUPPORTED_LANGUAGES:
        text = copy_for(key, language)
        assert isinstance(text, str) and text.strip(), (key, language)


@pytest.mark.parametrize(
    ("key", "limit"),
    [
        ("menu_button", 20),
        ("menu_section", 24),
        ("menu_row_track", 24),
        ("menu_row_return", 24),
        ("menu_row_buy", 24),
        ("menu_row_team", 24),
    ],
)
def test_menu_titles_fit_meta_list_limits(key: str, limit: int) -> None:
    for language in SUPPORTED_LANGUAGES:
        assert len(copy_for(key, language)) <= limit, (key, language)


def test_menu_buy_carries_the_store_link_slot_in_every_language() -> None:
    for language in SUPPORTED_LANGUAGES:
        assert "{store_link}" in copy_for("menu_buy", language)
        assert "{" not in copy_for("menu_buy_no_link", language)


@pytest.mark.parametrize("key", ("size_change_confirm_title", "size_change_keep_title"))
def test_size_change_button_titles_fit_whatsapp(key: str) -> None:
    for language in SUPPORTED_LANGUAGES:
        assert len(copy_for(key, language)) <= MAX_BUTTON_TITLE_LEN, (key, language)


def test_size_change_placeholders_fill_in_every_language() -> None:
    for language in SUPPORTED_LANGUAGES:
        ask = copy_for("size_change_ask", language).format(
            order="tavas6220", product="Kurta", old="M", new="L"
        )
        assert "tavas6220" in ask and "Kurta" in ask and "{" not in ask
        done = copy_for("size_change_done", language).format(
            order="tavas6220", product="Kurta", new="L"
        )
        assert "L" in done and "{" not in done
        assert "{" not in copy_for("size_change_unavailable", language).format(new="L")
        assert "{" not in copy_for("size_change_same", language).format(new="L")
        assert "{" not in copy_for("size_change_ask_which", language).format(items="1. A")


def test_size_change_failure_copy_promises_the_48_hour_reply() -> None:
    for key in ("size_change_failed", "size_change_unavailable", "size_change_not_possible"):
        for language in ("en", "hinglish"):
            assert "48" in copy_for(key, language).format(new="L"), (key, language)


def test_size_change_ask_which_ends_with_a_question_near_the_end() -> None:
    for language in SUPPORTED_LANGUAGES:
        assert "?" in copy_for("size_change_ask_which", language).format(items="1. A")[-120:]


def test_size_change_copy_has_no_emoji() -> None:
    for key in SIZE_KEYS:
        for language in SUPPORTED_LANGUAGES:
            text = copy_for(key, language)
            assert all(ord(ch) < 0x1F000 for ch in text), (key, language)


# The open-return reverse-rule refusal variants on the size-change tap (sub-project C / finding 2).
# "return word" per language: the OPEN variant names an open return; the NEUTRAL (unavailable)
# variant must NOT -- the state is unknown, so it only says the size cannot be changed now.
_RETURN_WORD = {"en": "return", "hinglish": "return", "hi": "रिटर्न", "gu": "રિટર્ન"}


_SIZE_REFUSAL_KEYS = ("size_change_blocked_open_return", "size_change_blocked_unavailable")


@pytest.mark.parametrize("key", _SIZE_REFUSAL_KEYS)
@pytest.mark.parametrize("language", ["en", "hi", "hinglish", "gu"])
def test_size_change_refusal_variants_present_no_emoji(key: str, language: str) -> None:
    text = copy_for(key, language)
    assert isinstance(text, str) and text.strip(), (key, language)
    assert all(ord(ch) < 0x1F000 for ch in text), (key, language)


@pytest.mark.parametrize("language", ["en", "hi", "hinglish", "gu"])
def test_size_change_open_variant_names_a_return_neutral_variant_does_not(language: str) -> None:
    word = _RETURN_WORD[language]
    assert word in copy_for("size_change_blocked_open_return", language), language
    # The NEUTRAL variant (used when the returns read was UNAVAILABLE) must never claim a return is
    # open -- it could not read one, so saying so would be a false statement to the customer.
    assert word not in copy_for("size_change_blocked_unavailable", language), language


# The same OPEN vs NEUTRAL split on the CUSTOMER exchange reverse rule (sub-project C cleanup): an
# OPEN return names a return; the NEUTRAL variant (used when the returns read was UNAVAILABLE or
# SCOPE-DENIED, i.e. the state is UNKNOWN) must NOT -- it only says the exchange cannot be processed
# right now and the team will help.
_EXCHANGE_REFUSAL_KEYS = ("exchange_blocked_open_return", "exchange_blocked_unavailable")


@pytest.mark.parametrize("key", _EXCHANGE_REFUSAL_KEYS)
@pytest.mark.parametrize("language", ["en", "hi", "hinglish", "gu"])
def test_exchange_refusal_variants_present_no_emoji(key: str, language: str) -> None:
    text = copy_for(key, language)
    assert isinstance(text, str) and text.strip(), (key, language)
    assert all(ord(ch) < 0x1F000 for ch in text), (key, language)


@pytest.mark.parametrize("language", ["en", "hi", "hinglish", "gu"])
def test_exchange_open_variant_names_a_return_neutral_variant_does_not(language: str) -> None:
    word = _RETURN_WORD[language]
    assert word in copy_for("exchange_blocked_open_return", language), language
    # The NEUTRAL variant (unavailable / scope-denied read) must never claim a return is open.
    assert word not in copy_for("exchange_blocked_unavailable", language), language


# Address confirmation / change (Plan 3, 2026-12-20): fixed copy, never LLM-written.
ADDRESS_KEYS_WITH_ORDER = [
    "address_confirmed",
    "address_updated",
    "address_same",
    "address_too_late",
]
ADDRESS_KEYS = (
    *ADDRESS_KEYS_WITH_ORDER,
    "address_readback",
    "address_update_title",
    "address_expired",
    "address_failed",
    "address_send_new",
    *(f"address_problem_{p}" for p in ("address1", "city", "state", "pincode", "phone")),
)


@pytest.mark.parametrize("key", ADDRESS_KEYS)
def test_address_key_has_every_language_and_no_emoji(key: str) -> None:
    for language in SUPPORTED_LANGUAGES:
        text = copy_for(key, language)
        assert isinstance(text, str) and text.strip(), (key, language)
        assert all(ord(ch) < 0x1F000 for ch in text), (key, language)


@pytest.mark.parametrize("language", ["en", "hi", "hinglish", "gu"])
def test_address_copy_placeholders_fill_in_every_language(language: str) -> None:
    for key in ADDRESS_KEYS_WITH_ORDER:
        assert "tavas1" in copy_for(key, language).format(order_name="tavas1")
    readback = copy_for("address_readback", language).format(
        order_name="tavas1", address="12 Ring Road\nSurat, Gujarat - 395007"
    )
    assert "tavas1" in readback and "12 Ring Road" in readback


def test_address_update_button_title_fits_whatsapp() -> None:
    for language in ("en", "hi", "hinglish", "gu"):
        assert len(copy_for("address_update_title", language)) <= MAX_BUTTON_TITLE_LEN


def test_address_problem_copy_exists_for_every_problem() -> None:
    for problem in ("address1", "city", "state", "pincode", "phone"):
        for language in ("en", "hi", "hinglish", "gu"):
            assert copy_for(f"address_problem_{problem}", language)


def test_state_problem_example_is_in_latin_script_for_every_language() -> None:
    # INDIA_STATE_CODES is keyed on English names: a Devanagari example taught customers a state
    # the validator then rejected.
    for language in ("en", "hi", "hinglish", "gu"):
        assert "Gujarat" in copy_for("address_problem_state", language)


# Pincode verification (Plan 4, 2026-12-21): fixed copy, never LLM-written.
PINCODE_KEYS = (
    "pincode_tap_prompt",
    "pincode_tap_prompt_invalid",
    "pincode_review_title",
    "pincode_review_done",
)


@pytest.mark.parametrize("key", PINCODE_KEYS)
def test_pincode_key_has_every_language_and_no_emoji(key: str) -> None:
    for language in SUPPORTED_LANGUAGES:
        text = copy_for(key, language)
        assert isinstance(text, str) and text.strip(), (key, language)
        assert all(ord(ch) < 0x1F000 for ch in text), (key, language)


@pytest.mark.parametrize("language", ["en", "hi", "hinglish", "gu"])
def test_pincode_copy_placeholders_fill_in_every_language(language: str) -> None:
    tap = copy_for("pincode_tap_prompt", language).format(
        pincode="395007", place="Surat", state="Gujarat", city="Pune"
    )
    assert all(word in tap for word in ("395007", "Surat", "Gujarat", "Pune"))
    assert "395007" in copy_for("pincode_tap_prompt_invalid", language).format(pincode="395007")
    assert "tavas1" in copy_for("pincode_review_done", language).format(order_name="tavas1")
