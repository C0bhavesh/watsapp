"""Markers our own code writes into a synthesized customer message when a photo or video
arrives. The intake counts evidence from these markers (they survive burst batching, which
joins stored message texts). Customer-typed copies are neutralized at storage time
(core/conversation._run_turn) so typing a marker can never fake evidence."""

VIDEO_MARKER = "[Customer sent a video]"
PHOTO_MARKER = "[Customer sent a photo]"
PHOTO_DESCRIBED_PREFIX = "[Photo — appears to show:"
PHOTO_FAILED_MARKER = "[Customer sent a photo, but it could not be processed]"

# "[Customer sent a photo" covers PHOTO_MARKER and PHOTO_FAILED_MARKER.
_PHOTO_PREFIXES = (PHOTO_DESCRIBED_PREFIX, "[Customer sent a photo")
_VIDEO_PREFIX = "[Customer sent a video"


def count_media_markers(text: str) -> tuple[int, int]:
    """(photos, videos) announced by our markers in ``text``."""
    photos = sum(text.count(prefix) for prefix in _PHOTO_PREFIXES)
    return photos, text.count(_VIDEO_PREFIX)


def neutralize_media_markers(text: str) -> str:
    """Turn a customer-typed marker into harmless text ("[" becomes "(")."""
    for prefix in (*_PHOTO_PREFIXES, _VIDEO_PREFIX):
        text = text.replace(prefix, "(" + prefix[1:])
    return text
