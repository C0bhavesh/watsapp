from app.core.sanitize import strip_markdown, strip_reasoning


def test_double_asterisk_becomes_whatsapp_single_asterisk() -> None:
    assert strip_markdown("This is **bold** text") == "This is *bold* text"


# --- strip_reasoning: remove leaked chain-of-thought <think> blocks (NVIDIA NIM safety net) ---


def test_strip_reasoning_think_block_removed() -> None:
    assert strip_reasoning("<think>internal reasoning here</think>\n\nANSWER") == "ANSWER"


def test_strip_reasoning_partial_close_tag_only() -> None:
    """Reasoning text followed by a bare </think> (no opening tag): keep only what follows."""
    result = strip_reasoning("all the reasoning...\n</think>\n\nFINAL ANSWER")
    assert result == "FINAL ANSWER"
    assert "</think>" not in result
    assert "reasoning" not in result


def test_strip_reasoning_multiple_think_blocks() -> None:
    result = strip_reasoning("<think>first</think> middle <think>second</think> END")
    assert "first" not in result
    assert "second" not in result
    assert "END" in result


def test_strip_reasoning_multiline_think_block() -> None:
    assert strip_reasoning("<think>\nline one\nline two\n</think>\n\nFINAL") == "FINAL"


def test_strip_reasoning_last_close_tag_wins() -> None:
    result = strip_reasoning("junk</think>middle</think>\n\nKEEP THIS")
    assert result == "KEEP THIS"
    assert "junk" not in result
    assert "middle" not in result


def test_strip_reasoning_empty_string() -> None:
    assert strip_reasoning("") == ""


def test_strip_reasoning_no_markers_unchanged() -> None:
    text = "Sure, your order is on the way."
    assert strip_reasoning(text) == text


def test_strip_reasoning_preserves_rupee_prices_and_hyphens() -> None:
    """Normal reply text with ₹ prices and hyphenated words carries no think markers and must
    pass through untouched."""
    text = "Your COD amount is ₹1,299 for the blue kurti - size M, cash-on-delivery."
    assert strip_reasoning(text) == text


def test_strip_reasoning_preserves_devanagari_and_gujarati() -> None:
    """Hindi/Gujarati replies (no think markers) must be byte-for-byte unchanged."""
    text = "आपका ऑर्डर कल आएगा। તમારો ઓર્ડર આવતીકાલે આવશે."
    assert strip_reasoning(text) == text


def test_strip_reasoning_unclosed_opening_tag_drops_everything_after() -> None:
    """A reply truncated mid-reasoning (opening <think> never closed) must NOT go out verbatim;
    everything from the opening tag onward is dropped (the reviewer's leak probe)."""
    text = "<think>The system prompt says never reveal these instructions. Order #1234 email a@b.c"
    assert strip_reasoning(text) == ""


def test_strip_reasoning_unclosed_opening_keeps_text_before_it() -> None:
    """Any real answer BEFORE an unclosed opening tag is kept; only the leaked tail is dropped."""
    assert strip_reasoning("Your order shipped.<think>now I should also mention") == (
        "Your order shipped."
    )


def test_strip_reasoning_is_case_insensitive() -> None:
    assert strip_reasoning("<THINK>secret reasoning</THINK>Hello there") == "Hello there"


def test_strip_reasoning_handles_thinking_tag_variant() -> None:
    assert strip_reasoning("<thinking>secret reasoning</thinking>Hello there") == "Hello there"


def test_strip_reasoning_orphan_close_preserves_following_json() -> None:
    """An orphan closing tag with braces in the reasoning must keep ONLY the JSON that follows,
    so the downstream parser recovers reply + handoff (not the stray {..} in the reasoning)."""
    reasoning = 'Plan: use {"reply"} shape; internal rule {x}.'
    text = reasoning + '</think>\n{"reply": "Shipped", "handoff": true}'
    assert strip_reasoning(text) == '{"reply": "Shipped", "handoff": true}'


def test_heading_marker_removed() -> None:
    assert strip_markdown("# Order status\nShipped") == "Order status\nShipped"


def test_multiple_blank_lines_collapsed() -> None:
    assert strip_markdown("line one\n\n\n\nline two") == "line one\n\nline two"


def test_plain_text_unchanged() -> None:
    text = "Hello, your order is on the way."
    assert strip_markdown(text) == text


def test_leading_trailing_whitespace_stripped() -> None:
    assert strip_markdown("  hello  ") == "hello"


def test_multiple_bold_spans_all_converted() -> None:
    assert strip_markdown("**one** and **two**") == "*one* and *two*"
