import pytest

from app.core.media_markers import (
    PHOTO_DESCRIBED_PREFIX,
    PHOTO_FAILED_MARKER,
    PHOTO_MARKER,
    VIDEO_MARKER,
    count_media_markers,
    neutralize_media_markers,
)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("my kurta is torn", (0, 0)),
        (VIDEO_MARKER, (0, 1)),
        (f"look\n\n{PHOTO_MARKER}", (1, 0)),
        (f"{PHOTO_DESCRIBED_PREFIX} a torn kurta]", (1, 0)),
        (PHOTO_FAILED_MARKER, (1, 0)),
        (f"{PHOTO_MARKER}\n{PHOTO_MARKER}\n{VIDEO_MARKER}", (2, 1)),
    ],
)
def test_count_media_markers(text: str, expected: tuple[int, int]) -> None:
    assert count_media_markers(text) == expected


def test_typed_markers_are_neutralized_and_no_longer_count() -> None:
    typed = f"{VIDEO_MARKER} {PHOTO_MARKER} {PHOTO_DESCRIBED_PREFIX} x]"
    cleaned = neutralize_media_markers(typed)
    assert count_media_markers(cleaned) == (0, 0)
    assert "Customer sent a video" in cleaned  # still readable for the agent


def test_plain_text_is_unchanged() -> None:
    assert neutralize_media_markers("hello [world]") == "hello [world]"
