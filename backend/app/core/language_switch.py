"""Apply a customer's Hindi/English switch (spec 2026-12-15 section 7).

Only while the owner's ``templates_v2`` switch is on. Stores the new preference and, on a switch
to Hindi, queues ONE Hindi resend of the last v2
template the customer got in English (dedupe key ``lang_resend:{gid}``, drained by the outbox
job under the normal send policy). It never sends anything itself and never raises: a store
failure is logged by exception type only and the turn carries on as if nothing switched.
"""

import json
import logging
import re
from typing import Literal, Protocol

from app.config.switches import PlainConfigReader, templates_v2_enabled
from app.core.language_pref import Lang, detect_language_switch, is_language_keyword_only
from app.store.base import IngestStore, OutboundDraft

logger = logging.getLogger("app.core.language_switch")

SwitchResult = Literal["switched_keyword_only", "switched", "none"]

LANG_RESEND_PREFIX = "lang_resend:"
LANG_RESEND_KIND = "lang_resend"

# The order/fulfillment gid right after a dedupe key's family prefix. A gid has no ":" after
# "gid:", so this also cuts an admin_resend key's trailing ":{template}:{uuid}".
_GID_RE = re.compile(r"gid://[^:\s]+")


class _HasIngest(Protocol):
    @property
    def ingest(self) -> IngestStore: ...


class _HasIngestAndConfig(_HasIngest, Protocol):
    @property
    def config(self) -> PlainConfigReader: ...


async def stored_language(ingest: IngestStore, phone_e164: str | None) -> Lang | None:
    """The customer's stored language, or None (no row, no phone, or a store failure)."""
    if not phone_e164:
        return None
    try:
        stored = await ingest.get_customer_language(phone_e164)
    except Exception as exc:  # fail soft: the default language still answers the customer
        logger.warning("customer language read failed: type=%s", type(exc).__name__)
        return None
    if stored == "hi":
        return "hi"
    if stored == "en":
        return "en"
    return None


def _resend_gid(dedupe_key: str) -> str | None:
    _, sep, rest = dedupe_key.partition(":")
    if not sep:
        return None
    match = _GID_RE.match(rest)
    return match.group(0) if match else None


def _hindi_copy(payload_json: str) -> str | None:
    """The payload re-pointed at Hindi, or None when it is not an English v2 payload with
    Hindi params. Every other key (image, buttons, url_suffix) is kept as it was."""
    payload = json.loads(payload_json)
    if not isinstance(payload, dict) or payload.get("language") != "en":
        return None
    hindi = payload.get("body_params_hi")
    if not isinstance(hindi, dict) or not hindi:
        return None
    return json.dumps({**payload, "language": "hi", "body_params": hindi})


async def _queue_hindi_resend(c: _HasIngest, phone_e164: str) -> None:
    last = await c.ingest.find_last_v2_outbound(phone_e164)
    if last is None:
        return
    gid = _resend_gid(last.dedupe_key)
    hindi = _hindi_copy(last.payload_json)
    if gid is None or hindi is None:
        return
    # None = dedupe conflict: this order/fulfillment already got its one Hindi resend.
    await c.ingest.enqueue_outbound(
        OutboundDraft(
            dedupe_key=f"{LANG_RESEND_PREFIX}{gid}",
            kind=LANG_RESEND_KIND,
            phone_e164=phone_e164,
            payload_json=hindi,
        )
    )


async def apply_language_switch(
    c: _HasIngestAndConfig, phone_e164: str, text: str, *, store_only: bool = False
) -> SwitchResult:
    """Detect and store a language switch in ``text``.

    ``"switched_keyword_only"``: the message is just the keyword ("hindi"); the caller acks and
    ends the turn. Also returned when the customer is already in that language, so a repeated
    keyword still gets its ack. ``"switched"``: the preference changed and the message carries
    more (a Devanagari question); the turn goes on. ``"none"``: nothing changed.
    ``store_only`` stores the preference but queues no resend: a muted or paused chat, or a
    sender the send policy suppresses (the drain would suppress the row and spend its key).
    With the owner's ``templates_v2`` switch not "on" (or unreadable) it does nothing at all and
    returns ``"none"``: the switch off is the rollback to the pre-v2 bot.
    """
    new = detect_language_switch(text)
    if new is None or not await templates_v2_enabled(c.config):
        return "none"
    keyword_only = is_language_keyword_only(text)
    try:
        old = await c.ingest.get_customer_language(phone_e164) or "en"
        if new == old:
            return "switched_keyword_only" if keyword_only else "none"
        await c.ingest.set_customer_language(phone_e164, new)
    except Exception as exc:  # fail soft: the turn goes on as if nothing switched
        logger.warning("language switch not stored: type=%s", type(exc).__name__)
        return "none"
    if new == "hi" and not store_only:
        try:
            await _queue_hindi_resend(c, phone_e164)
        except Exception as exc:  # the preference is stored; only the resend is lost
            logger.warning("hindi resend not queued: type=%s", type(exc).__name__)
    return "switched_keyword_only" if keyword_only else "switched"
