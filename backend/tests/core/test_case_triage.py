import pytest

from app.core.case_triage import categorize_case, is_strong_threat_language, is_threat_language


@pytest.mark.parametrize(
    "text",
    [
        "I will not have to put on social media if I don't hear from you",
        "Very unprofessional site yours",
        "I will go to consumer court",
        "this is a scam, you cheated me",
        "Legal action will be taken",
        "dhokha kiya aapne",
        "I will put this on social media",
        "you people are frauds",
        "I'll call the police",
        "you cheated me",
        "consumer court",
        "worst service ever",
        "social-media pe daalunga",
        "Social  Media pe daalunga",
        "I will report you to the authorities",
        "this is fraud",
        "fraudulent company",
        "I will take you to court",
    ],
)
def test_threat_language_detected(text: str) -> None:
    assert is_threat_language(text) is True


@pytest.mark.parametrize(
    "text",
    [
        "aap log fraud ho",
        "tum chor ho",
        "ye scam hai",
        "yeh fraudulent hai",
        "police me complaint karunga",
        "police mein report karunga",
        "police ko bol dunga",
    ],
)
def test_hinglish_accusations_are_broad_threats_but_not_strong(text: str) -> None:
    assert is_threat_language(text) is True
    assert is_strong_threat_language(text) is False


@pytest.mark.parametrize(
    "text",
    ["aap log kaun ho", "ye chorizo pizza hai", "police me job chahiye", "ye order kab aayega"],
)
def test_hinglish_threat_patterns_ignore_benign_text(text: str) -> None:
    assert is_threat_language(text) is False


def test_hinglish_threat_patterns_are_not_redos_prone() -> None:
    assert is_threat_language("police me " + "x " * 5000) is False
    assert is_threat_language("aap " + "log " * 5000) is False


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


_BENIGN = [
    "is cash on delivery fraud free?",
    "police station pincode?",
    "cheat code for size chart",
    "scam alert on my bank card about another site",
    "can I share your page on social media",
    "do you have a lawyer-style blazer",
    "not a scam right? is it legit",
    "kya ye fraud hai",
    "is the website fraud?",
    "report your site bug",
    "cheaters",
    "our management team",
]


@pytest.mark.parametrize("text", _BENIGN)
def test_benign_messages_are_not_threats(text: str) -> None:
    assert is_threat_language(text) is False
    assert categorize_case(text) != "angry"


def test_word_boundary_in_category_lists() -> None:
    assert categorize_case("our management team") == "other"
    assert categorize_case("connect me to an agent") == "person_requested"


@pytest.mark.parametrize(
    "text",
    [
        "I will go to consumer court",
        "consumer forum me complaint karunga",
        "Legal action will be taken",
        "I am sending a legal notice",
        "I'll call the police",
        "I will complain to the cyber cell",
        "my lawyer will contact you",
        "my lawyer has the screenshots",
        "I will send a legal notice",
        "a legal notice will be sent to you",
        "I will file a complaint with the police",
        "I will take you to court",
        "you cheated me",
        "you people have cheated",
        "you are a fraud company",
        "you're fraud people",
        "this is a scam",
        "this is a scam, you cheated me",
        "you people are frauds",
        "dhokha kiya aapne",
        "aap dhokebaaz ho",
        "ye धोखा है",
        "मैं वकील से बात करूंगा",
    ],
)
def test_strong_threat_language_detected(text: str) -> None:
    assert is_strong_threat_language(text) is True
    assert is_threat_language(text) is True


# Benign questions the broad detector still flags (it only raises urgency on an LLM handoff),
# but which must never force a case on their own.
_STRICT_ONLY_BENIGN = [
    "is this a fraud company or genuine",
    "this is not a fraud site right?",
    "is this a fraud site",
    "are you fraud people?",
    "my lawyer friend recommended your store",
    "going to the police station to pick up",
    "is it a legal notice period for returns",
    "I need legal notice format",
]


@pytest.mark.parametrize("text", _STRICT_ONLY_BENIGN)
def test_broad_detector_is_unchanged_for_strict_only_benign_messages(text: str) -> None:
    assert is_threat_language(text) is True


@pytest.mark.parametrize(
    "text",
    [
        "I will put this on social media",
        "I will not have to put on social media if I don't hear from you",
        "can you post this on social media page",
        "social-media pe daalunga",
        "Very unprofessional site yours",
        "worst service ever",
        "is this fake leather?",
        "where is my order",
        "what is your refund policy",
        *_BENIGN,
        *_STRICT_ONLY_BENIGN,
    ],
)
def test_strong_threat_language_ignores_soft_and_benign_messages(text: str) -> None:
    assert is_strong_threat_language(text) is False


from app.core.case_triage import asks_for_person  # noqa: E402


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("I want to talk to a human", True),
        ("please connect me to customer care", True),
        ("can I speak to someone", True),
        ("my kurta arrived torn", False),
        ("the colour is wrong", False),
    ],
)
def test_asks_for_person(text: str, expected: bool) -> None:
    assert asks_for_person(text) is expected
