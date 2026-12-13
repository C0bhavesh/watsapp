"""Meta adapter: read the approved message templates of the WABA (admin display only).

Never used on the send path. The access token travels only in the Authorization header; paging
uses the ``after`` cursor with the ORIGINAL url (Meta's ``paging.next`` url embeds the token in its
query string, so it is deliberately never followed or logged).
"""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import httpx

from app.channels.whatsapp_config import WhatsAppConfig
from app.channels.whatsapp_sender import _safe_error

_GRAPH = "https://graph.facebook.com"
_FIELDS = "name,language,status,category,components"
_PAGE_LIMIT = 100
_MAX_PAGES = 10
_FETCH_TIMEOUT_SECONDS = 8.0
_HEADER_FORMATS = frozenset({"TEXT", "IMAGE", "VIDEO", "DOCUMENT"})
_NAMED_PARAM_RE = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")


class TemplateFetchError(Exception):
    """Raised when the template list cannot be fetched/parsed. Message is secret-free."""


@dataclass(frozen=True)
class MetaTemplateDef:
    name: str
    language: str
    body: str
    header_format: str | None = None
    header_text: str | None = None
    footer: str | None = None
    buttons: tuple[str, ...] = ()
    named_params: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "language": self.language,
            "body": self.body,
            "header_format": self.header_format,
            "header_text": self.header_text,
            "footer": self.footer,
            "buttons": list(self.buttons),
            "named_params": list(self.named_params),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> "MetaTemplateDef | None":
        name, language, body = data.get("name"), data.get("language"), data.get("body")
        if not (isinstance(name, str) and isinstance(language, str) and isinstance(body, str)):
            return None
        header_format = data.get("header_format")
        header_text = data.get("header_text")
        footer = data.get("footer")
        buttons = data.get("buttons")
        named = data.get("named_params")
        return cls(
            name=name,
            language=language,
            body=body,
            header_format=header_format if isinstance(header_format, str) else None,
            header_text=header_text if isinstance(header_text, str) else None,
            footer=footer if isinstance(footer, str) else None,
            buttons=tuple(b for b in buttons if isinstance(b, str))
            if isinstance(buttons, list)
            else (),
            named_params=tuple(n for n in named if isinstance(n, str))
            if isinstance(named, list)
            else (),
        )


Catalog = dict[str, dict[str, MetaTemplateDef]]


def parse_template(item: Mapping[str, object]) -> MetaTemplateDef | None:
    if item.get("status") != "APPROVED":
        return None
    name, language = item.get("name"), item.get("language")
    components = item.get("components")
    if not (isinstance(name, str) and isinstance(language, str) and isinstance(components, list)):
        return None
    body: str | None = None
    header_format: str | None = None
    header_text: str | None = None
    footer: str | None = None
    buttons: list[str] = []
    for comp in components:
        if not isinstance(comp, dict):
            continue
        ctype, text = comp.get("type"), comp.get("text")
        if ctype == "BODY" and isinstance(text, str):
            body = text
        elif ctype == "HEADER":
            fmt = comp.get("format")
            if isinstance(fmt, str) and fmt in _HEADER_FORMATS:
                header_format = fmt
                if fmt == "TEXT" and isinstance(text, str):
                    header_text = text
        elif ctype == "FOOTER" and isinstance(text, str):
            footer = text
        elif ctype == "BUTTONS":
            raw = comp.get("buttons")
            for button in raw if isinstance(raw, list) else []:
                if isinstance(button, dict) and isinstance(button.get("text"), str):
                    buttons.append(button["text"])
    if body is None:
        return None
    # Named placeholders in order of first appearance ({{1}} style never matches: digit first).
    named = tuple(dict.fromkeys(_NAMED_PARAM_RE.findall(body)))
    return MetaTemplateDef(
        name=name,
        language=language,
        body=body,
        header_format=header_format,
        header_text=header_text,
        footer=footer,
        buttons=tuple(buttons),
        named_params=named,
    )


def _next_cursor(data: Mapping[str, Any]) -> str | None:
    paging = data.get("paging")
    if not isinstance(paging, dict) or not isinstance(paging.get("next"), str):
        return None
    cursors = paging.get("cursors")
    after = cursors.get("after") if isinstance(cursors, dict) else None
    return after if isinstance(after, str) and after else None


async def fetch_template_catalog(
    http: httpx.AsyncClient, cfg: WhatsAppConfig, timeout: float = _FETCH_TIMEOUT_SECONDS
) -> Catalog:
    url = f"{_GRAPH}/{cfg.api_version}/{cfg.waba_id}/message_templates"
    params: dict[str, str | int] = {"fields": _FIELDS, "limit": _PAGE_LIMIT}
    headers = {"Authorization": f"Bearer {cfg.access_token}"}
    catalog: Catalog = {}
    for _ in range(_MAX_PAGES):
        try:
            resp = await http.get(url, params=params, headers=headers, timeout=timeout)
        except httpx.HTTPError as exc:
            raise TemplateFetchError(f"transport error: {type(exc).__name__}") from None
        if resp.status_code >= 400:
            raise TemplateFetchError(
                f"meta error status={resp.status_code}; {_safe_error(resp, cfg.access_token)}"
            )
        try:
            data = resp.json()
        except ValueError:
            raise TemplateFetchError("non-JSON response") from None
        items = data.get("data") if isinstance(data, dict) else None
        if not isinstance(items, list):
            raise TemplateFetchError("unexpected response shape")
        for item in items:
            parsed = parse_template(item) if isinstance(item, dict) else None
            if parsed is not None:
                catalog.setdefault(parsed.name, {})[parsed.language] = parsed
        after = _next_cursor(data)
        if after is None:
            break
        params = {**params, "after": after}
    return catalog
