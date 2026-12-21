"""parse_directory_csv turns the India Post CSV into PincodeRow objects, skipping bad rows."""

import pytest

from app.core.pincode_check import PincodeRow
from scripts.load_pincode_directory import parse_directory_csv

HEADER = (
    "circlename,regionname,divisionname,officename,pincode,officetype,delivery,"
    "district,statename,latitude,longitude"
)


def _line(office: str, pincode: str, district: str, state: str) -> str:
    return f"Gujarat Circle,R,D,{office},{pincode},S.O,Delivery,{district},{state},NA,NA"


def _csv(*lines: str) -> str:
    return "\n".join([HEADER, *lines]) + "\n"


def test_parses_rows_with_title_cased_state_and_original_office_text() -> None:
    text = _csv(
        _line("Adajan S.O", "395007", "SURAT", "GUJARAT"),
        _line("Pal S.O", "394510", "SURAT", "GUJARAT"),
    )

    rows, skipped, _unmapped = parse_directory_csv(text)

    assert skipped == 0
    assert rows == [
        PincodeRow("395007", "Adajan S.O", "SURAT", "GJ", "Gujarat"),
        PincodeRow("394510", "Pal S.O", "SURAT", "GJ", "Gujarat"),
    ]


def test_ampersand_in_state_becomes_and() -> None:
    rows, skipped, _unmapped = parse_directory_csv(
        _csv(_line("Port Blair S.O", "744101", "SOUTH ANDAMAN", "ANDAMAN & NICOBAR ISLANDS"))
    )

    assert skipped == 0
    assert rows[0].state_code == "AN"
    assert rows[0].state_name == "Andaman and Nicobar Islands"


def test_whitespace_in_state_is_collapsed() -> None:
    rows, _, _ = parse_directory_csv(
        _csv(_line("Connaught Place S.O", "110001", "NEW DELHI", " DELHI  "))
    )

    assert rows[0].state_code == "DL"
    assert rows[0].state_name == "Delhi"


def test_unmappable_state_is_skipped_and_counted() -> None:
    rows, skipped, _unmapped = parse_directory_csv(
        _csv(
            _line("Adajan S.O", "395007", "SURAT", "GUJARAT"),
            _line("Nowhere S.O", "123456", "X", "ATLANTIS"),
        )
    )

    assert [r.pincode for r in rows] == ["395007"]
    assert skipped == 1


def test_invalid_pincode_is_skipped_and_counted() -> None:
    rows, skipped, _unmapped = parse_directory_csv(
        _csv(
            _line("Short S.O", "39500", "SURAT", "GUJARAT"),
            _line("Zero S.O", "095007", "SURAT", "GUJARAT"),
            _line("Alpha S.O", "39500A", "SURAT", "GUJARAT"),
            _line("Adajan S.O", "395007", "SURAT", "GUJARAT"),
        )
    )

    assert [r.pincode for r in rows] == ["395007"]
    assert skipped == 3


def test_duplicate_rows_collapse_to_one() -> None:
    rows, skipped, _unmapped = parse_directory_csv(
        _csv(
            _line("Adajan S.O", "395007", "SURAT", "GUJARAT"),
            _line("Adajan S.O", "395007", "SURAT", "GUJARAT"),
            _line("Adajan S.O", "395007", "SURAT", "Gujarat"),
        )
    )

    assert len(rows) == 1
    assert skipped == 0


def test_na_or_blank_district_is_kept_as_empty_string() -> None:
    rows, skipped, _unmapped = parse_directory_csv(
        _csv(
            _line("Adajan S.O", "395007", "NA", "GUJARAT"),
            _line("Pal S.O", "394510", "", "GUJARAT"),
        )
    )

    assert skipped == 0
    assert [r.district for r in rows] == ["", ""]


def test_header_match_is_case_insensitive_and_ignores_extra_columns() -> None:
    text = "Extra,OfficeName,PINCODE,District,StateName\nx,Adajan S.O,395007,SURAT,GUJARAT\n"

    rows, skipped, _unmapped = parse_directory_csv(text)

    assert skipped == 0
    assert rows == [PincodeRow("395007", "Adajan S.O", "SURAT", "GJ", "Gujarat")]


def test_unmapped_state_names_are_counted() -> None:
    _, skipped, unmapped = parse_directory_csv(
        _csv(
            _line("A S.O", "123456", "X", "ATLANTIS"),
            _line("B S.O", "123457", "X", "ATLANTIS"),
            _line("C S.O", "12", "X", "GUJARAT"),
        )
    )

    assert skipped == 3
    assert unmapped == {"atlantis": 2}


@pytest.mark.parametrize(
    "state",
    [
        "DADRA AND NAGAR HAVELI AND DAMAN AND DIU",
        "THE DADRA AND NAGAR HAVELI AND DAMAN AND DIU",
    ],
)
def test_merged_union_territory_is_loaded(state: str) -> None:
    rows, skipped, _ = parse_directory_csv(_csv(_line("Silvassa S.O", "396230", "DNH", state)))

    assert skipped == 0
    assert rows[0].state_code == "DN"
    assert rows[0].state_name == "Dadra and Nagar Haveli and Daman and Diu"


def test_quoted_field_with_comma_is_parsed() -> None:
    rows, skipped, _ = parse_directory_csv(
        _csv(_line('"Adajan, Surat S.O"', "395007", "SURAT", "GUJARAT"))
    )

    assert skipped == 0
    assert rows[0].office_name == "Adajan, Surat S.O"
