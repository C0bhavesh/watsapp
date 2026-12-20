import pytest

from app.core.city_match import cities_match, normalize_city


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("Surat", "surat"),
        ("  SURAT  ", "Surat"),
        ("Bangalore", "Bengaluru"),
        ("Bengaluru Hub", "Bangalore"),
        ("Gurgaon", "Gurugram"),
        ("Bombay", "Mumbai"),
        ("Baroda", "Vadodara"),
        ("Calcutta", "Kolkata"),
        ("Madras", "Chennai"),
        ("Pondicherry", "Puducherry"),
        ("Trivandrum", "Thiruvananthapuram"),
        ("Mysore", "Mysuru"),
        ("Allahabad", "Prayagraj"),
        ("Pune Gateway", "Pune"),
        ("Jaipur DC", "jaipur"),
        ("New  Delhi", "new delhi"),
    ],
)
def test_matching_cities(a: str, b: str) -> None:
    assert cities_match(a, b)


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("Surat", "Navsari"),
        ("Delhi", "New Delhi"),
        (None, "Surat"),
        ("Surat", None),
        ("", ""),
        ("Hub", "Hub"),
        ("Surat", "Suratgarh"),
    ],
)
def test_non_matching_cities(a: str | None, b: str | None) -> None:
    assert not cities_match(a, b)


def test_normalize_strips_punctuation_and_hub_words() -> None:
    assert normalize_city("Bengaluru - Hub (North)") == "bengaluru north"
    assert normalize_city(None) == ""
