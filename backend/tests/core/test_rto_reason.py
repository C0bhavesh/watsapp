import pytest

from app.core.rto_reason import rto_reason


@pytest.mark.parametrize(
    ("text", "en"),
    [
        ("Customer refused to accept the shipment", "the delivery was refused"),
        ("Consignee REFUSED", "the delivery was refused"),
        ("Incorrect address, RTO initiated", "the address could not be found"),
        ("Address not found", "the address could not be found"),
        ("Consignee not found", "the address could not be found"),
        ("Customer not reachable on phone", "we could not reach you on phone"),
        ("Not responding to calls", "we could not reach you on phone"),
        ("Customer not available at address", "you were not available at the address"),
        ("Door locked", "you were not available at the address"),
        ("Returned to origin", "the courier could not complete the delivery"),
        ("", "the courier could not complete the delivery"),
        (None, "the courier could not complete the delivery"),
    ],
)
def test_english_reason(text: str | None, en: str) -> None:
    assert rto_reason(text).en == en


def test_hindi_reason_pairs_with_english() -> None:
    assert rto_reason("customer refused").hi == "डिलीवरी लेने से मना कर दिया गया"
    assert rto_reason("not available").hi == "आप पते पर उपलब्ध नहीं थे"
    assert rto_reason("address not found").hi == "पता नहीं मिल पाया"
    assert rto_reason("unreachable").hi == "फ़ोन पर आपसे संपर्क नहीं हो पाया"
    assert rto_reason("something else").hi == "कूरियर डिलीवरी पूरी नहीं कर सका"
