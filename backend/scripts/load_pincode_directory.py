"""OWNER-RUN: load the India Post pincode directory CSV into the pincode_directory table.

Usage: python -m scripts.load_pincode_directory path/to/directory.csv

Needs the Plan 4 migration applied first (the pincode_directory table must exist). The load
REPLACES the whole table atomically (delete + bulk insert in one transaction), so re-running
with a fresher CSV is safe. Uses the CSV columns pincode, officename, district, statename
(header match is case-insensitive; other columns are ignored).

The load REFUSES (and leaves the table untouched) when a required column is missing or fewer than
MIN_DIRECTORY_ROWS rows parse: a truncated or wrong file must never replace the real directory.
There is deliberately no override. A row with any field over MAX_FIELD_LEN chars is skipped.
"""

import argparse
import asyncio
import csv
import io
import re
from collections import Counter
from typing import Final

from app.config.settings import Settings
from app.core.address_rules import INDIA_STATE_CODES
from app.core.pincode_check import PincodeRow, is_valid_pincode
from app.deps import get_container
from app.store.base import IngestStore

MIN_DIRECTORY_ROWS: Final = 100_000  # the India Post file has ~150k offices; far fewer = broken
MAX_FIELD_LEN: Final = 100
REQUIRED_COLUMNS: Final = ("pincode", "officename", "district", "statename")

_WS_RE = re.compile(r"\s+")


class DirectoryRejected(ValueError):
    """The CSV must not replace the directory (missing columns or too few rows)."""


def _squash(value: str) -> str:
    return _WS_RE.sub(" ", value).strip()


_LOWER_WORDS = frozenset({"and", "of"})
_TOP_UNMAPPED = 5


def _title(name: str) -> str:
    words = name.title().split()
    return " ".join(
        w.lower() if i and w.lower() in _LOWER_WORDS else w for i, w in enumerate(words)
    )


def parse_directory_csv(text: str) -> tuple[list[PincodeRow], int, Counter[str]]:
    """Parse the CSV into de-duplicated rows; returns (rows, skipped count, unmapped states).

    The Counter holds the casefolded names of states that did not map (they are also part of
    the skipped count, as are bad-pincode rows).

    A row is skipped when its pincode is not exactly six digits (first not 0), its state
    does not map to a known state code, or any used field is longer than MAX_FIELD_LEN.
    Raises DirectoryRejected when a required column is missing.
    """
    reader = csv.DictReader(io.StringIO(text))
    reader.fieldnames = [(name or "").strip().casefold() for name in reader.fieldnames or []]
    missing = [col for col in REQUIRED_COLUMNS if col not in reader.fieldnames]
    if missing:
        raise DirectoryRejected(f"missing required column(s): {', '.join(missing)}")
    rows: list[PincodeRow] = []
    seen: set[PincodeRow] = set()
    skipped = 0
    unmapped: Counter[str] = Counter()
    for raw in reader:
        if any(len(raw.get(col) or "") > MAX_FIELD_LEN for col in REQUIRED_COLUMNS):
            skipped += 1
            continue
        pincode = (raw.get("pincode") or "").strip()
        state = _squash((raw.get("statename") or "").replace("&", "and")).casefold()
        state_code = INDIA_STATE_CODES.get(state)
        if state_code is None:
            unmapped[state] += 1
        if not is_valid_pincode(pincode) or state_code is None:
            skipped += 1
            continue
        district = _squash(raw.get("district") or "")
        if district.casefold() == "na":
            district = ""
        row = PincodeRow(
            pincode=pincode,
            office_name=_squash(raw.get("officename") or ""),
            district=district,
            state_code=state_code,
            state_name=_title(state.removeprefix("the ")),
        )
        if row not in seen:
            seen.add(row)
            rows.append(row)
    return rows, skipped, unmapped


async def load_directory(ingest: IngestStore, text: str) -> str:
    """Parse and, only if the CSV passes both checks, replace the table; returns the summary.
    Raises DirectoryRejected (table untouched) otherwise."""
    rows, skipped, unmapped = parse_directory_csv(text)
    if len(rows) < MIN_DIRECTORY_ROWS:
        raise DirectoryRejected(
            f"only {len(rows)} valid rows parsed (skipped {skipped}), below the floor of "
            f"{MIN_DIRECTORY_ROWS} - refusing to replace the pincode directory"
        )
    await ingest.replace_pincode_directory(rows)
    detail = ", ".join(f"{n} x {c}" for n, c in unmapped.most_common(_TOP_UNMAPPED))
    suffix = f" (unmapped states: {detail})" if detail else ""
    return f"loaded {len(rows)} rows, skipped {skipped}{suffix}"


async def _load(csv_path: str) -> None:
    # Without a database get_container() falls back to the in-memory store, which would
    # "load" into a dict that dies with the process. Fail fast, as backfill_orders.py does.
    if not Settings().database_url:  # type: ignore[call-arg]  # app_master_key comes from env
        raise SystemExit("DATABASE_URL is not set - refusing to load into an in-memory store")
    with open(csv_path, encoding="utf-8-sig", newline="") as fh:
        text = fh.read()
    try:
        print(await load_directory(get_container().ingest, text))
    except DirectoryRejected as exc:
        raise SystemExit(f"NOT loaded: {exc}") from exc


def main() -> None:
    parser = argparse.ArgumentParser(description="Load the India Post pincode directory CSV.")
    parser.add_argument("csv_path", help="path to the India Post directory CSV")
    args = parser.parse_args()
    asyncio.run(_load(args.csv_path))


if __name__ == "__main__":
    main()
