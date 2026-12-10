"""Turn an inbound video into a synthesized InboundText for run_turn (spec 2026-12-09, 1.6).

No download here: a video can be up to 16 MB, which does not fit the webhook's time budget.
The receipt is recorded as a pending complaint_media row by the conversation engine, and the
media_fetch job (Phase 2) downloads it later."""

from app.channels.whatsapp_inbound import InboundText, InboundVideo, MediaRef
from app.core.media_markers import VIDEO_MARKER, neutralize_media_markers


def video_receipt_event(event: InboundVideo) -> InboundText:
    # The caption is customer-typed: neutralize any marker it carries so only ours counts.
    caption = neutralize_media_markers(event.caption) if event.caption else None
    text = f"{caption}\n\n{VIDEO_MARKER}" if caption else VIDEO_MARKER
    return InboundText(
        message_id=event.message_id,
        wa_id=event.wa_id,
        text=text,
        timestamp=event.timestamp,
        media=MediaRef("video", event.media_id, event.mime_type),
    )
