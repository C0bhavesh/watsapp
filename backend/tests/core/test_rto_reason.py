import pytest

from app.core.rto_reason import is_address_failure, rto_reason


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


@pytest.mark.parametrize(
    ("text", "en"),
    [
        # Was a false "you were not available" — an unclear address, not an availability problem.
        ("Address unavailable", "the address could not be found"),
        # Was a false "delivery was refused" — a hub rejection is not a customer refusal.
        ("Rejected by hub, damaged", "the courier could not complete the delivery"),
        ("Shipment rejected at origin facility", "the courier could not complete the delivery"),
        # Bare "absent" without customer context must not imply the customer was absent.
        ("Parcel absent from the vehicle manifest", "the courier could not complete the delivery"),
        ("Item marked unavailable in warehouse", "the courier could not complete the delivery"),
    ],
)
def test_tightened_patterns_do_not_false_match(text: str, en: str) -> None:
    assert rto_reason(text).en == en


@pytest.mark.parametrize(
    ("text", "en"),
    [
        ("Customer absent, three attempts made", "you were not available at the address"),
        ("Consignee refused the parcel", "the delivery was refused"),
    ],
)
def test_customer_context_still_maps(text: str, en: str) -> None:
    assert rto_reason(text).en == en


def test_hindi_reason_pairs_with_english() -> None:
    assert rto_reason("customer refused").hi == "डिलीवरी लेने से मना कर दिया गया"
    assert rto_reason("not available").hi == "आप पते पर उपलब्ध नहीं थे"
    assert rto_reason("address not found").hi == "पता नहीं मिल पाया"
    assert rto_reason("unreachable").hi == "फ़ोन पर आपसे संपर्क नहीं हो पाया"
    assert rto_reason("something else").hi == "कूरियर डिलीवरी पूरी नहीं कर सका"


@pytest.mark.parametrize(
    "text",
    [
        "Incorrect address, RTO initiated",
        "Address not found",
        "consignee unknown",
        "Address unavailable",
    ],
)
def test_is_address_failure_true_for_the_address_rule(text: str) -> None:
    assert is_address_failure(text) is True


@pytest.mark.parametrize(
    "text", ["customer refused", "Customer refused, address incorrect", "Door locked", None, ""]
)
def test_is_address_failure_false_otherwise(text: str | None) -> None:
    assert is_address_failure(text) is False
