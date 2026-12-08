import pytest

from app.core.case_triage import categorize_case, is_threat_language


@pytest.mark.parametrize(
    "text",
    [
        "I will not have to put on social media if I don't hear from you",
        "Very unprofessional site yours",
        "I will go to consumer court",
        "this is a scam, you cheated me",
        "Legal action will be taken",
        "dhokha kiya aapne",
    ],
)
def test_threat_language_detected(text: str) -> None:
    assert is_threat_language(text) is True


@pytest.mark.parametrize(
    "text", ["where is my order", "what is your refund policy", "ok thanks", "price?"]
)
def test_normal_messages_are_not_threats(text: str) -> None:
    assert is_threat_language(text) is False


@pytest.mark.parametrize(
    ("text", "category"),
    [
        ("you cheated me, social media pe daalunga", "angry"),
        ("I received a damaged kurta", "damaged"),
        ("the product is torn and defective", "damaged"),
        ("wrong item delivered", "damaged"),
        ("I want my money back, refund not received", "refund"),
        ("charged twice for the same order", "refund"),
        ("courier is not picked up, parcel lost", "courier"),
        ("order returned to origin again", "courier"),
        ("I want to talk to a human", "person_requested"),
        ("some other problem", "other"),
    ],
)
def test_categorize_case(text: str, category: str) -> None:
    assert categorize_case(text) == category
