import re

_BOLD_RE = re.compile(r"\*\*(.+?)\*\*")
_HEADING_RE = re.compile(r"^#{1,6}\s+", re.MULTILINE)
_MULTI_BLANK_RE = re.compile(r"\n{3,}")

# Chain-of-thought reasoning tags. NVIDIA NIM reasoning models (inkling-2-mini) report
# reasoning separately in usage, but may occasionally emit a <think>/<thinking> block into the
# message content -- strip_reasoning is the single safety net that scrubs it. Case-insensitive
# and DOTALL so a block spanning newlines or written <THINK>/<Thinking> is still caught.
_THINK_OPEN = r"<think(?:ing)?>"
_THINK_CLOSE = r"</think(?:ing)?>"
_THINK_PAIR_RE = re.compile(_THINK_OPEN + r".*?" + _THINK_CLOSE, re.DOTALL | re.IGNORECASE)
_THINK_OPEN_RE = re.compile(_THINK_OPEN, re.IGNORECASE)
_THINK_CLOSE_RE = re.compile(_THINK_CLOSE, re.IGNORECASE)


def strip_reasoning(text: str) -> str:
    """Remove leaked chain-of-thought reasoning from an LLM reply (single source of truth).

    Three patterns are handled, IN ORDER, so a truncated or malformed block never reaches the
    customer and the valid answer/JSON that follows survives:

    1. Complete ``<think>...</think>`` pairs (case-insensitive, multiline, incl. ``<thinking>``)
       are removed entirely.
    2. Orphan CLOSING tag (opening missing or already removed): keep only the text AFTER the
       *last* closing tag -- so a stray ``{...}`` inside the reasoning cannot fool a JSON parser
       that runs next, and the real reply/JSON after the tag is what survives.
    3. Orphan OPENING tag (never closed -- a reply truncated mid-reasoning): drop everything from
       the opening tag onward, keeping any real answer that came before it.

    Reasoning should stay out of the content via the provider's params; this is the safety net.
    Text with no think markers is returned unchanged (only outer whitespace is stripped), so
    ₹ prices, hyphens and Devanagari/Gujarati pass through untouched.
    """
    if not text:
        return text
    text = _THINK_PAIR_RE.sub("", text)
    closes = list(_THINK_CLOSE_RE.finditer(text))
    if closes:
        text = text[closes[-1].end() :]
    open_match = _THINK_OPEN_RE.search(text)
    if open_match:
        text = text[: open_match.start()]
    return text.strip()


def strip_markdown(text: str) -> str:
    """Convert standard Markdown to WhatsApp-safe plain text.

    WhatsApp renders ``**bold**`` literally (its own bold marker is a single ``*``), so an
    LLM reply written in standard Markdown must be converted, not just stripped. Heading
    markers are removed (WhatsApp has no heading concept); runs of 3+ blank lines are
    collapsed to keep replies compact on a phone screen.
    """
    text = _BOLD_RE.sub(r"*\1*", text)
    text = _HEADING_RE.sub("", text)
    text = _MULTI_BLANK_RE.sub("\n\n", text)
    return text.strip()
