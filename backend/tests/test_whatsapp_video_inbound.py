from app.channels.whatsapp_inbound import InboundVideo, MediaRef, extract_events
from app.channels.whatsapp_video_intake import video_receipt_event
from app.core.media_markers import VIDEO_MARKER


def _envelope(message: dict[str, object]) -> dict[str, object]:
    return {
        "entry": [
            {
                "changes": [
                    {"value": {"metadata": {"phone_number_id": "123"}, "messages": [message]}}
                ]
            }
        ]
    }


def _video(**video: object) -> dict[str, object]:
    return {
        "from": "919999999999",
        "id": "wamid.v1",
        "timestamp": "1",
        "type": "video",
        "video": video,
    }


def test_video_message_is_parsed() -> None:
    events = extract_events(
        _envelope(_video(id="MEDIA9", mime_type="video/mp4", caption="see the tear")), "123"
    )
    assert events == [
        InboundVideo(
            message_id="wamid.v1",
            wa_id="919999999999",
            media_id="MEDIA9",
            mime_type="video/mp4",
            caption="see the tear",
            timestamp="1",
        )
    ]


def test_malformed_video_is_skipped() -> None:
    assert extract_events(_envelope(_video(mime_type="video/mp4")), "123") == []
    assert extract_events(_envelope(_video(id=5, mime_type="video/mp4")), "123") == []
    bad = {"from": "919999999999", "id": "wamid.v2", "type": "video", "video": "x"}
    assert extract_events(_envelope(bad), "123") == []


def test_video_receipt_event_synthesizes_marker_text_and_media_ref() -> None:
    event = InboundVideo("wamid.v1", "919999999999", "MEDIA9", "video/mp4", "see", "1")
    synthesized = video_receipt_event(event)
    assert synthesized.text == f"see\n\n{VIDEO_MARKER}"
    assert synthesized.media == MediaRef("video", "MEDIA9", "video/mp4")
    assert synthesized.message_id == "wamid.v1"
    no_caption = video_receipt_event(
        InboundVideo("wamid.v2", "919999999999", "M", "video/mp4", None, "1")
    )
    assert no_caption.text == VIDEO_MARKER


def test_video_caption_cannot_forge_photo_markers() -> None:
    from app.core.media_markers import PHOTO_MARKER, count_media_markers

    event = InboundVideo("wamid.v3", "919999999999", "M", "video/mp4", PHOTO_MARKER * 3, "1")
    assert count_media_markers(video_receipt_event(event).text) == (0, 1)
