"""Fail-soft readers for owner feature switches that are read outside ``load_controls``."""

import logging
from typing import Protocol

logger = logging.getLogger("app.config.switches")


class PlainConfigReader(Protocol):
    async def get_plain(self, key: str) -> str | None: ...


async def templates_v2_enabled(config: PlainConfigReader) -> bool:
    """The owner's v2-templates switch, read raw (no admin import). Anything but "on", or a read
    failure, means off: a switch read must never block or fail the caller."""
    try:
        return (await config.get_plain("templates_v2")) == "on"
    except Exception as exc:
        logger.warning("templates_v2 switch read failed: type=%s", type(exc).__name__)
        return False
