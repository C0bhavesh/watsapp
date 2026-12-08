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

# Reply-button titles Meta caps at 20 chars (send_buttons rejects longer).
BUTTON_TITLE_KEYS = ("cancel_yes_title", "cancel_no_title")

ALL_KEYS = KEYS + PHASE5_KEYS + CASE_KEYS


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
