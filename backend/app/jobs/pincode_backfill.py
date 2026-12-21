"""One-time re-check of the open orders that predate the pincode feature (owner-run).

Walks every unchecked order older than the sweep window (48h) through ``check_order`` with no
template-9 warning and no per-order alert; flagged orders are still tagged and their alert is
claimed, so neither a second backfill nor the sweep can alert them later. The owner gets ONE
summary line at the end. A row that raises is recorded ``gave_up`` so the loop terminates.

An empty directory flags nothing: the run exits before touching any order (``directory_empty``
= 1 in the counts) and also stops, without recording the row, if the directory empties mid-run.
"""

import asyncio
import logging
from datetime import UTC, datetime
from typing import Final

from app.admin.controls import load_controls
from app.channels.whatsapp_config import load_whatsapp_config
from app.core.pincode_alerts import alert_owner_text
from app.core.pincode_check import UNKNOWN
from app.deps import Container
from app.jobs.pincode_check import CHECK_WINDOW, SKIPPED, check_order_detail

logger = logging.getLogger("app.jobs.pincode_backfill")

_BATCH: Final = 100
_MAX_NAMES: Final = 20


def _summary_text(checked: int, flagged: int, names: list[str]) -> str:
    listed = ", ".join(" ".join(n.split()) for n in names[:_MAX_NAMES])
    return (
        f"Thetavas bot: pincode re-check of open orders: {checked} checked, "
        f"{flagged} flagged (names: {listed})."
    )


async def _send_summary(c: Container, text: str) -> bool:
    """True when the summary did not fail (sent or deliberately suppressed)."""
    try:
        cfg = await load_whatsapp_config(c.config)
        if cfg is None:
            return True
        return await alert_owner_text(c, cfg, await load_controls(c.config), text) != "failed"
    except Exception as exc:  # the summary is best-effort: never crash a finished backfill
        logger.warning("pincode backfill summary failed type=%s", type(exc).__name__)
        return False


async def run_pincode_backfill(
    c: Container, now: datetime | None = None, *, pause: float = 0.2
) -> dict[str, int]:
    """Re-check every unchecked order older than 48h; ``checked`` = ok + flagged + skipped.

    ``errors`` counts rows that raised (recorded ``gave_up``) plus a failed summary alert.
    ``directory_empty`` (only present when set) means the directory had no rows: nothing flagged.
    """
    moment = now or datetime.now(UTC)
    counts = {"checked": 0, "ok": 0, "flagged": 0, "skipped": 0, "errors": 0}
    if not await c.ingest.pincode_directory_loaded():
        logger.warning("pincode backfill: the directory is empty; nothing checked")
        return {**counts, "directory_empty": 1}
    names: list[str] = []
    seen: set[str] = set()
    while "directory_empty" not in counts:
        rows = await c.ingest.find_unchecked_pincode(None, moment - CHECK_WINDOW, _BATCH)
        fresh = [r for r in rows if r.order_gid not in seen]
        if not fresh:  # empty, or a whole batch of rows that would not record: no progress
            break
        for row in fresh:
            seen.add(row.order_gid)
            try:
                outcome = await check_order_detail(
                    c, row.order_gid, moment, warn=False, alert=False
                )
                if outcome.status == UNKNOWN:  # emptied mid-run: stop, the row stays unchecked
                    logger.warning("pincode backfill: the directory went empty; stopping")
                    counts["directory_empty"] = 1
                    break
                counts["checked"] += 1
                if outcome.status == SKIPPED:
                    counts["skipped"] += 1
                elif outcome.status == "ok":
                    counts["ok"] += 1
                else:
                    counts["flagged"] += 1
                    names.append(outcome.order_name or "?")
            except Exception as exc:  # one bad row must never stop the backfill
                logger.warning("pincode backfill row failed type=%s", type(exc).__name__)
                counts["errors"] += 1
                try:
                    await c.ingest.record_pincode_check(row.order_gid, "gave_up", moment, None)
                except Exception as give_up_exc:  # the seen-set still guarantees termination
                    logger.warning(
                        "pincode backfill give-up failed type=%s", type(give_up_exc).__name__
                    )
            await asyncio.sleep(pause)
    if counts["flagged"] and not await _send_summary(
        c, _summary_text(counts["checked"], counts["flagged"], names)
    ):
        counts["errors"] += 1
    return counts
