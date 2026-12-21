"""OWNER-RUN once: re-check the pincodes of existing open orders older than 48 hours.

Usage: python -m scripts.backfill_pincode_check

Run ONCE, after the Plan 4 migration is applied and the pincode directory is loaded (otherwise
every order would be checked against an empty directory). Flagged orders are tagged but get no
customer warning and no per-order alert; the owner receives one summary message. Safe to re-run:
already-checked orders are never picked again. Prints counts only.
"""

import asyncio

from app.config.settings import Settings
from app.deps import get_container
from app.jobs.pincode_backfill import run_pincode_backfill


def format_counts(counts: dict[str, int]) -> str:
    line = ", ".join(f"{key}={value}" for key, value in counts.items())
    if counts.get("directory_empty"):
        return f"pincode directory is empty - load it first; nothing was checked ({line})"
    return line


async def _run() -> None:
    # Without a database get_container() falls back to the in-memory store, which would
    # "re-check" nothing and still print counts. Fail fast, as load_pincode_directory.py does.
    if not Settings().database_url:  # type: ignore[call-arg]  # app_master_key comes from env
        raise SystemExit("DATABASE_URL is not set - refusing to run against an in-memory store")
    counts = await run_pincode_backfill(get_container())
    print(format_counts(counts))


def main() -> None:
    asyncio.run(_run())


if __name__ == "__main__":
    main()
