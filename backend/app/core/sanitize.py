import re

_BOLD_RE = re.compile(r"\*\*(.+?)\*\*")
_HEADING_RE = re.compile(r"^#{1,6}\s+", re.MULTILINE)
_MULTI_BLANK_RE = re.compile(r"\n{3,}")

# Well-formed <think>...</think> reasoning pairs (DOTALL so . spans newlines). NVIDIA NIM
# reasoning models (inkling-2-mini) report reasoning separately in usage, but may occasionally
# emit a <think> block into the message content -- strip_reasoning scrubs it as a safety net.
_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>", re.DOTALL)


def strip_reasoning(text: str) -> str:
    """Remove leaked chain-of-thought reasoning blocks from an LLM reply.

    Two patterns are handled, in order:

    1. Well-formed ``<think>...</think>`` pairs (including multiline) are removed entirely.
    2. If a bare ``</think>`` closing tag remains (the opening tag was missing or already
       removed), keep only the text AFTER the *last* ``</think>`` occurrence.

    Reasoning should stay out of the content via the provider's params; this is a safety net so
    a leaked block never reaches the customer. Text with no think markers is returned unchanged
    (only outer whitespace is stripped), so ₹ prices, hyphens and Devanagari/Gujarati are safe.
    """
    if not text:
        return text
    text = _THINK_BLOCK_RE.sub("", text)
    close_tag = "</think>"
    last_idx = text.rfind(close_tag)
    if last_idx != -1:
        text = text[last_idx + len(close_tag) :]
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
