"""Pure rendering of a sent template into what the customer saw (admin display only).

Values come from Shopify/customer data (attacker-typed): they are capped, whitespace-collapsed and
have WhatsApp markup characters neutralized with a preceding zero-width space. The frontend renders
the result as DOM text nodes only.
"""

import json
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

from app.channels.whatsapp_templates import Catalog, MetaTemplateDef

VALUE_MAX = 200
_MAX_PARAMS = 30
_IMAGE_URL_MAX = 2048
_IMAGE_HOST_SUFFIXES = (".shopify.com", ".shopifycdn.com")
_IMAGE_HOST_APEXES = ("shopify.com", "shopifycdn.com")
_MARKERS = frozenset("*_~`")
_ZWSP = "\u200b"
_CTRL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f\u202a-\u202e\u2066-\u2069]")
_WS_RE = re.compile(r"\s+")
_PLACEHOLDER_RE = re.compile(r"\{\{\s*([A-Za-z0-9_]+)\s*\}\}")


def neutralize_value(value: object) -> str:
    text = _CTRL_RE.sub("", str(value))
    text = _WS_RE.sub(" ", text).strip()[:VALUE_MAX]
    return "".join(_ZWSP + ch if ch in _MARKERS else ch for ch in text)


def safe_header_image_url(value: object) -> str | None:
    if not isinstance(value, str) or not value or len(value) > _IMAGE_URL_MAX:
        return None
    if "\\" in value or any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        return None
    parts = urlsplit(value)
    try:
        port = parts.port
    except ValueError:
        return None
    host = parts.hostname
    if parts.scheme != "https" or host is None or port is not None:
        return None
    if parts.username is not None or parts.password is not None:
        return None
    if host in _IMAGE_HOST_APEXES or host.endswith(_IMAGE_HOST_SUFFIXES):
        return value
    return None


def lookup_template(catalog: Catalog, name: str, language: object) -> MetaTemplateDef | None:
    by_lang = catalog.get(name)
    if not by_lang or not isinstance(language, str):
        return None
    if language in by_lang:
        return by_lang[language]
    primary = language.split("_")[0].lower()
    for code, definition in by_lang.items():
        if code.split("_")[0].lower() == primary:
            return definition
    return None


@dataclass(frozen=True)
class RenderedTemplate:
    text: str
    header_format: str | None
    header_text: str | None
    header_image_url: str | None
    footer: str | None
    buttons: tuple[str, ...]

    def entry_fields(self) -> dict[str, object]:
        header: dict[str, object] | None = None
        if self.header_format is not None:
            header = {
                "format": self.header_format,
                "text": self.header_text,
                "image_url": self.header_image_url,
            }
        return {"header": header, "footer": self.footer, "buttons": list(self.buttons)}


def _collect_params(raw: object) -> dict[str, str] | None:
    if raw is None:
        return {}
    if isinstance(raw, dict):
        return {str(k): neutralize_value(v) for k, v in list(raw.items())[:_MAX_PARAMS]}
    if isinstance(raw, list):
        return {str(i): neutralize_value(v) for i, v in enumerate(raw[:_MAX_PARAMS], start=1)}
    return None


def render_template_message(catalog: Catalog, payload_json: str) -> RenderedTemplate | None:
    try:
        data = json.loads(payload_json)
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    name = data.get("template")
    if not isinstance(name, str):
        return None
    definition = lookup_template(catalog, name, data.get("language"))
    if definition is None:
        return None
    params = _collect_params(data.get("body_params"))
    if params is None:
        return None
    text = _PLACEHOLDER_RE.sub(lambda m: params.get(m.group(1), m.group(0)), definition.body)
    image_url: str | None = None
    if definition.header_format == "IMAGE":
        image_url = safe_header_image_url(data.get("image_url") or data.get("header_image_url"))
    return RenderedTemplate(
        text=text,
        header_format=definition.header_format,
        header_text=definition.header_text,
        header_image_url=image_url,
        footer=definition.footer,
        buttons=definition.buttons,
    )
