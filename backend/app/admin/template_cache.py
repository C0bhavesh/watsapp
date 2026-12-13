"""app_config-backed cache of Meta's approved templates (admin display only, no secrets)."""

import json
import logging
from collections.abc import Collection
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta

import httpx

from app.channels.whatsapp_config import load_whatsapp_config
from app.channels.whatsapp_templates import (
    Catalog,
    MetaTemplateDef,
    TemplateFetchError,
    fetch_template_catalog,
)
from app.config.crypto import VaultError
from app.config.service import ConfigService

logger = logging.getLogger("app.admin.template_cache")

CATALOG_KEY = "admin:template_catalog"
CATALOG_TTL = timedelta(hours=6)
MISS_REFRESH_INTERVAL = timedelta(hours=1)
ATTEMPT_RETRY_INTERVAL = timedelta(minutes=5)


class WhatsAppNotConfigured(TemplateFetchError):
    """WhatsApp credentials are not set, so there is nothing to fetch."""


def catalog_size(templates: Catalog) -> int:
    return sum(len(by_lang) for by_lang in templates.values())


def _parse_dt(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


@dataclass(frozen=True)
class CatalogSnapshot:
    templates: Catalog
    fetched_at: datetime | None = None
    last_attempt_at: datetime | None = None

    def to_json(self) -> str:
        return json.dumps(
            {
                "fetched_at": self.fetched_at.isoformat() if self.fetched_at else None,
                "last_attempt_at": self.last_attempt_at.isoformat()
                if self.last_attempt_at
                else None,
                "templates": {
                    name: {lang: d.to_dict() for lang, d in by_lang.items()}
                    for name, by_lang in self.templates.items()
                },
            }
        )

    @classmethod
    def from_json(cls, raw: str | None) -> "CatalogSnapshot":
        if not raw:
            return cls(templates={})
        try:
            data = json.loads(raw)
        except ValueError:
            return cls(templates={})
        if not isinstance(data, dict):
            return cls(templates={})
        templates: Catalog = {}
        raw_templates = data.get("templates")
        if isinstance(raw_templates, dict):
            for name, by_lang in raw_templates.items():
                if not (isinstance(name, str) and isinstance(by_lang, dict)):
                    continue
                for lang, item in by_lang.items():
                    parsed = MetaTemplateDef.from_dict(item) if isinstance(item, dict) else None
                    if isinstance(lang, str) and parsed is not None:
                        templates.setdefault(name, {})[lang] = parsed
        return cls(
            templates=templates,
            fetched_at=_parse_dt(data.get("fetched_at")),
            last_attempt_at=_parse_dt(data.get("last_attempt_at")),
        )


async def refresh_catalog(
    config: ConfigService, http: httpx.AsyncClient, *, now: datetime | None = None
) -> CatalogSnapshot:
    """Fetch from Meta and store. Raises WhatsAppNotConfigured / TemplateFetchError / VaultError."""
    moment = now or datetime.now(UTC)
    cfg = await load_whatsapp_config(config)
    if cfg is None:
        raise WhatsAppNotConfigured("whatsapp not configured")
    templates = await fetch_template_catalog(http, cfg)
    snap = CatalogSnapshot(templates=templates, fetched_at=moment, last_attempt_at=moment)
    await config.set_plain(CATALOG_KEY, snap.to_json())
    return snap


def _needs_refresh(snap: CatalogSnapshot, wanted: Collection[str], now: datetime) -> bool:
    if snap.last_attempt_at is not None and now - snap.last_attempt_at < ATTEMPT_RETRY_INTERVAL:
        return False
    if snap.fetched_at is None:
        return True
    age = now - snap.fetched_at
    if age >= CATALOG_TTL:
        return True
    missing = any(name not in snap.templates for name in wanted)
    return missing and age >= MISS_REFRESH_INTERVAL


async def get_catalog(
    config: ConfigService,
    http: httpx.AsyncClient,
    wanted: Collection[str],
    *,
    now: datetime | None = None,
) -> Catalog:
    """Cached catalog, refreshing per the TTL/miss rules. Fetch/vault problems never propagate:
    the stale cache (possibly empty) is returned and only the exception TYPE is logged."""
    moment = now or datetime.now(UTC)
    snap = CatalogSnapshot.from_json(await config.get_plain(CATALOG_KEY))
    if not _needs_refresh(snap, wanted, moment):
        return snap.templates
    try:
        return (await refresh_catalog(config, http, now=moment)).templates
    except WhatsAppNotConfigured:
        return snap.templates
    except (TemplateFetchError, VaultError) as exc:
        logger.warning("template catalog refresh failed: type=%s", type(exc).__name__)
        await config.set_plain(CATALOG_KEY, replace(snap, last_attempt_at=moment).to_json())
        return snap.templates
