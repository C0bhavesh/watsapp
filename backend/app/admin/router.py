"""Admin JSON API: login/session now; creds, knowledge, controls, views in later tasks."""

import hashlib
import hmac
import json
import logging
import re
import unicodedata
import uuid
from dataclasses import asdict
from datetime import UTC, datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Cookie, Depends, HTTPException, Path, Query, Request, Response
from pydantic import BaseModel, Field, StringConstraints, ValidationError, model_validator
from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.admin.auth import check_password, issue_token, verify_token
from app.admin.controls import AdminControls, load_controls, save_controls
from app.admin.exchange_start import (
    ExchangeBlockedByOpenReturn,
    ExchangeCancelled,
    ExchangeNotEligible,
    ExchangeReturnCheckUnavailable,
    ExchangeReturnScopeDenied,
    ExchangeSizeUnavailable,
    ExchangeStartDuplicate,
    ExchangeStartInvalid,
    ExchangeStartRequest,
    ExchangeStoreError,
    build_exchange_dialog,
    exchange_dict,
    start_exchange,
)
from app.admin.knowledge_models import validate_and_serialize
from app.admin.order_cancel import (
    CancelAlreadyCancelled,
    CancelAlreadyPending,
    CancelRequest,
    apply_cancel,
)
from app.admin.order_edit import (
    REFUSAL_MESSAGES,
    OrderDetailsRequest,
    OrderEditInvalid,
    OrderEditPartiallyApplied,
    OrderEditRefused,
    SystemTagForbidden,
    TagEditInvalid,
    apply_order_details,
    is_system_tag,
    shipping_address_dict,
    system_tags,
)
from app.admin.order_fulfil import REFUSAL_MESSAGES as DISPATCH_REFUSAL_MESSAGES
from app.admin.order_fulfil import (
    DispatchRefused,
    DispatchRequest,
    apply_dispatch,
)
from app.admin.order_items_edit import (
    REFUSAL_MESSAGES as ITEMS_REFUSAL_MESSAGES,
)
from app.admin.order_items_edit import (
    OrderItemsEditInvalid,
    OrderItemsEditRefused,
    OrderItemsEditRequest,
    OrderItemsEditStale,
    apply_order_items_edit,
    build_order_items_dialog,
    build_product_search,
)
from app.admin.order_paid import REFUSAL_MESSAGES as MARK_PAID_REFUSAL_MESSAGES
from app.admin.order_paid import (
    MarkPaidRefused,
    MarkPaidRequest,
    apply_mark_paid,
)
from app.admin.return_start import (
    ReturnAlreadyOpen,
    ReturnCancelled,
    ReturnExchangeExists,
    ReturnNotDelivered,
    ReturnStartInvalid,
    ReturnStartRequest,
    ReturnStoreError,
    build_return_dialog,
    exchange_summary,
    return_dict,
    start_return,
)
from app.admin.template_cache import (
    WhatsAppNotConfigured,
    catalog_size,
    get_catalog,
    refresh_catalog,
)
from app.admin.template_catalog import (
    V2_TEMPLATE_CATALOG,
    build_template_params,
    choose_fulfillment,
)
from app.admin.template_render import render_template_message
from app.channels.shopify_webhook import (
    _V2_BUILD_ERRORS,
    _customer_language_or_en,
    order_created_image,
    v2_fulfillment_payload,
)
from app.channels.v2_templates import V2_COD, awb_for
from app.channels.whatsapp_config import (
    WHATSAPP_PLAIN_FIELDS,
    WHATSAPP_SECRET_FIELDS,
    load_whatsapp_config,
)
from app.channels.whatsapp_sender import SendResult, WhatsAppSendError, send_text
from app.channels.whatsapp_templates import Catalog, TemplateFetchError
from app.config.crypto import VaultError
from app.core.conversation import HANDOFF_PAUSE_WINDOW
from app.core.exchange_models import ExchangeRequest, ExchangeStatus
from app.core.health import KIND_TURN_FALLBACK, record_event
from app.core.order_resolver import resolve_by_order_name
from app.core.phone import E164_FIELD_PATTERN, normalize_phone
from app.core.pincode_check import is_valid_pincode, name_key
from app.deps import Container, build_provider, get_container
from app.jobs.outbox_drain import (
    _AWAITING_ANSWER_STATUSES,
    OUTCOME_SENT,
    OUTCOME_SUPPRESSED,
    _order_awaits_answer,
    send_inline_outbound,
)
from app.knowledge.loader import KINDS, SEEDS_DIR, KnowledgeLoader
from app.providers.base import ProviderErrorKind
from app.providers.registry import get_provider, list_providers
from app.providers.verify import verify_key
from app.ratelimit import limiter
from app.shopify.errors import (
    ReturnReasonUnavailable,
    ShopifyError,
    ShopifyGraphQLError,
    ShopifyThrottled,
    ShopifyUserError,
    SizeEditError,
)
from app.shopify.models import AuthorizedOrder, Order
from app.store.base import ConversationSummary, MappingView, OutboundDraft, OutboundView

logger = logging.getLogger("app.admin")

_MAX_BODY = 1_048_576  # 1 MiB — same posture as the webhook edges
_BODY_METHODS = frozenset({"POST", "PUT", "PATCH"})


class AdminBodyCapMiddleware:
    """Cap ``/admin`` request bodies at the ASGI layer, before FastAPI parses them.

    Two rejections, so the cap cannot be bypassed at the edge (matching the webhook
    edges' raw-body posture):
    - a ``Content-Length`` over the cap → **413** (payload too large);
    - a body-bearing method (POST/PUT/PATCH) with **no** ``Content-Length`` header
      (e.g. chunked transfer-encoding, which would otherwise skip the header check and
      reach a pre-auth route unbounded) → **411** (length required). Browsers and fetch
      always send Content-Length for a JSON body, so this rejects only unusual clients.

    A router dependency cannot enforce this: FastAPI parses (and may 422 on) the JSON
    body before path dependencies run, so an oversized *invalid* body 422s before any
    cap check. Enforcing at the ASGI layer returns first.
    """

    def __init__(self, app: ASGIApp, max_body: int = _MAX_BODY) -> None:
        self._app = app
        self._max_body = max_body

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            path = scope.get("path", "")
            if isinstance(path, str) and path.startswith("/admin"):
                content_length: str | None = None
                for name, value in scope.get("headers") or []:
                    if name == b"content-length":
                        content_length = value.decode("latin-1")
                        break
                if content_length is not None:
                    if content_length.isdigit() and int(content_length) > self._max_body:
                        await self._reject(scope, receive, send, 413, "payload too large")
                        return
                elif _has_body_method(scope):
                    await self._reject(scope, receive, send, 411, "length required")
                    return
        await self._app(scope, receive, send)

    @staticmethod
    async def _reject(
        scope: Scope, receive: Receive, send: Send, status_code: int, message: str
    ) -> None:
        response = PlainTextResponse(message, status_code=status_code)
        await response(scope, receive, send)


def _has_body_method(scope: Scope) -> bool:
    method = scope.get("method", "")
    return isinstance(method, str) and method in _BODY_METHODS


_ADMIN_SECURITY_HEADERS: tuple[tuple[bytes, bytes], ...] = (
    (
        b"content-security-policy",
        b"default-src 'self'; style-src 'self' 'unsafe-inline'; "
        b"img-src 'self' https://*.shopify.com https://*.shopifycdn.com; "
        b"base-uri 'none'; frame-ancestors 'none'",
    ),
    (b"x-frame-options", b"DENY"),
    (b"x-content-type-options", b"nosniff"),
    (b"referrer-policy", b"no-referrer"),
    (b"cache-control", b"no-store"),
)
_ADMIN_SECURITY_HEADER_NAMES: frozenset[bytes] = frozenset(
    name for name, _ in _ADMIN_SECURITY_HEADERS
)


class AdminSecurityHeadersMiddleware:
    """Attach CSP + framing/sniffing/referrer/no-store headers to every ``/admin`` response.

    Covers the JSON API and the static panel. The CSP matches the panel: ``default-src 'self'``
    allows the same-origin ``admin.js``; ``style-src 'self' 'unsafe-inline'`` covers the inline
    ``<style>`` block and ``style="..."`` attributes; scripts stay ``'self'`` only (no inline
    ``'unsafe-inline'``); ``img-src`` additionally allows only the Shopify image CDNs used by
    template headers. ``Cache-Control: no-store`` matters because the mappings/outbox views
    return customer phone PII that must never be cached by a browser or proxy.
    """

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = scope.get("path", "")
        if scope["type"] != "http" or not (isinstance(path, str) and path.startswith("/admin")):
            await self._app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                kept = [
                    (name, value)
                    for name, value in (message.get("headers") or [])
                    if name.lower() not in _ADMIN_SECURITY_HEADER_NAMES
                ]
                kept.extend(_ADMIN_SECURITY_HEADERS)
                message["headers"] = kept
            await send(message)

        await self._app(scope, receive, send_with_headers)


admin_router = APIRouter(prefix="/admin")


def _audit(
    action: str, outcome: str, *, resource: str | None = None, detail: str | None = None
) -> None:
    """Actor-free admin audit line (item 4).

    One shared ADMIN_PASSWORD means there is no per-user identity to record. Logs the
    action, the resource/field NAME, the outcome, and an optional non-PII detail ONLY —
    never a value (passwords, API keys, credential contents, knowledge bodies, or the erased
    phone number). Lands in Vercel's function logs; no new infra for v1.
    """
    res = "" if resource is None else f" resource={resource}"
    det = "" if detail is None else f" {detail}"
    logger.info("admin_audit action=%s%s outcome=%s%s", action, res, outcome, det)


def _phone_fingerprint(phone: str) -> str:
    """Recomputable, non-reversible HMAC tag for a phone — safe to write to the audit log.

    Keyed with the app's own APP_MASTER_KEY (the Fernet key, reused here as an HMAC key — no
    new secret is stored or derived). A reviewer can recompute it from a customer's number to
    correlate an erasure request, but it is not PII at rest and not reversible without the key.
    """
    key = get_container().settings.app_master_key
    return hmac.new(key.encode(), phone.encode(), hashlib.sha256).hexdigest()[:16]


def _now() -> datetime:
    return datetime.now(UTC)


# conversations.id is a bigserial (bigint); bound the thread_id GET params to a positive signed
# 64-bit range so an out-of-range/junk id is a clean 422 at the edge, never a downstream 500.
_MAX_THREAD_ID = 2**63 - 1

_MAX_RESOURCE_LEN = 128
# Strip C0 controls (incl. \n \r \t) and DEL — a newline would split the log line and let an
# unauthenticated caller forge a second, fake audit record.
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")


def _sanitize_path(raw: str) -> str:
    """Make a raw request path safe to embed in a single audit log field.

    Removes every control character (newlines/CRs included) BEFORE the value reaches the logger
    — never relying on the logging call to sanitize — and truncates to a fixed bound so one
    request can't emit a multi-kilobyte log-flooding line.
    """
    return _CONTROL_CHARS_RE.sub("", raw)[:_MAX_RESOURCE_LEN]


def _audit_resource(request: Request) -> str:
    """Resource name for an authz-denied audit line.

    Prefer the matched route TEMPLATE (e.g. ``/admin/knowledge/{kind}``) — it is a fixed pattern
    the attacker cannot influence, so it cannot carry an injection payload. Only when no route
    matched (``scope['route']`` absent) do we fall back to a sanitized+bounded raw path.
    """
    route = request.scope.get("route")
    template = getattr(route, "path", None)
    if isinstance(template, str):
        return template
    return _sanitize_path(request.url.path)


def require_admin(request: Request, admin_session: str | None = Cookie(default=None)) -> None:
    settings = get_container().settings
    if not admin_session or not verify_token(settings.app_master_key, admin_session, _now()):
        # Leave an audit trail for forged/absent-cookie attempts (naming the route, not a value).
        _audit("authz", "denied", resource=_audit_resource(request))
        raise HTTPException(status_code=401, detail="admin auth required")


class LoginRequest(BaseModel):
    password: str = Field(max_length=256)


# Owner-directed (client-decisions-all.md Q20/A, confirmed 30-day duration, 2026-08-19): a
# device already logged in should rarely need the password again. Single source of truth for
# BOTH issue_token's ttl_hours and the cookie's max_age, so the two can never independently
# drift out of sync (the prior code kept them in sync only via a comment).
ADMIN_SESSION_TTL_HOURS = 24 * 30


@admin_router.post("/login")
@limiter.limit("5/minute")
async def login(request: Request, req: LoginRequest, response: Response) -> dict[str, bool]:
    """Verify the admin password and issue a signed session cookie on success."""
    settings = get_container().settings
    if not settings.admin_password:
        _audit("login", "not_configured")
        raise HTTPException(status_code=503, detail="admin not configured")
    if not check_password(req.password, settings.admin_password):
        _audit("login", "failure")
        raise HTTPException(status_code=401, detail="invalid password")
    _audit("login", "success")
    token = issue_token(settings.app_master_key, _now(), ttl_hours=ADMIN_SESSION_TTL_HOURS)
    response.set_cookie(
        "admin_session",
        token,
        httponly=True,
        samesite="strict",
        # Secure derived from server config, never a client header: prod (TLS-terminated at
        # Vercel) always forces Secure; dev/tests over http stay usable (app_env defaults to dev).
        secure=settings.app_env == "prod",
        max_age=ADMIN_SESSION_TTL_HOURS * 3600,
        path="/admin",
    )
    return {"ok": True}


@admin_router.get("/session", dependencies=[Depends(require_admin)])
async def session() -> dict[str, bool]:
    """Cookie-only auth probe — NO database access, so a DB hiccup can't log anyone out."""
    return {"ok": True}


def _check_kind(kind: str) -> None:
    if kind not in KINDS:
        raise HTTPException(status_code=400, detail=f"unknown kind: {kind}")


@admin_router.get("/knowledge/{kind}", dependencies=[Depends(require_admin)])
async def get_knowledge(kind: str) -> dict[str, str]:
    """DB override if set, else the shipped seed file."""
    _check_kind(kind)
    loader = KnowledgeLoader(get_container().config_repo, SEEDS_DIR)
    return {"kind": kind, "content": await loader.get(kind)}


@admin_router.put("/knowledge/{kind}", dependencies=[Depends(require_admin)])
async def put_knowledge(kind: str, payload: dict[str, object]) -> dict[str, bool]:
    """Validate, store the override, and bump knowledge_version (cache invalidation)."""
    _check_kind(kind)
    try:
        content = validate_and_serialize(kind, payload)
    except ValidationError as exc:
        # Drop url/input/context: a custom field_validator's ValueError leaves a raw,
        # non-JSON-serializable object in ctx["error"] (→ 500 on render); input may carry
        # user data. Same three flags as the global RequestValidationError handler.
        raise HTTPException(
            status_code=422,
            detail=exc.errors(include_url=False, include_input=False, include_context=False),
        ) from exc
    repo = get_container().config_repo
    await repo.set_knowledge_override(kind, content)
    await repo.bump_config_int("knowledge_version")
    _audit("knowledge_set", "success", resource=f"knowledge:{kind}")
    return {"ok": True}


_PINCODE_ALIAS_LIST_LIMIT = 500
_BIGINT_MAX = 2**63 - 1


class PincodeAliasRequest(BaseModel):
    """An admin-curated 'this place name is acceptable for this pincode/district' alias.

    District keys are stored as ``name_key(key)`` so they compare like the check's own names.
    """

    scope: Literal["pincode", "district"]
    key: str = Field(max_length=200)
    accepted_name: str = Field(max_length=400)

    @model_validator(mode="after")
    def _validate_fields(self) -> "PincodeAliasRequest":
        name = self.accepted_name.strip()
        if not 1 <= len(name) <= 80:
            raise ValueError("accepted_name must be 1-80 characters")
        if any(unicodedata.category(ch).startswith("C") for ch in name):
            raise ValueError("accepted_name must not contain control or format characters")
        if not name_key(name):
            raise ValueError("accepted_name must contain letters")
        key = self.key.strip()
        if self.scope == "pincode":
            if not is_valid_pincode(key):
                raise ValueError("key must be a valid 6-digit pincode")
        else:
            key = name_key(key)
            if not key:
                raise ValueError("key must contain letters")
        self.accepted_name = name
        self.key = key
        return self


@admin_router.get("/pincode-aliases", dependencies=[Depends(require_admin)])
async def list_pincode_aliases() -> dict[str, list[dict[str, object]]]:
    rows = await get_container().ingest.list_pincode_aliases(_PINCODE_ALIAS_LIST_LIMIT)
    return {"aliases": [asdict(a) for a in rows]}


@admin_router.post("/pincode-aliases", dependencies=[Depends(require_admin)])
async def add_pincode_alias(req: PincodeAliasRequest) -> dict[str, bool]:
    await get_container().ingest.add_pincode_alias(req.scope, req.key, req.accepted_name)
    _audit("pincode_alias_add", "success", resource="pincode_alias")
    return {"ok": True}


@admin_router.delete("/pincode-aliases/{alias_id}", dependencies=[Depends(require_admin)])
async def delete_pincode_alias(
    alias_id: Annotated[int, Path(ge=1, le=_BIGINT_MAX)],
) -> dict[str, bool]:
    if not await get_container().ingest.delete_pincode_alias(alias_id):
        raise HTTPException(status_code=404, detail="alias not found")
    _audit("pincode_alias_delete", "success", resource="pincode_alias")
    return {"ok": True}


class ShopifyCredsRequest(BaseModel):
    """Blank/omitted field = keep the stored value (first-time setup requires client id+secret).

    ``webhook_signing_secret`` is the per-store secret shown on Admin -> Settings ->
    Notifications, used to sign webhooks the owner creates there. It is INDEPENDENT of the
    app's client_id/client_secret and additive — omitting it never affects first-time setup.
    """

    client_id: str | None = Field(default=None, max_length=256)
    client_secret: str | None = Field(default=None, max_length=256)
    webhook_signing_secret: str | None = Field(default=None, max_length=256)


def _clean(v: str | None) -> str | None:
    if v is None:
        return None
    stripped = v.strip()
    return stripped if stripped else None


@admin_router.get("/shopify", dependencies=[Depends(require_admin)])
async def shopify_status() -> dict[str, bool]:
    cfg = get_container().config
    has_id = await cfg.get_secret("shopify:client_id") is not None
    has_secret = await cfg.get_secret("shopify:client_secret") is not None
    has_webhook_secret = await cfg.get_secret("shopify:webhook_signing_secret") is not None
    return {
        "configured": has_id and has_secret,
        "webhook_signing_secret_configured": has_webhook_secret,
    }


@admin_router.post("/shopify", dependencies=[Depends(require_admin)])
async def set_shopify(req: ShopifyCredsRequest) -> dict[str, bool]:
    cfg = get_container().config
    client_id, client_secret = _clean(req.client_id), _clean(req.client_secret)
    webhook_signing_secret = _clean(req.webhook_signing_secret)
    existing_id = await cfg.get_secret("shopify:client_id")
    existing_secret = await cfg.get_secret("shopify:client_secret")
    if (existing_id is None and client_id is None) or (
        existing_secret is None and client_secret is None
    ):
        raise HTTPException(
            status_code=422, detail="first-time setup requires client_id and client_secret"
        )
    if client_id is not None:
        await cfg.set_secret("shopify:client_id", client_id)
    if client_secret is not None:
        await cfg.set_secret("shopify:client_secret", client_secret)
    # Additive transition secret: written only when supplied, independent of the client creds.
    if webhook_signing_secret is not None:
        await cfg.set_secret("shopify:webhook_signing_secret", webhook_signing_secret)
    _audit("credential_set", "success", resource="shopify")
    return {"ok": True}


_WA_ALL_FIELDS: tuple[str, ...] = WHATSAPP_SECRET_FIELDS + WHATSAPP_PLAIN_FIELDS


class WhatsAppCredsRequest(BaseModel):
    """All optional: blank/omitted keeps the stored value; first-time needs all six.

    ``phone_number_id``/``waba_id`` are digits-only and ``api_version`` is ``vNN.N`` so
    path-like junk cannot be stored and interpolated into the Graph API URL.
    """

    phone_number_id: str | None = Field(default=None, max_length=64, pattern=r"^\d{5,20}$")
    waba_id: str | None = Field(default=None, max_length=64, pattern=r"^\d{5,20}$")
    api_version: str | None = Field(default=None, max_length=16, pattern=r"^v\d+\.\d+$")
    access_token: str | None = Field(default=None, max_length=1024)
    app_secret: str | None = Field(default=None, max_length=256)
    verify_token: str | None = Field(default=None, max_length=256)


@admin_router.get("/whatsapp", dependencies=[Depends(require_admin)])
async def whatsapp_status() -> dict[str, object]:
    """Configured flag + NON-secret fields only."""
    cfg = await load_whatsapp_config(get_container().config)
    return {
        "configured": cfg is not None,
        "phone_number_id": cfg.phone_number_id if cfg else None,
        "waba_id": cfg.waba_id if cfg else None,
        "api_version": cfg.api_version if cfg else None,
    }


@admin_router.post("/whatsapp", dependencies=[Depends(require_admin)])
async def set_whatsapp(req: WhatsAppCredsRequest) -> dict[str, bool]:
    config = get_container().config
    values = {name: _clean(getattr(req, name)) for name in _WA_ALL_FIELDS}
    existing = await load_whatsapp_config(config)
    if existing is None:
        missing = [name for name in _WA_ALL_FIELDS if values[name] is None]
        if missing:
            raise HTTPException(
                status_code=422, detail=f"first-time setup requires: {', '.join(missing)}"
            )
    for name in WHATSAPP_SECRET_FIELDS:
        secret_value = values[name]
        if secret_value is not None:
            await config.set_secret(f"whatsapp:{name}", secret_value)
    for name in WHATSAPP_PLAIN_FIELDS:
        plain_value = values[name]
        if plain_value is not None:
            await config.set_plain(f"whatsapp:{name}", plain_value)
    _audit("credential_set", "success", resource="whatsapp")
    return {"ok": True}


_KIND_MESSAGES: dict[ProviderErrorKind, str] = {
    ProviderErrorKind.AUTH: "The API key was rejected by the provider. Please check the key.",
    ProviderErrorKind.RATE_LIMIT: (
        "The key looks valid, but the provider reports the quota or billing limit is"
        " exhausted for this model. Check your plan or billing."
    ),
    ProviderErrorKind.NOT_FOUND: (
        "The key looks valid, but the configured model is not available to this key."
    ),
    ProviderErrorKind.TIMEOUT: "Could not reach the provider to verify the key. Please retry.",
    # Generic, never the raw litellm/vendor exception text (matches jobs/router.py posture).
    ProviderErrorKind.UNKNOWN: "Could not verify the key with the provider.",
}

_RATE_LIMIT_SAVE_WARNING = (
    "Key saved. The model is rate-limited right now; replies may be briefly delayed."
)

# Safe fallback for env-provider (Vertex) verification failures. The raw provider error may
# embed the service-account JSON, so it is NEVER surfaced for env-auth providers.
_ENV_VERIFY_FAILED = (
    "Could not verify the provider credentials. Check the service-account JSON, "
    "project, and location."
)

# Env-auth (Vertex) failures have NO api_key — messages reference the service-account JSON,
# project, and location instead of "the key". Kept separate from _KIND_MESSAGES (api_key wording).
_ENV_KIND_MESSAGES: dict[ProviderErrorKind, str] = {
    ProviderErrorKind.AUTH: (
        "The service-account credentials were rejected by the provider. Check the"
        " service-account JSON, project, and location."
    ),
    ProviderErrorKind.RATE_LIMIT: (
        "The credentials look valid, but the provider reports the quota or billing limit is"
        " exhausted for this model, project, and location. Check your plan or billing."
    ),
    ProviderErrorKind.NOT_FOUND: (
        "The credentials look valid, but the configured model is not available. Check the"
        " model, project, and location."
    ),
    ProviderErrorKind.TIMEOUT: (
        "Could not reach the provider to verify the service-account JSON, project, and"
        " location. Please retry."
    ),
}


def _env_verify_detail(kind: ProviderErrorKind | None) -> str:
    """Safe 400 detail for an env-auth verification failure — never the raw provider error.

    Known kinds get a service-account-oriented message; UNKNOWN/None fall back to the generic
    Vertex message so the service-account JSON in a raw error can never leak into the response.
    """
    if kind is not None:
        mapped = _ENV_KIND_MESSAGES.get(kind)
        if mapped is not None:
            return mapped
    return _ENV_VERIFY_FAILED


class ProviderConfigRequest(BaseModel):
    provider: str = Field(max_length=64)
    api_key: str | None = Field(default=None, max_length=512)


@admin_router.get("/providers", dependencies=[Depends(require_admin)])
async def providers() -> list[dict[str, str]]:
    return [
        {
            "key": p.key,
            "label": p.label,
            "default_model": p.default_model,
            "auth_kind": p.auth_kind,
        }
        for p in list_providers()
    ]


@admin_router.get("/config", dependencies=[Depends(require_admin)])
async def provider_config() -> dict[str, object]:
    """Active provider status — NEVER returns the api_key."""
    cfg = get_container().config
    active = await cfg.get_plain("llm:active_provider")
    if not active:
        return {"configured": False, "provider": None}
    info = get_provider(active)
    if info is not None and info.auth_kind == "env":
        # Env-credential provider (Vertex): credentials come from env, no stored key needed.
        return {"configured": True, "provider": active}
    has_key = await cfg.get_secret(f"llm:api_key:{active}") is not None
    return {"configured": has_key, "provider": active if has_key else None}


@admin_router.post("/provider", dependencies=[Depends(require_admin)])
async def set_provider(req: ProviderConfigRequest) -> dict[str, bool | str]:
    """Verify the provider credentials BEFORE persisting.

    api_key providers: verify the pasted key, then encrypt-store it and activate.
    env-auth providers (Vertex): verify against env creds (no key), then activate WITHOUT
    storing any key. On env-auth failure only a safe message is returned — the raw error may
    embed the service-account JSON.
    """
    info = get_provider(req.provider)
    if info is None:
        raise HTTPException(status_code=400, detail=f"unknown provider: {req.provider}")
    verifier = build_provider(get_container().settings)
    cfg = get_container().config

    if info.auth_kind == "env":
        result = await verify_key(
            verifier, info.default_model, "", extra_params=info.request_params
        )
        if not result.ok:
            raise HTTPException(status_code=400, detail=_env_verify_detail(result.kind))
        # Activate without storing a key — env-auth credentials live in env, never the DB.
        await cfg.set_plain("llm:active_provider", req.provider)
        _audit("provider_set", "success", resource=f"llm:{req.provider}")
        return {"ok": True}

    # Trim the pasted key: a trailing newline or space (common on copy/paste) must not make
    # verification fail nor be stored. A whitespace-only key collapses to the same "required" 400.
    api_key = (req.api_key or "").strip()
    if not api_key:
        raise HTTPException(status_code=400, detail="api_key is required")
    result = await verify_key(
        verifier, info.default_model, api_key, extra_params=info.request_params
    )
    if not result.ok:
        if result.kind is ProviderErrorKind.RATE_LIMIT and info.accept_on_rate_limit:
            await cfg.set_secret(f"llm:api_key:{req.provider}", api_key)
            await cfg.set_plain("llm:active_provider", req.provider)
            _audit("provider_set", "success", resource=f"llm:{req.provider}")
            return {"ok": True, "warning": _RATE_LIMIT_SAVE_WARNING}
        detail = (
            _KIND_MESSAGES.get(result.kind, result.error or "verification failed")
            if result.kind
            else (result.error or "verification failed")
        )
        raise HTTPException(status_code=400, detail=detail)
    await cfg.set_secret(f"llm:api_key:{req.provider}", api_key)
    await cfg.set_plain("llm:active_provider", req.provider)
    _audit("provider_set", "success", resource=f"llm:{req.provider}")
    return {"ok": True}


@admin_router.get("/controls", dependencies=[Depends(require_admin)])
async def get_controls() -> AdminControls:
    return await load_controls(get_container().config)


async def _return_button_enabled(c: Container) -> bool:
    """The manual "Start return" feature switch (security M2, default OFF). Read live each call so a
    toggle in the admin panel takes effect immediately without a redeploy."""
    controls = await load_controls(c.config)
    return controls.return_button == "on"


@admin_router.put("/controls", dependencies=[Depends(require_admin)])
async def put_controls(controls: AdminControls) -> dict[str, bool]:
    await save_controls(get_container().config, controls)
    _audit("controls_set", "success", resource="controls")
    return {"ok": True}


class ManualReplyRequest(BaseModel):
    """Free-text message the admin types to send directly to a customer's WhatsApp."""

    text: str = Field(max_length=4096)


class ExchangeUpdateRequest(BaseModel):
    """Admin-driven advance of an exchange request's status and/or tracking links.

    All fields optional -- a single call can set any combination, or (rejected below) none.
    """

    status: ExchangeStatus | None = None
    return_tracking_url: str | None = Field(default=None, max_length=2048)
    replacement_tracking_url: str | None = Field(default=None, max_length=2048)


class TemplateSendRequest(BaseModel):
    """Admin-editable resend of one of the store's approved WhatsApp templates for an order.

    Length-bounded like the sibling ManualReplyRequest: order_name/template are short catalog/
    order identifiers, and each editable field value is capped near Meta's own ~1024-char
    template-parameter limit so no unbounded string rides in up to the 1 MiB body cap.
    """

    order_name: str = Field(max_length=64)
    template: str = Field(max_length=64)
    values: dict[
        Annotated[str, StringConstraints(max_length=64)],
        Annotated[str, StringConstraints(max_length=1024)],
    ] = Field(default_factory=dict, max_length=16)


class ErasureRequest(BaseModel):
    """DPDP right-to-erasure by phone number (E.164). The phone is PII — never logged.

    ASCII digits only: pydantic-core's ``\\d`` is Unicode-aware, so Arabic-Indic/fullwidth
    digit strings would pass yet match zero real rows (a false "success"). ``[0-9]`` pins it.
    """

    phone: str = Field(max_length=32, pattern=E164_FIELD_PATTERN)


@admin_router.post("/erasure", dependencies=[Depends(require_admin)])
@limiter.limit("10/minute")
async def erase_by_phone(request: Request, req: ErasureRequest) -> dict[str, object]:
    """Purge every row keyed to one phone number across the retention tables.

    Works today regardless of the (pending) retention period. Destructive and irreversible, so
    it is rate-limited like /login. Audit-logged as an erasure for *a* number — the number is
    never written to the log line; the resource is an HMAC fingerprint (recomputable, not PII).
    """
    c = get_container()
    # delete_by_phone runs FIRST and is atomic: if it raises, nothing has committed and the
    # endpoint 500s cleanly (no partial state). The complaint-row deletes run AFTER it, each
    # best-effort; any failure there is reported truthfully below rather than hidden (DPDP gap b).
    result = await c.ingest.delete_by_phone(req.phone)
    extra, failed = await _erase_complaint_rows(c, req.phone)
    deleted = {**asdict(result), **extra}
    deleted_total = sum(deleted.values())
    resource = f"phone:{_phone_fingerprint(req.phone)}"
    if failed:
        # A complaint-store delete failed, so the erasure is INCOMPLETE. Report it (ok:false /
        # partial) and audit "partial" -- never a blanket "success" on a legal obligation.
        _audit(
            "erasure",
            "partial",
            resource=resource,
            detail=f"deleted={deleted_total} failed={','.join(failed)}",
        )
        return {"ok": False, "partial": True, "deleted": deleted, "failed": failed}
    _audit("erasure", "success", resource=resource, detail=f"deleted={deleted_total}")
    return {"ok": True, "deleted": deleted}


async def _erase_complaint_rows(c: Container, phone: str) -> tuple[dict[str, int], list[str]]:
    """Explicit erasure of complaint rows, run OUTSIDE ``delete_by_phone``'s transaction.

    In Postgres the conversations FK cascade inside ``delete_by_phone`` already removes complaint
    rows owned by the erased customer's conversations; this additionally covers the in-memory
    stores and any row whose own phone differs from the conversation owner. Each delete is
    best-effort, but a failure (e.g. tables not yet migrated) is now RECORDED and returned as the
    second element so the endpoint can report a partial erasure instead of a false ``ok: true``
    (DPDP gap b, 2026-12-18) -- the failing table's count stays 0. The type is logged, never the
    phone (PII)."""
    counts = {"complaint_media": 0, "complaint_intakes": 0}
    failed: list[str] = []
    try:
        counts["complaint_media"] = await c.media.delete_by_phone(phone)
    except Exception as exc:
        logger.warning("erasure: complaint_media delete failed: type=%s", type(exc).__name__)
        failed.append("complaint_media")
    try:
        counts["complaint_intakes"] = await c.intakes.delete_by_phone(phone)
    except Exception as exc:
        logger.warning("erasure: complaint_intakes delete failed: type=%s", type(exc).__name__)
        failed.append("complaint_intakes")
    return counts, failed


@admin_router.get("/mappings", dependencies=[Depends(require_admin)])
async def list_mappings(limit: int = Query(default=50, ge=1, le=500)) -> list[dict[str, object]]:
    rows: list[MappingView] = await get_container().ingest.recent_mappings(limit)
    return [asdict(r) for r in rows]


@admin_router.get("/outbox", dependencies=[Depends(require_admin)])
async def list_outbox(limit: int = Query(default=50, ge=1, le=500)) -> list[dict[str, object]]:
    rows: list[OutboundView] = await get_container().ingest.recent_outbound(limit)
    return [asdict(r) for r in rows]


# body_params values trace back to Shopify webhook data (signed but attacker-typed under this
# repo's threat model). Cap each value and the joined total so one oversized param cannot inflate
# the response/DOM, matching list_conversations' existing 120-char preview truncation posture.
_TEMPLATE_VALUE_MAX = 200
_TEMPLATE_TEXT_MAX = 500


def _template_sent_text(payload_json: str) -> str:
    try:
        data = json.loads(payload_json)
    except (ValueError, TypeError):
        return "(unreadable template payload)"
    # json.loads("null"/"42"/"[]") parses successfully to a non-dict -- guard before .get so a
    # valid-but-non-dict payload degrades to the fallback instead of raising AttributeError (500).
    if not isinstance(data, dict):
        return "(unreadable template payload)"
    template = str(data.get("template", "?"))[:_TEMPLATE_VALUE_MAX]
    body_params = data.get("body_params")
    if isinstance(body_params, dict):
        raw_values: list[object] = list(body_params.values())
    elif isinstance(body_params, list):
        raw_values = body_params
    else:
        raw_values = []
    values = ", ".join(str(v)[:_TEMPLATE_VALUE_MAX] for v in raw_values)[:_TEMPLATE_TEXT_MAX]
    return f"{template} → {values}" if values else template


# Best-effort reconstruction of each approved template's approximate customer-facing wording, for
# admin-display purposes only (never sent anywhere) -- Meta's literal approved copy isn't stored
# in this codebase. Positional templates use a numbered-args format string; named templates use
# the exact payload_json body_params keys each one is built with (see
# docs/superpowers/specs/2026-08-15-order-type-routing-templated-replies-design.md and
# 2026-08-16-fulfillment-lifecycle-notifications-design.md for each template's param shape).
_TEMPLATE_MESSAGE_TEMPLATES: dict[str, str] = {
    "cod_confirmmsg": "Hi {0}, your order {1} has been confirmed. We will ship it soon.",
    "cod_cancel": "Hi {0}, your order {1} has been cancelled as requested.",
    "order_shipped": "Hi {0}, your order {1} has shipped via {2}. Track it here: {3}",
    "order_delivered": "Hi {0}, your order {1} has been delivered. Thank you for shopping with us!",
    "cod_confirmation": (
        "Hi {customer_name}, please confirm your Cash on Delivery order {order_id} for "
        "{product_name} ({product_color}, {product_size}) — {product_amount}."
    ),
    "prepaid_order": (
        "Hi {customer_name}, your order {order_id} for {product_name} ({product_color}, "
        "{product_size}) — {product_amount} has been received."
    ),
    "order_out_for_delivery": (
        "Hi {0}, your Thetavas order {1} is out for delivery today. Please keep your phone "
        "reachable so the courier can contact you."
    ),
    "order_delayed_in_transit": (
        "Hi {0}, your Thetavas order {1} is taking a little longer than usual to reach you. It "
        "is still on its way with the courier, and we are keeping track of it. If you have any "
        "questions, just reply to this message."
    ),
}


def _template_message_text(payload_json: str) -> str:
    """Reconstruct an approximate customer-facing message for a template_sent bubble.

    Falls back to _template_sent_text()'s raw "template -> params" format whenever the template
    name isn't mapped, the payload isn't a dict, or substitution fails (wrong param count/shape)
    -- this must never raise, a malformed row should degrade, not 500 the whole thread view.
    """
    try:
        data = json.loads(payload_json)
    except (ValueError, TypeError):
        return _template_sent_text(payload_json)
    if not isinstance(data, dict):
        return _template_sent_text(payload_json)
    template = data.get("template")
    fmt = _TEMPLATE_MESSAGE_TEMPLATES.get(str(template)) if isinstance(template, str) else None
    if fmt is None:
        return _template_sent_text(payload_json)
    body_params = data.get("body_params")
    try:
        if isinstance(body_params, dict):
            return fmt.format(**body_params)
        if isinstance(body_params, list):
            return fmt.format(*body_params)
    except (KeyError, IndexError, ValueError, AttributeError, TypeError):
        # Widened past KeyError/IndexError so a future template with a format-spec ({0:.2f}) or
        # nested lookup ({0.name}) can't raise ValueError/AttributeError/TypeError and break this
        # function's must-never-raise guarantee -- a malformed row degrades, it never 500s.
        return _template_sent_text(payload_json)
    return _template_sent_text(payload_json)


def _payload_template_name(payload_json: str) -> str | None:
    try:
        data = json.loads(payload_json)
    except (ValueError, TypeError):
        return None
    name = data.get("template") if isinstance(data, dict) else None
    return name if isinstance(name, str) else None


async def _template_catalog_for(payloads: list[str]) -> Catalog:
    """Cached Meta catalog for the templates in this thread. Display-only: ANY failure degrades to
    an empty catalog (the existing text fallback), never a 500 for the thread."""
    wanted = {n for n in map(_payload_template_name, payloads) if n}
    if not wanted:
        return {}
    container = get_container()
    try:
        return await get_catalog(container.config, container.http, wanted)
    except Exception as exc:  # display-only enrichment must never sink the thread
        logger.warning("template catalog unavailable: type=%s", type(exc).__name__)
        return {}


@admin_router.post("/templates/refresh", dependencies=[Depends(require_admin)])
@limiter.limit("6/minute")
async def refresh_template_catalog(request: Request, response: Response) -> dict[str, object]:
    """Force a re-fetch of Meta's approved templates (primes/refreshes the admin display cache)."""
    c = get_container()
    try:
        snap = await refresh_catalog(c.config, c.http)
    except WhatsAppNotConfigured:
        _audit("admin_template_refresh", "failure", detail="not_configured")
        response.status_code = 409
        return {"ok": False, "error": "whatsapp not configured"}
    except (TemplateFetchError, VaultError) as exc:
        logger.warning("template refresh failed: type=%s", type(exc).__name__)
        _audit("admin_template_refresh", "failure")
        response.status_code = 502
        return {"ok": False, "error": "template fetch failed"}
    count = catalog_size(snap.templates)
    _audit("admin_template_refresh", "success", detail=f"templates={count}")
    return {"ok": True, "templates": count}


@admin_router.get("/conversations", dependencies=[Depends(require_admin)])
# Higher ceiling than the sibling mutation routes (30/min): this is the polled thread list --
# pollTick hits it every 10s (~6/min per open tab, since 2026-08-29) and "Load older" can fan a few
# pages per click -- so 120/min gives normal multi-tab polling + interactive paging comfortable
# headroom while still capping a runaway loop or an abusive client. The per-row N+1 that used to
# make this endpoint expensive is gone (2026-08-29): the per-thread enrichment is now page-wide
# batched, so a page costs a handful of queries instead of ~8 per row.
@limiter.limit("120/minute")
async def list_conversations(
    request: Request,
    # Max lowered 500 -> 100 (each displayed thread costs one find_messages preview query, so a
    # high limit is a per-request N+1 amplifier on the shared pool; admin-only, so a cap suffices).
    limit: int = Query(default=50, ge=1, le=100),
    # Keyset paging cursor: the previous page's `next_cursor` (an ISO-8601 last-active stamp). The
    # source queries return only threads STRICTLY older than it, so the whole history is reachable
    # page by page (the reported bug was that only the newest `limit` threads ever loaded). An
    # OFFSET scan is deliberately avoided -- it re-reads every prior row on the shared pool.
    before_last_active_at: str | None = Query(default=None, max_length=64),
    # Server-side thread search: matches phone substring across all three activity sources AND the
    # order mirror (order name / customer name). Client-side filtering could only ever search the
    # loaded page, so an older chat was unfindable -- this pushes the match into the DB queries.
    # max_length mirrors the sibling free-text inputs' defensive caps (admin-gated, so not
    # exploitable -- just consistent); an ISO stamp cursor is ~32 chars, so 64 is ample.
    q: str | None = Query(default=None, max_length=128),
) -> dict[str, object]:
    c = get_container()
    term = (q or "").strip() or None
    # phone_like narrows the three activity sources during search; the order mirror is searched
    # separately via search_order_phones (which also covers order name / customer name).
    phone_like = term

    # Union distinct phones across all THREE activity sources (plus the order mirror when searching)
    # so a customer who only ever received an order confirmation (no conversation row) still
    # appears. Normalize every candidate to E.164 before deduping so one customer is never listed
    # twice under two formats. get_or_create below is a display-only lookup: its ON CONFLICT branch
    # is a self-assignment (no bump on an existing row), and recent_conversations() excludes any
    # message-less row -- so a brand-new row's DEFAULT now() stamp can never leak in as recency.
    last_active_by_phone: dict[str, str | None] = {}
    ordered_phones: list[str] = []
    seen: set[str] = set()

    def _add(raw: str, last_active: str | None) -> None:
        norm = normalize_phone(raw)
        if norm is None:
            return
        if norm not in seen:
            seen.add(norm)
            ordered_phones.append(norm)
        # Take the MAXIMUM stamp across all sources for a phone, not first-non-None-wins:
        # a stale conversations.last_active_at must never mask a genuinely more-recent
        # outbound_messages/order_actions timestamp for the same phone. ISO-8601 strings compare
        # lexicographically in timestamp order (same convention the sorts below rely on).
        if last_active is not None:
            existing = last_active_by_phone.get(norm)
            if existing is None or last_active > existing:
                last_active_by_phone[norm] = last_active

    summaries: list[ConversationSummary] = await c.conversations.recent_conversations(
        limit, before=before_last_active_at, phone_like=phone_like
    )
    for s in summaries:
        _add(s.user_id, s.last_active_at)
    # Each source returns (identifier, latest_iso) ordered by recency, so an outbound-only or
    # tap-only customer carries its REAL last-active stamp into the union sort below (not None) --
    # and each source's own LIMIT already keeps its most-recent, not a lexicographic-first, slice.
    outbound = await c.ingest.distinct_outbound_phones(
        limit, before=before_last_active_at, phone_like=phone_like
    )
    for phone, last_active in outbound:
        _add(phone, last_active)
    taps = await c.ingest.distinct_order_action_wa_ids(
        limit, before=before_last_active_at, phone_like=phone_like
    )
    for wa, last_active in taps:
        _add(wa, last_active)
    mirror_hits: list[tuple[str, str | None]] = []
    if term is not None:
        mirror_hits = await c.ingest.search_order_phones(term, limit, before=before_last_active_at)
        for phone, last_active in mirror_hits:
            _add(phone, last_active)

    # Truncate to `limit` BEFORE the per-thread queries so the union (up to 4*limit candidates)
    # cannot amplify the preview/get_or_create work beyond `limit` rows. Order by the captured
    # (MAX-across-sources) last_active so the most-recently-active threads are the ones we
    # materialize; every source supplies a real recency stamp, so no source sorts artificially last.
    ordered_phones.sort(key=lambda p: str(last_active_by_phone.get(p) or ""), reverse=True)
    # There is more history to page through if the union already overflowed one page, OR if any
    # source filled its own LIMIT (more rows may sit just below it). The cursor for the next page
    # is the boundary phone's MAX-across-sources stamp, so the next request fetches strictly older.
    any_source_full = (
        len(summaries) >= limit
        or len(outbound) >= limit
        or len(taps) >= limit
        or len(mirror_hits) >= limit
    )
    has_more = len(ordered_phones) > limit or any_source_full
    page_phones = ordered_phones[:limit]
    next_cursor = last_active_by_phone.get(page_phones[-1]) if (page_phones and has_more) else None

    # PAGE-WIDE BATCHING (2026-08-29 egress work): the per-thread loop below used to fire ~8 pooled
    # queries PER ROW (get_or_create + preview + mirrored-orders[3 sub-queries] + unread + paused +
    # exchanges) -> up to ~400 queries for one 50-row page, re-run on every poll tick. Each lookup
    # is now a SINGLE page-wide batched query (`= ANY($1)` / unnest, grouped back by key in Python),
    # following the exact pattern find_mirrored_orders_by_phone already used internally. Net: ~400
    # per-page queries down to a handful. Nothing about the response envelope or any thread field
    # changes -- the values are identical, just computed in far fewer round trips.
    thread_id_by_phone = await c.conversations.get_or_create_batch(page_phones)
    previews_by_phone = await c.conversations.last_messages_by_user_ids(page_phones)
    # The mirror read now SELECTs Task-4's new fulfillment columns, which do not exist until the
    # owner runs the schema migration -- pre-migration asyncpg raises UndefinedColumnError. Degrade
    # to "no order names" (same nature as the exchanges guard below), never 500 the whole list.
    try:
        orders_by_phone = await c.ingest.find_mirrored_orders_by_phones(page_phones)
    except Exception as exc:
        logger.warning("admin mirror lookup degraded (thread list): type=%s", type(exc).__name__)
        orders_by_phone = {}
    thread_ids = [thread_id_by_phone[p] for p in page_phones]
    unread_by_thread = await c.conversations.count_unread_messages_batch(thread_ids)
    paused_by_thread = await c.conversations.get_paused_until_batch(thread_ids)
    muted_by_thread = await c.conversations.get_ai_muted_batch(thread_ids)
    # Exchange + mirror lookups touch tables/features that can be mid-migration in some environments
    # (documented in error_learnings.md 2026-08-21/24) -- a failure there must degrade this list to
    # "no exchange badges / no order names", never 500 the whole thread list. Same guard nature as
    # the per-call try/except these batched calls replace.
    try:
        exchanges_by_phone = await c.exchanges.list_for_phones(page_phones)
    except Exception as exc:
        logger.warning("failed to batch exchanges for thread list: type=%s", type(exc).__name__)
        exchanges_by_phone = {}

    # Distinct template names actually sent to each phone, for the Template dropdown filter. Same
    # degrade-to-empty guard as the exchanges lookup above: a failure here must drop the template
    # badges, never 500 the whole thread list.
    try:
        templates_by_phone = await c.ingest.templates_sent_by_phones(page_phones)
    except Exception as exc:
        logger.warning(
            "failed to batch templates_sent for thread list: type=%s", type(exc).__name__
        )
        templates_by_phone = {}

    # One query for the whole page. A missing support_cases table degrades to "no open cases".
    try:
        open_case_ids = await c.cases.open_case_conversation_ids()
    except Exception as exc:
        logger.warning("admin case lookup degraded (thread list): type=%s", type(exc).__name__)
        open_case_ids = set()

    now = datetime.now(UTC)
    result: list[dict[str, object]] = []
    for norm in page_phones:
        thread_id = thread_id_by_phone[norm]
        recent = previews_by_phone.get(norm)
        preview = recent.content[:120] if recent is not None else ""
        # Prefer the latest message timestamp; fall back to the MAX-across-sources last_active
        # captured above (used for outbound-only / tap-only threads that have no messages).
        last_active = recent.created_at if recent is not None else last_active_by_phone.get(norm)

        orders_for_phone = orders_by_phone.get(norm, [])
        orders_sorted_for_name = sorted(
            orders_for_phone, key=lambda o: str(o.updated_at or ""), reverse=True
        )
        customer_name: str | None = None
        if orders_sorted_for_name and orders_sorted_for_name[0].customer:
            cust = orders_sorted_for_name[0].customer
            name = " ".join(p for p in (cust.first_name, cust.last_name) if p).strip()
            customer_name = name or None
        order_names = [o.name for o in orders_for_phone]
        order_state = order_state_of(orders_sorted_for_name[0]) if orders_sorted_for_name else None

        unread_count = unread_by_thread.get(thread_id, 0)
        paused_until = paused_by_thread.get(thread_id)
        ai_paused = paused_until is not None and paused_until > now
        ai_muted = muted_by_thread.get(thread_id, False)

        exchange_requests_for_phone = exchanges_by_phone.get(norm, [])
        exchange_unprocessed = any(
            r.status == "requested" and not r.return_tracking_url
            for r in exchange_requests_for_phone
        )
        exchange_processed = any(
            r.status != "requested" or r.return_tracking_url for r in exchange_requests_for_phone
        )

        result.append(
            {
                "thread_id": thread_id,
                "phone": norm,
                "last_active_at": last_active,
                "preview": preview,
                "customer_name": customer_name,
                "order_names": order_names,
                "order_state": order_state,
                "unread_count": unread_count,
                "ai_paused": ai_paused,
                "ai_muted": ai_muted,
                "case_open": thread_id in open_case_ids,
                "exchange_unprocessed": exchange_unprocessed,
                "exchange_processed": exchange_processed,
                "templates_sent": templates_by_phone.get(norm, []),
            }
        )

    result.sort(key=lambda r: str(r["last_active_at"] or ""), reverse=True)
    # Envelope (not a bare list) so the admin UI can page: `next_cursor` feeds the next request's
    # before_last_active_at, `has_more` gates the "Load older chats" control. The cursor is the
    # boundary phone's MAX-across-sources stamp, so a source-straddling phone may reappear on the
    # next page with an older stamp -- the frontend dedupes by phone, so that is harmless.
    return {"threads": result, "next_cursor": next_cursor, "has_more": has_more}


def order_state_of(order: Order) -> str:
    """Coarse state of one order for the chat list: cancelled > dispatched > open.

    Read-only, derived from fields the mirror already carries (no extra query). "dispatched" means a
    fulfillment exists or Shopify reports the order fulfilled/partial.
    """
    # The batched list read does not hydrate fulfillments, so "delivered" (a per-fulfillment
    # shipment_status) is only known in the thread detail; a delivered order reads "dispatched".
    if order.cancelled_at:
        return "cancelled"
    if order.fulfillments or (order.fulfillment_status or "").lower() in {"fulfilled", "partial"}:
        return "dispatched"
    return "open"


def _order_summary(
    order: Order,
    exchange: ExchangeRequest | None = None,
) -> dict[str, object]:
    tracking_company = tracking_number = tracking_url = None
    if order.fulfillments:
        first = order.fulfillments[0]
        tracking_company = first.tracking_company
        tracking_number = first.tracking_number
        tracking_url = first.tracking_url
    customer_name = None
    address_line1 = address_line2 = city = state = postal_code = None
    if order.customer:
        name = " ".join(
            p for p in (order.customer.first_name, order.customer.last_name) if p
        ).strip()
        customer_name = name or None
        address_line1 = order.customer.address_line1
        address_line2 = order.customer.address_line2
        city = order.customer.city
        state = order.customer.state
        postal_code = order.customer.postal_code
    summary: dict[str, object] = {
        "order_name": order.name,
        "financial_status": order.financial_status,
        "fulfillment_status": order.fulfillment_status,
        "cancelled_at": order.cancelled_at,
        "is_cod": order.is_cod(),
        "total_amount": order.total.amount if order.total else None,
        "total_currency": order.total.currency if order.total else None,
        # The COD balance still due on delivery, shown alongside the total on a partial-COD order
        # (e.g. a ₹99 advance on a ₹1,049 order -> "950.00"). None for prepaid, fully-unpaid COD,
        # and any missing/zero/unparseable outstanding -- the panel then shows the plain total.
        "amount_due_on_delivery": order.cod_balance_due(),
        "tags": list(order.tags),
        "tracking_company": tracking_company,
        "tracking_number": tracking_number,
        "tracking_url": tracking_url,
        "fulfillments": [
            {
                "courier": f.tracking_company,
                "tracking_number": f.tracking_number,
                "shipment_status": f.shipment_status,
                "tracking_checked_at": f.tracking_checked_at,
            }
            for f in order.fulfillments
        ],
        "customer_name": customer_name,
        "address_line1": address_line1,
        "address_line2": address_line2,
        "city": city,
        "state": state,
        "postal_code": postal_code,
        "line_items": [
            {
                "title": li.title,
                "quantity": li.quantity,
                "variant_title": li.variant_title,
                "price_amount": li.price.amount if li.price else None,
                "price_currency": li.price.currency if li.price else None,
            }
            for li in order.line_items
        ],
    }
    if exchange is not None:
        summary["exchange"] = {
            "id": exchange.id,
            "requested_size": exchange.requested_size,
            "status": exchange.status,
            "requested_at": exchange.requested_at,
            "return_tracking_url": exchange.return_tracking_url,
            "replacement_tracking_url": exchange.replacement_tracking_url,
        }
    return summary


@admin_router.get("/conversations/{thread_id}", dependencies=[Depends(require_admin)])
async def get_conversation_thread(thread_id: int) -> dict[str, object]:
    c = get_container()
    # Resolve the conversation's normalized phone from the opaque id; a bad literal id genuinely
    # does not exist -> 404 (distinct from "no messages yet", which is a real empty thread).
    user_id = await c.conversations.get_user_id(thread_id)
    if user_id is None:
        raise HTTPException(status_code=404, detail="thread not found")

    entries: list[dict[str, object]] = []

    for msg in await c.conversations.find_messages_by_user_id(user_id, limit=200):
        entry: dict[str, object] = {
            "type": "customer_message" if msg.role == "user" else "ai_reply",
            "timestamp": msg.created_at,
            "text": msg.content,
        }
        # delivery_status only applies to an outbound (assistant) send; a customer_message has no
        # send-direction, so the field is added only for ai_reply entries.
        if msg.role == "assistant":
            entry["delivery_status"] = msg.delivery_status
            entry["sender"] = msg.sender
        entries.append(entry)

    # user_id is the normalized E.164 phone; outbound rows are keyed on that same form.
    outbound_rows = await c.ingest.find_outbound_by_phone(user_id, limit=200)
    catalog = await _template_catalog_for([row.payload_json for row in outbound_rows])
    for row in outbound_rows:
        sent_entry: dict[str, object] = {
            "type": "template_sent",
            "timestamp": row.created_at,
            "text": _template_message_text(row.payload_json),
            "status": row.state,
            "delivery_status": row.delivery_status,
        }
        rendered = render_template_message(catalog, row.payload_json)
        if rendered is not None:
            # Additive: real approved copy + header/footer/buttons; `text` stays populated.
            sent_entry["text"] = rendered.text
            sent_entry.update(rendered.entry_fields())
        entries.append(sent_entry)

    # Button taps are no longer surfaced from the order_actions AUDIT rows here (Option A, full
    # conversation visibility, 2026-12-18): dispatch_button now persists every tap as a role='user'
    # message and every tap-reply as a role='assistant' message, so a tap appears above as an
    # ordinary customer_message/ai_reply pair -- including the no-mutation branches that write no
    # audit row at all. Rendering the audit rows too would double-show every successful tap, so the
    # display is driven purely off the messages table. order_actions remains the authoritative
    # audit/idempotency record (reconcile_cancels, size-edit claims, /activity change detection).

    # Guarded for the same reason as the exchanges lookup below: a failure here (e.g. the
    # inbound_images table missing before the owner runs its migration) must never sink the
    # whole entries/orders payload -- on failure the thread simply shows no photo bubbles.
    try:
        for img in await c.ingest.find_inbound_images_by_phone(user_id, limit=200):
            entries.append(
                {
                    "type": "customer_image",
                    "timestamp": img.created_at,
                    "image_id": img.id,
                    "mime_type": img.mime_type,
                }
            )
    except Exception as exc:
        logger.warning(
            "failed to load inbound images for thread %s: type=%s", thread_id, type(exc).__name__
        )

    # Timestamps are ISO 8601 strings (or None -> ""), which sort lexicographically in
    # chronological order. str() keeps the key type mypy-checkable (object -> str).
    entries.sort(key=lambda e: str(e["timestamp"] or ""))

    # Mirror read pulls Task-4's new fulfillment columns; pre-migration asyncpg raises
    # UndefinedColumnError. Degrade to "no orders" (same nature as the exchanges guard below), never
    # 500 the whole thread detail.
    try:
        orders = await c.ingest.find_mirrored_orders_by_phone(user_id)
    except Exception as exc:
        logger.warning("admin mirror lookup degraded (thread detail): type=%s", type(exc).__name__)
        orders = []
    orders_sorted = sorted(orders, key=lambda o: str(o.updated_at or ""), reverse=True)
    # Guarded for the same reason as the mark_read call below: a failure in the exchange lookup
    # (e.g. the exchange_requests table missing in an environment) must never sink the whole
    # entries/orders payload. The store sits behind the ExchangeStore Protocol -- the router does
    # not import the DB driver -- so the concrete failure (asyncpg PostgresError, OSError, ...) is
    # caught as Exception here, exactly like the sibling guard. On failure orders simply carry no
    # exchange details.
    exchanges_by_order_gid: dict[str, ExchangeRequest] = {}
    try:
        exchanges_by_order_gid = {e.order_gid: e for e in await c.exchanges.list_for_phone(user_id)}
    except Exception as exc:
        logger.warning(
            "failed to load exchanges for thread %s: type=%s", thread_id, type(exc).__name__
        )
    order_summaries: list[dict[str, object]] = []
    for o in orders_sorted:
        summary = _order_summary(o, exchanges_by_order_gid.get(o.gid))
        summary["confirmation_status"] = await _confirmation_status(c, o.gid)
        order_summaries.append(summary)

    paused_until = await c.conversations.get_paused_until(thread_id)
    ai_muted = await c.conversations.get_ai_muted(thread_id)
    # Opening a thread marks it read. Since 2026-08-29 this endpoint fires on click-open and only on
    # a poll tick where the cheap /activity check detected a real change (not every tick) -- so
    # mark_read still runs whenever new content actually arrives, just not on a no-op tick. Placed
    # last and guarded so a failure here can never prevent the entries/orders payload from returning
    # -- worst case a badge stays stale one tick, never a broken thread view.
    try:
        await c.conversations.mark_read(thread_id, datetime.now(UTC))
    except Exception:
        logger.warning("failed to mark thread %s as read", thread_id)
    # The manual "Start return" feature switch (security M2, default OFF) -- the panel hides the
    # button when this is False. Fail CLOSED to hidden if controls cannot be read, so a config blip
    # never surfaces a gated button; the server-side 409 gate on GET/POST is the real enforcement.
    try:
        return_button_enabled = await _return_button_enabled(c)
    except Exception as exc:
        logger.warning(
            "return_button flag read failed for thread %s: type=%s", thread_id, type(exc).__name__
        )
        return_button_enabled = False
    return {
        "entries": entries,
        "orders": order_summaries,
        "paused_until": paused_until.isoformat() if paused_until else None,
        "ai_muted": ai_muted,
        "case_open": await _case_open(c, thread_id),
        "return_button_enabled": return_button_enabled,
    }


async def _confirmation_status(c: Container, order_gid: str) -> str | None:
    """The order's confirmation status (order_mappings.status), or None if unknown.

    Read-only and best-effort: a failed lookup degrades to None (the header bar then shows the
    Confirmed step as not reached) and never fails the thread detail.
    """
    try:
        return await c.ingest.get_mapping_status(order_gid)
    except Exception as exc:
        logger.warning("admin mapping-status lookup degraded: type=%s", type(exc).__name__)
        return None


async def _case_open(c: Container, thread_id: int) -> bool:
    try:
        return await c.cases.get_open(thread_id) is not None
    except Exception as exc:
        logger.warning("case lookup failed for thread %s: type=%s", thread_id, type(exc).__name__)
        return False


def _newer(current: datetime | None, candidate: datetime | None) -> datetime | None:
    """MAX of two optional timestamps (None = absent)."""
    if candidate is None:
        return current
    if current is None or candidate > current:
        return candidate
    return current


@admin_router.get("/conversations/{thread_id}/activity", dependencies=[Depends(require_admin)])
async def get_conversation_activity(thread_id: int) -> dict[str, object]:
    """Cheap "has this thread changed" check for the admin chat poll (2026-08-29 egress work).

    The poll used to re-fetch the FULL thread detail (up to ~800 rows across 5+ tables, plus a
    mark_read write) every tick while a thread stayed open, even when nothing had changed. This
    endpoint returns a tiny signature instead -- a single `latest` activity timestamp (MAX across
    the customer's messages / outbound sends / button taps / inbound images / order+fulfillment
    mirror-sync / exchange updates) plus `paused_until`, in a handful of scalar queries. The client
    only pays for the full get_conversation_thread fetch (which still marks the thread read) when
    this signature differs from what it last saw. `paused_until` is returned SEPARATELY from
    `latest` so a future pause stamp can never mask a newer customer message (see ThreadActivity).
    """
    c = get_container()
    activity = await c.conversations.thread_activity(thread_id)
    if activity is None:
        # A bad literal id genuinely does not exist -> 404, exactly like get_conversation_thread.
        raise HTTPException(status_code=404, detail="thread not found")
    user_id = activity.user_id
    # order_actions.actor_wa_id is written RAW (no +); query with both candidate keys, same as the
    # full thread detail does, so a button tap moves the signature into the right thread.
    wa_ids = list({user_id, user_id.lstrip("+")})
    latest = activity.latest_message_at

    # Each enrichment source is guarded so a mid-migration table (inbound_images / exchange table)
    # degrades this signal gracefully -- worst case the client misses a change for that one category
    # for one tick and catches it via another signal, never a 500 (same posture as the thread-detail
    # guards). The ingest method has its own internal inbound_images fallback; this outer guard
    # covers any other DB failure.
    try:
        latest = _newer(latest, await c.ingest.latest_activity_for_phone(user_id, wa_ids))
    except Exception as exc:
        logger.warning(
            "activity: ingest lookup failed for thread %s: type=%s", thread_id, type(exc).__name__
        )
    try:
        latest = _newer(latest, await c.exchanges.latest_activity_for_phone(user_id))
    except Exception as exc:
        logger.warning(
            "activity: exchange lookup failed for thread %s: type=%s", thread_id, type(exc).__name__
        )

    return {
        "latest": latest.isoformat() if latest is not None else None,
        "paused_until": (
            activity.paused_until.isoformat() if activity.paused_until is not None else None
        ),
        "ai_muted": activity.ai_muted,
        "case_open": await _case_open(c, thread_id),
    }


@admin_router.get(
    "/conversations/{thread_id}/images/{image_id}", dependencies=[Depends(require_admin)]
)
async def get_conversation_image(thread_id: int, image_id: int) -> Response:
    c = get_container()
    user_id = await c.conversations.get_user_id(thread_id)
    if user_id is None:
        raise HTTPException(status_code=404, detail="thread not found")
    image = await c.ingest.get_inbound_image(image_id)
    # Ownership check: an image id belonging to a DIFFERENT thread's phone must never be
    # revealed via this thread's id.
    if image is None or image.phone_e164 != user_id:
        raise HTTPException(status_code=404, detail="image not found")
    return Response(content=image.bytes, media_type=image.mime_type)


@admin_router.post("/exchanges/{exchange_id}", dependencies=[Depends(require_admin)])
@limiter.limit("30/minute")
async def update_exchange(
    request: Request, exchange_id: int, body: ExchangeUpdateRequest
) -> dict[str, object]:
    """Advance an exchange request's status and/or its tracking links.

    No courier/QC integration exists (design doc) -- this is the only way any of these fields
    ever changes after the exchange agent creates the request. Same require_admin + rate-limit
    pattern as the sibling admin-mutation endpoints (send_manual_reply, send_admin_template).
    """
    c = get_container()
    # A missing row is a genuine 404; a store-level failure (DB blip, schema drift, connection
    # issue) must surface as a clean 503, matching this router's "store/service unavailable"
    # convention (e.g. the login/whatsapp not-configured 503s) -- never a raw 500. This is a
    # mutation endpoint, so unlike the display-only thread-detail lookup we cannot degrade and
    # proceed: without the existing record there is nothing to advance, so we return the error.
    # The store sits behind the ExchangeStore Protocol, so the concrete failure is caught as
    # Exception here.
    try:
        existing = await c.exchanges.get(exchange_id)
    except Exception as exc:
        logger.warning(
            "failed to load exchange %s for update: type=%s", exchange_id, type(exc).__name__
        )
        _audit("exchange_update", "failure", resource=f"exchange:{exchange_id}")
        raise HTTPException(status_code=503, detail="exchange store unavailable") from exc
    if existing is None:
        _audit("exchange_update", "failure", resource=f"exchange:{exchange_id}")
        raise HTTPException(status_code=404, detail="exchange request not found")
    if body.status is not None:
        await c.exchanges.set_status(exchange_id, body.status)
    if body.return_tracking_url is not None:
        await c.exchanges.set_return_tracking_url(exchange_id, body.return_tracking_url)
    if body.replacement_tracking_url is not None:
        await c.exchanges.set_replacement_tracking_url(exchange_id, body.replacement_tracking_url)
    _audit("exchange_update", "success", resource=f"exchange:{exchange_id}")
    return {"ok": True}


@admin_router.post("/conversations/{thread_id}/resume", dependencies=[Depends(require_admin)])
async def resume_conversation(thread_id: int) -> dict[str, object]:
    """Manually clear a conversation's AI handoff pause, putting the AI back in charge.

    Reuses the existing pause_until/get_paused_until primitives (core/conversation.py's pause
    check is ``now < paused_until``) -- setting ``until`` to now is equivalent to clearing the
    pause, so no new store method is needed. A conversation that isn't currently paused is a
    harmless no-op. Resume AI also resolves the open support case AND clears the "No more AI" mute
    (owner decision 2026-12-13) -- it is the single action that puts the AI fully back in charge,
    so it must undo both the transient pause and the persistent mute.
    """
    c = get_container()
    user_id = await c.conversations.get_user_id(thread_id)
    if user_id is None:
        raise HTTPException(status_code=404, detail="thread not found")
    await c.conversations.pause_until(thread_id, datetime.now(UTC))
    await c.conversations.set_ai_muted(thread_id, False)
    try:
        await c.cases.resolve_open_for_conversation(thread_id, datetime.now(UTC), "admin")
    except Exception as exc:
        logger.warning("case resolve failed for thread %s: type=%s", thread_id, type(exc).__name__)
    _audit("resume_ai", "success", resource=f"thread:{thread_id}")
    return {"ok": True}


@admin_router.post("/conversations/{thread_id}/no-more-ai", dependencies=[Depends(require_admin)])
async def mute_conversation(thread_id: int) -> dict[str, object]:
    """Mute the AI for one chat -- the "No more AI" button (owner decision 2026-12-13).

    While muted, core/conversation.py's inbound free-text path stays COMPLETELY SILENT to this
    customer -- no AI reply AND no case-open holding ack. The inbound message is still stored and
    marks the thread unread. Deterministic / system sends (order-confirmation push, proactive
    shipping updates, safe Confirm/Cancel & size-change button taps) are unaffected -- none consult
    the mute. Backed by the dedicated ``ai_muted`` flag, NOT paused_until, so a later manual reply
    (which resets paused_until) cannot silently re-enable the AI. Only "Resume AI" clears it.
    Idempotent -- muting an already-muted chat is a harmless no-op. Returns the new state.
    """
    c = get_container()
    user_id = await c.conversations.get_user_id(thread_id)
    if user_id is None:
        raise HTTPException(status_code=404, detail="thread not found")
    await c.conversations.set_ai_muted(thread_id, True)
    _audit("no_more_ai", "success", resource=f"thread:{thread_id}")
    return {"ok": True, "ai_muted": True}


async def _resolve_order_for_thread(
    c: Container, thread_id: int, order_name: str
) -> AuthorizedOrder | None:
    """Re-fetch the order LIVE and ownership-check it against the thread's phone.

    ``order_name`` is the order NAME the panel holds (``tavas9001``; a leading ``#`` arrives
    URL-encoded as ``%23`` and is normalised away by ``find_order_by_name``). The panel only ever
    sends names, so there is no gid branch. Returns ``None`` for an unknown thread, an
    unfetchable/unknown order, OR an order that does not belong to the thread's phone -- all
    collapse to one non-enumerable 404 at the call site (Critical Rule 3)."""
    phone = await c.conversations.get_user_id(thread_id)
    if phone is None:
        return None
    return await resolve_by_order_name(c.shopify, phone, order_name)


@admin_router.get("/orders/{order_name}/details", dependencies=[Depends(require_admin)])
@limiter.limit("60/minute")
async def get_order_details(
    request: Request, order_name: str, thread_id: int = Query(..., ge=1, le=_MAX_THREAD_ID)
) -> dict[str, object]:
    """Live prefill for the editable Order Details panel: the order's current shipping address,
    its tags (with the locked bot-managed ones flagged), and whether an address edit is allowed.

    Read-only; makes one live Shopify order read (ownership-checked). Used only when the admin
    actually opens the edit form, so normal browsing adds no Shopify calls. Rate-limited at
    60/minute (same as the sibling template-list read). Not audited: like every other admin GET
    in this router (session, knowledge, templates, pincode-aliases), reads carry no audit line --
    only mutations and credential changes do."""
    c = get_container()
    auth = await _resolve_order_for_thread(c, thread_id, order_name)
    if auth is None:
        raise HTTPException(status_code=404, detail="order not found")
    controls = await load_controls(c.config)
    locked = system_tags(controls)
    order = auth.order
    return {
        "order_name": order.name,
        "shipping_address": shipping_address_dict(order),
        "tags": list(order.tags),
        "system_tags": [t for t in order.tags if is_system_tag(t, locked)],
        "address_editable": not (order.is_cancelled() or order.is_dispatched())
        and order.shipping_address is not None,
    }


@admin_router.post("/orders/{order_name}/details", dependencies=[Depends(require_admin)])
@limiter.limit("30/minute")
async def update_order_details(
    request: Request, order_name: str, body: OrderDetailsRequest, response: Response
) -> dict[str, object]:
    """Write the admin's edits (shipping address and/or free tags) to Shopify, then refresh the
    local mirror. Deterministic admin action -- no LLM, no send_decision (this is not a customer
    message). Re-fetches the order LIVE and ownership-checks it before any mutation; refuses a
    cancelled/dispatched/address-less order's address change (409); validates through
    core/address_rules (422 with field_errors); protects bot-managed system tags (422) and
    rejects malformed tag edits -- comma, add/remove overlap (422).

    Outcome reporting is precise about what reached Shopify:
    - every write committed AND the read-back + mirror refresh succeeded -> 200 ``{"ok": true}``
      echoing Shopify's truth;
    - every write committed but the read-back/mirror refresh failed -> 200 ``{"ok": true,
      "saved_unconfirmed": true, "note": ...}`` (the edit stands; the panel should reload to
      confirm) -- NOT a "nothing changed" error;
    - a LATER write failed after an earlier one committed -> 502 ``{"ok": false, "partial": true,
      "applied": [...]}`` (half-written; reload);
    - the FIRST write failed (nothing committed) -> 502 ``{"ok": false, "error": ...}`` matching
      the sibling manual-reply shape; a throttle is a distinct 503 "Shopify is busy" message.

    Pincode-* tags are NOT re-synced here after an address write -- the hourly pincode sweep
    re-flags them (owner decision 2026-12-22)."""
    c = get_container()
    auth = await _resolve_order_for_thread(c, body.thread_id, order_name)
    if auth is None:
        _audit("order_details_update", "failure", resource=f"thread:{body.thread_id}")
        raise HTTPException(status_code=404, detail="order not found")
    res = _sanitize_path(f"order:{auth.order.name}")
    controls = await load_controls(c.config)
    try:
        outcome = await apply_order_details(c, auth, controls, body)
    except OrderEditRefused as exc:
        _audit("order_details_update", "refused", resource=res, detail=f"reason={exc.reason}")
        raise HTTPException(
            status_code=409, detail=REFUSAL_MESSAGES.get(exc.reason, "This order cannot be edited.")
        ) from exc
    except OrderEditInvalid as exc:
        _audit("order_details_update", "invalid", resource=res)
        raise HTTPException(status_code=422, detail={"field_errors": exc.field_errors}) from exc
    except SystemTagForbidden as exc:
        _audit("order_details_update", "forbidden", resource=res)
        raise HTTPException(
            status_code=422,
            detail={"error": "Bot-managed tags cannot be changed here.", "tags": exc.tags},
        ) from exc
    except TagEditInvalid as exc:
        _audit("order_details_update", "invalid", resource=res)
        raise HTTPException(status_code=422, detail={"error": exc.message}) from exc
    except OrderEditPartiallyApplied as exc:
        _audit(
            "order_details_update", "partial", resource=res, detail=f"applied={len(exc.applied)}"
        )
        response.status_code = 502
        return {
            "ok": False,
            "partial": True,
            "applied": exc.applied,
            "error": (
                "Only part of the change reached Shopify (applied: "
                + ", ".join(exc.applied)
                + f"; failed: {exc.failed}). Reload to see the current state."
            ),
        }
    except ShopifyThrottled:
        _audit("order_details_update", "throttled", resource=res)
        response.status_code = 503
        return {"ok": False, "error": "Shopify is busy right now. Please try again in a moment."}
    except ShopifyUserError as exc:
        # Field-level validation messages ("Zip is not valid") are meant for display -- safe.
        _audit("order_details_update", "shopify_error", resource=res)
        response.status_code = 502
        message = "; ".join(exc.messages)[:500] or "Shopify rejected the change."
        return {"ok": False, "error": message}
    except ShopifyGraphQLError as exc:
        # A TOP-LEVEL GraphQL error may carry internal detail -- never leak its text to the panel.
        # Log only the error codes (type/codes, no tokens) and show a generic message.
        logger.warning("order_details_update top-level graphql error codes=%s", exc.codes)
        _audit("order_details_update", "shopify_error", resource=res)
        response.status_code = 502
        return {"ok": False, "error": "Shopify rejected the change."}
    except ShopifyError:
        _audit("order_details_update", "shopify_error", resource=res)
        response.status_code = 502
        return {"ok": False, "error": "Could not reach Shopify. Nothing was changed."}
    fresh = outcome.order
    result: dict[str, object] = {
        "ok": True,
        "order_name": fresh.name,
        "shipping_address": shipping_address_dict(fresh),
        "tags": list(fresh.tags),
    }
    if outcome.confirmed:
        _audit("order_details_update", "success", resource=res)
    else:
        _audit("order_details_update", "saved_unconfirmed", resource=res)
        result["saved_unconfirmed"] = True
        result["note"] = (
            "Saved to Shopify, but the read-back failed. Reload to confirm the new values."
        )
    return result


@admin_router.get("/orders/{order_name}/exchange", dependencies=[Depends(require_admin)])
@limiter.limit("60/minute")
async def get_exchange_dialog(
    request: Request, order_name: str, thread_id: int = Query(..., ge=1, le=_MAX_THREAD_ID)
) -> dict[str, object]:
    """Dialog data for the manual "Start exchange" action (sub-project B).

    Read-only: one live Shopify order read (ownership-checked) + one ``get_product_variants`` per
    distinct product on the order, so it only runs when the admin opens the dialog. Returns the
    eligibility result in plain words, any existing exchange request for the order (so the panel can
    show it instead of offering a new one), and -- per live line -- the swap sizes with stock.
    Rate-limited 60/minute (same as the sibling order-details prefill). Not audited: like every
    other admin GET in this router, reads carry no audit line -- only mutations do."""
    c = get_container()
    auth = await _resolve_order_for_thread(c, thread_id, order_name)
    if auth is None:
        raise HTTPException(status_code=404, detail="order not found")
    try:
        return await build_exchange_dialog(c, auth, _now())
    except ExchangeStoreError as exc:
        raise HTTPException(status_code=503, detail="exchange store unavailable") from exc
    except ExchangeReturnCheckUnavailable as exc:
        # Reverse-rule check failed: FAIL CLOSED (do not show the form). This base handler also
        # catches the ExchangeReturnScopeDenied subclass (a missing read_returns scope) -- the
        # dialog GET makes no distinct audit, so scope-denied and other unavailable reasons share
        # this one 503 (the scope-loss health event is still recorded in the classifier).
        raise HTTPException(
            status_code=503, detail="Could not check for an open return. Please try again."
        ) from exc
    except ShopifyThrottled as exc:
        raise HTTPException(status_code=503, detail="Shopify is busy right now.") from exc
    except ShopifyError as exc:
        raise HTTPException(status_code=502, detail="Could not reach Shopify.") from exc


@admin_router.post("/orders/{order_name}/exchange", dependencies=[Depends(require_admin)])
@limiter.limit("30/minute")
async def create_exchange_start(
    request: Request, order_name: str, body: ExchangeStartRequest, response: Response
) -> dict[str, object]:
    """Create an exchange request from the order panel -- deterministic admin action, no LLM, and NO
    customer/WhatsApp message in v1 (owner decision): the record is created and nothing is sent.

    Re-fetches the order LIVE and ownership-checks it (single non-enumerable 404) before anything.
    The server re-enforces eligibility itself: a CANCELLED order is refused outright (409, no
    override), while any other ineligible reason (outside the 48-hour window / not delivered yet)
    needs an explicit ``override=true`` (409 + ``needs_override`` otherwise). The size is validated
    against the live variant list and stock is re-checked at click time (422 unknown size, 409 out
    of stock -- even with override). A duplicate is blocked and the existing request returned (409).
    Every branch is audited WITH the requested ``override`` flag; the item title/variant appears in
    the audit detail only (the record stores just order + size)."""
    c = get_container()
    auth = await _resolve_order_for_thread(c, body.thread_id, order_name)
    if auth is None:
        _audit(
            "exchange_start",
            "failure",
            resource=f"thread:{body.thread_id}",
            detail=f"override={'true' if body.override else 'false'}",
        )
        raise HTTPException(status_code=404, detail="order not found")
    res = _sanitize_path(f"order:{auth.order.name}")
    # The override the admin REQUESTED (every branch records it; the success branch instead records
    # whether an override was actually APPLIED, which differs only for an already-eligible order).
    ov = f"override={'true' if body.override else 'false'}"
    try:
        outcome = await start_exchange(c, auth, body, _now())
    except ExchangeStartDuplicate as exc:
        _audit("exchange_start", "duplicate", resource=res, detail=ov)
        response.status_code = 409
        return {
            "ok": False,
            "already_exchanged": exchange_dict(exc.existing),
            "error": "An exchange request already exists for this order.",
        }
    except ExchangeCancelled as exc:
        # Cancelled orders are a HARD block -- no override box, no needs_override flag.
        _audit("exchange_start", "cancelled", resource=res, detail=ov)
        response.status_code = 409
        return {"ok": False, "error": exc.reason}
    except ExchangeBlockedByOpenReturn:
        # Reverse rule (sub-project C): an order with an OPEN return cannot also be exchanged.
        _audit("exchange_start", "blocked_by_return", resource=res, detail=ov)
        response.status_code = 409
        return {
            "ok": False,
            "error": (
                "This order has an open return. Resolve the return before starting an exchange."
            ),
        }
    except ExchangeReturnScopeDenied:
        # Reverse-rule read denied for a missing read_returns scope: FAIL CLOSED (refuse,
        # retryable), with a DISTINCT audit outcome so the scope loss is visible in the admin log.
        # The durable health event was recorded in start_exchange's classifier. Caught before the
        # base ExchangeReturnCheckUnavailable handler (it is a subclass).
        _audit("exchange_start", "return_scope_denied", resource=res, detail=ov)
        response.status_code = 503
        return {
            "ok": False,
            "error": "Could not check for an open return. Please try again in a moment.",
        }
    except ExchangeReturnCheckUnavailable:
        # Reverse-rule check failed for a non-scope reason: FAIL CLOSED (refuse, retryable).
        _audit("exchange_start", "return_check_failed", resource=res, detail=ov)
        response.status_code = 503
        return {
            "ok": False,
            "error": "Could not check for an open return. Please try again in a moment.",
        }
    except ExchangeNotEligible as exc:
        _audit("exchange_start", "ineligible", resource=res, detail=ov)
        response.status_code = 409
        return {"ok": False, "needs_override": True, "error": exc.reason}
    except ExchangeSizeUnavailable:
        _audit("exchange_start", "out_of_stock", resource=res, detail=ov)
        response.status_code = 409
        return {"ok": False, "error": "That size is out of stock. Choose an in-stock size."}
    except ExchangeStartInvalid as exc:
        _audit("exchange_start", "invalid", resource=res, detail=ov)
        raise HTTPException(status_code=422, detail={"error": exc.message}) from exc
    except ExchangeStoreError:
        _audit("exchange_start", "store_error", resource=res, detail=ov)
        response.status_code = 502
        return {
            "ok": False,
            "error": "Could not save the exchange request. Nothing was created.",
        }
    except ShopifyThrottled:
        _audit("exchange_start", "throttled", resource=res, detail=ov)
        response.status_code = 503
        return {"ok": False, "error": "Shopify is busy right now. Please try again in a moment."}
    except ShopifyError:
        _audit("exchange_start", "shopify_error", resource=res, detail=ov)
        response.status_code = 502
        return {"ok": False, "error": "Could not reach Shopify. Nothing was created."}
    # Success. The item identity is non-PII product data, but sanitize it anyway (a Shopify-sourced
    # title must never inject a newline/forged line into the single audit record), and mark whether
    # the eligibility window was overridden.
    detail = _sanitize_path(
        f"override={'true' if outcome.override_used else 'false'} "
        f"item={outcome.item_title} variant={outcome.item_variant_title or ''}"
    )
    _audit("exchange_start", "success", resource=res, detail=detail)
    return {
        "ok": True,
        "override_used": outcome.override_used,
        "exchange": exchange_dict(outcome.exchange),
    }


@admin_router.get("/orders/{order_name}/return", dependencies=[Depends(require_admin)])
@limiter.limit("60/minute")
async def get_return_dialog(
    request: Request, order_name: str, thread_id: int = Query(..., ge=1, le=_MAX_THREAD_ID)
) -> dict[str, object]:
    """Dialog data for the manual "Start return" action (sub-project C).

    Read-only: one live Shopify order read (ownership-checked) + one returns read (only for a
    delivered order, which is the only case a return can be recorded). Returns the eligibility
    result in plain words, any existing exchange or open return (so the panel refuses instead of
    offering a return), the still-returnable lines with their remaining returnable quantity, and the
    reason list. Rate-limited 60/minute (same as the sibling order-details prefill). Not audited:
    like every other admin GET in this router, reads carry no audit line -- only mutations do.

    Gated by the server-side ``return_button`` switch (security M2, default OFF): while off this
    refuses with 409 BEFORE any Shopify call, so the feature cannot be driven even by a crafted
    request. Only the manual-return feature is gated; the exchange / size-change open-return guards
    are untouched (they only read returns)."""
    c = get_container()
    if not await _return_button_enabled(c):
        raise HTTPException(
            status_code=409, detail={"error": "return button disabled", "enabled": False}
        )
    auth = await _resolve_order_for_thread(c, thread_id, order_name)
    if auth is None:
        raise HTTPException(status_code=404, detail="order not found")
    try:
        dialog = await build_return_dialog(c, auth)
        dialog["enabled"] = True
        return dialog
    except ReturnStoreError as exc:
        # Same status + message style as the POST's ReturnStoreError branch (502), so the two
        # endpoints report an exchange-store read failure identically.
        raise HTTPException(
            status_code=502, detail="Could not read the order's exchange state."
        ) from exc
    except ShopifyThrottled as exc:
        raise HTTPException(status_code=503, detail="Shopify is busy right now.") from exc
    except ShopifyError as exc:
        raise HTTPException(status_code=502, detail="Could not reach Shopify.") from exc


@admin_router.post("/orders/{order_name}/return", dependencies=[Depends(require_admin)])
@limiter.limit("30/minute")
async def create_return_start(
    request: Request, order_name: str, body: ReturnStartRequest, response: Response
) -> dict[str, object]:
    """Record a Shopify return from the order panel -- an audited admin override of the store's
    no-returns-after-delivery policy. Deterministic admin action, no LLM, and NO refund / restock /
    customer WhatsApp message anywhere (owner decision): the return is recorded and nothing is sent.

    Re-fetches the order LIVE and ownership-checks it (single non-enumerable 404) before anything.
    Four hard refusals (409, none overridable): not delivered, cancelled, an exchange already exists
    for the order (shown), or an OPEN Shopify return already exists (shown). Each requested line is
    re-validated against the LIVE returnable set: a foreign/non-returnable line or a quantity above
    the remaining returnable amount is a 422; the return commits only after Shopify confirms. EVERY
    branch is audited with ``override=policy`` (this is a policy override by definition).

    Gated by the server-side ``return_button`` switch (security M2, default OFF): while off this
    refuses with an audited 409 BEFORE resolving the order, so NO Shopify call is made and nothing
    can be created. Only the manual-return feature is gated."""
    c = get_container()
    if not await _return_button_enabled(c):
        _audit(
            "return_start",
            "disabled",
            resource=_sanitize_path(f"order:{order_name}"),
            detail="override=policy",
        )
        response.status_code = 409
        return {"ok": False, "error": "return button disabled", "enabled": False}
    auth = await _resolve_order_for_thread(c, body.thread_id, order_name)
    if auth is None:
        _audit(
            "return_start", "failure", resource=f"thread:{body.thread_id}", detail="override=policy"
        )
        raise HTTPException(status_code=404, detail="order not found")
    res = _sanitize_path(f"order:{auth.order.name}")
    ov = "override=policy"
    try:
        outcome = await start_return(c, auth, body)
    except ReturnCancelled as exc:
        _audit("return_start", "cancelled", resource=res, detail=ov)
        response.status_code = 409
        return {"ok": False, "error": exc.reason}
    except ReturnNotDelivered as exc:
        _audit("return_start", "not_delivered", resource=res, detail=ov)
        response.status_code = 409
        return {"ok": False, "error": exc.reason}
    except ReturnExchangeExists as exc:
        _audit("return_start", "exchange_exists", resource=res, detail=ov)
        response.status_code = 409
        return {
            "ok": False,
            "already_exchanged": exchange_summary(exc.existing),
            "error": (
                "An exchange request already exists for this order. "
                "A return and an exchange cannot both be recorded."
            ),
        }
    except ReturnAlreadyOpen as exc:
        _audit("return_start", "already_open", resource=res, detail=ov)
        response.status_code = 409
        return {
            "ok": False,
            "open_return": return_dict(exc.existing),
            "error": "This order already has an open return.",
        }
    except ReturnStartInvalid as exc:
        _audit("return_start", "invalid", resource=res, detail=ov)
        raise HTTPException(status_code=422, detail={"error": exc.message}) from exc
    except ReturnStoreError:
        _audit("return_start", "store_error", resource=res, detail=ov)
        response.status_code = 502
        return {
            "ok": False,
            "error": "Could not read the order's exchange state. Nothing was created.",
        }
    except ReturnReasonUnavailable:
        # A return reason could not be resolved to a live ReturnReasonDefinition id (missing/deleted
        # handle). Fail closed: returnCreate was NEVER sent, so nothing was created. The handles are
        # internal -- never leaked; show a generic, actionable message and audit the override.
        _audit("return_start", "reason_unresolved", resource=res, detail=ov)
        response.status_code = 502
        return {
            "ok": False,
            "error": (
                "Could not determine the return reason in Shopify. Nothing was created. "
                "Please try again, or check the store's return reasons."
            ),
        }
    except ShopifyThrottled:
        _audit("return_start", "throttled", resource=res, detail=ov)
        response.status_code = 503
        return {"ok": False, "error": "Shopify is busy right now. Please try again in a moment."}
    except ShopifyUserError as exc:
        # Field-level validation messages are meant for display -- safe.
        _audit("return_start", "shopify_error", resource=res, detail=ov)
        response.status_code = 502
        message = "; ".join(exc.messages)[:500] or "Shopify rejected the change."
        return {"ok": False, "error": message}
    except ShopifyGraphQLError as exc:
        # A TOP-LEVEL GraphQL error may carry internal detail (incl. a missing-scope ACCESS_DENIED)
        # -- never leak its text; log only the codes and show a generic message.
        logger.warning("return_start top-level graphql error codes=%s", exc.codes)
        _audit("return_start", "shopify_error", resource=res, detail=ov)
        response.status_code = 502
        return {"ok": False, "error": "Shopify rejected the change."}
    except ShopifyError:
        # Catch-all = a TRANSPORT/outage error (ShopifyUnavailable and friends), distinct from the
        # GraphQL/userError branches above where Shopify answered and definitely rejected the write.
        # The mutation (returnCreate) may already have reached Shopify, so the outcome is UNKNOWN --
        # never claim "Nothing was created". Audit it as shopify_unconfirmed, and tell the admin to
        # verify in Shopify admin before retrying (security L3).
        _audit("return_start", "shopify_unconfirmed", resource=res, detail=ov)
        response.status_code = 502
        return {
            "ok": False,
            "error": (
                "Could not confirm with Shopify. Check the order in Shopify admin before retrying."
            ),
        }
    detail = _sanitize_path(
        f"override=policy return={outcome.return_info.gid} items={len(outcome.items)}"
    )
    _audit("return_start", "success", resource=res, detail=detail)
    result: dict[str, object] = {"ok": True, "return": return_dict(outcome.return_info)}
    if not outcome.confirmed:
        result["saved_unconfirmed"] = True
        result["note"] = _SAVED_UNCONFIRMED_NOTE
    return result


def _shopify_action_error(
    action: str, res: str, exc: ShopifyError, response: Response
) -> dict[str, object]:
    """Map a Shopify failure from an admin Order-action write to a {"ok": false, ...} body + status.

    Shared by the Dispatch / Cancel / Mark-as-paid endpoints: a field-level ``userErrors`` message
    is safe to show; a throttle is a distinct 503; a top-level GraphQL error may carry internal
    detail, so only its codes are logged and the panel gets a generic message. Audited per call."""
    if isinstance(exc, ShopifyThrottled):
        _audit(action, "throttled", resource=res)
        response.status_code = 503
        return {"ok": False, "error": "Shopify is busy right now. Please try again in a moment."}
    if isinstance(exc, ShopifyUserError):
        _audit(action, "shopify_error", resource=res)
        response.status_code = 502
        message = "; ".join(exc.messages)[:500] or "Shopify rejected the change."
        return {"ok": False, "error": message}
    if isinstance(exc, ShopifyGraphQLError):
        logger.warning("%s top-level graphql error codes=%s", action, exc.codes)
        _audit(action, "shopify_error", resource=res)
        response.status_code = 502
        return {"ok": False, "error": "Shopify rejected the change."}
    _audit(action, "shopify_error", resource=res)
    response.status_code = 502
    return {"ok": False, "error": "Could not reach Shopify. Please try again."}


_SAVED_UNCONFIRMED_NOTE = (
    "Saved to Shopify, but the read-back failed. Reload to confirm the new values."
)


@admin_router.post("/orders/{order_name}/dispatch", dependencies=[Depends(require_admin)])
@limiter.limit("30/minute")
async def dispatch_order(
    request: Request, order_name: str, body: DispatchRequest, response: Response
) -> dict[str, object]:
    """Create (or update the tracking of) the order's Shopify fulfillment, never notifying the
    customer. Re-fetches the order LIVE and ownership-checks it (single non-enumerable 404) before
    any mutation; refuses a cancelled order or one with nothing left to dispatch (409). Shows
    success only after Shopify confirms; a committed write whose mirror read-back failed returns
    ``saved_unconfirmed``."""
    c = get_container()
    auth = await _resolve_order_for_thread(c, body.thread_id, order_name)
    if auth is None:
        _audit("order_dispatch", "failure", resource=f"thread:{body.thread_id}")
        raise HTTPException(status_code=404, detail="order not found")
    res = _sanitize_path(f"order:{auth.order.name}")
    try:
        outcome = await apply_dispatch(c, auth, body)
    except DispatchRefused as exc:
        _audit("order_dispatch", "refused", resource=res, detail=f"reason={exc.reason}")
        raise HTTPException(
            status_code=409,
            detail=DISPATCH_REFUSAL_MESSAGES.get(exc.reason, "This order cannot be dispatched."),
        ) from exc
    except ShopifyError as exc:
        return _shopify_action_error("order_dispatch", res, exc, response)
    result: dict[str, object] = {"ok": True, "action": outcome.action}
    if outcome.confirmed:
        _audit("order_dispatch", "success", resource=res, detail=f"action={outcome.action}")
    else:
        _audit("order_dispatch", "saved_unconfirmed", resource=res)
        result["saved_unconfirmed"] = True
        result["note"] = _SAVED_UNCONFIRMED_NOTE
    return result


@admin_router.post("/orders/{order_name}/cancel", dependencies=[Depends(require_admin)])
@limiter.limit("30/minute")
async def cancel_order_action(
    request: Request, order_name: str, body: CancelRequest, response: Response
) -> dict[str, object]:
    """Cancel the order (notifyCustomer pinned false) and record a customer-facing cancellation
    reason (in our order_actions store for the bot to relay, plus a human-readable note copy).
    Re-fetches the order LIVE and ownership-checks it (single non-enumerable 404); refuses an
    already-cancelled order (409) and a cancel already in progress (409, fix F). ``refund`` is
    honoured only for a paid order. Shows success only after Shopify confirms.

    Unlike the customer-facing cancel flow, an admin cancel of an ALREADY-DISPATCHED order is
    intentionally allowed (an admin may need to cancel a shipped order) -- NOT refused here."""
    c = get_container()
    auth = await _resolve_order_for_thread(c, body.thread_id, order_name)
    if auth is None:
        _audit("order_cancel", "failure", resource=f"thread:{body.thread_id}")
        raise HTTPException(status_code=404, detail="order not found")
    res = _sanitize_path(f"order:{auth.order.name}")
    try:
        outcome = await apply_cancel(c, auth, body)
    except CancelAlreadyCancelled as exc:
        _audit("order_cancel", "refused", resource=res, detail="reason=already_cancelled")
        raise HTTPException(status_code=409, detail="This order is already cancelled.") from exc
    except CancelAlreadyPending as exc:
        _audit("order_cancel", "refused", resource=res, detail="reason=cancel_pending")
        raise HTTPException(status_code=409, detail=exc.hint) from exc
    except ShopifyError as exc:
        return _shopify_action_error("order_cancel", res, exc, response)
    refund_flag = "true" if outcome.refund_applied else "false"
    detail = f"category={body.reason_category} refund={refund_flag}"
    result: dict[str, object] = {
        "ok": True,
        "refund_applied": outcome.refund_applied,
        "reason_stored": outcome.reason_stored,
    }
    if outcome.confirmed:
        _audit("order_cancel", "success", resource=res, detail=detail)
    else:
        _audit("order_cancel", "saved_unconfirmed", resource=res, detail=detail)
        result["saved_unconfirmed"] = True
        result["note"] = _SAVED_UNCONFIRMED_NOTE
    if not outcome.reason_stored:
        # The cancel committed, but recording the customer-facing reason (our authoritative
        # order_actions provenance row, which the bot reads back -- NOT the Shopify note) failed, so
        # the bot cannot relay the admin's exact wording and will give a general reason instead.
        # Combine with any saved_unconfirmed note already set above rather than clobbering it.
        reason_note = (
            "The customer-facing reason could not be recorded, so the bot will give a "
            "general reason if asked."
        )
        existing = result.get("note")
        result["note"] = f"{existing} {reason_note}" if isinstance(existing, str) else reason_note
    return result


@admin_router.post("/orders/{order_name}/mark-paid", dependencies=[Depends(require_admin)])
@limiter.limit("30/minute")
async def mark_order_paid_action(
    request: Request, order_name: str, body: MarkPaidRequest, response: Response
) -> dict[str, object]:
    """Mark a COD / payment-pending order as paid (IRREVERSIBLE). Re-fetches the order LIVE and
    ownership-checks it (single non-enumerable 404); refuses a cancelled or already-settled order
    (409). Shows success only after Shopify confirms."""
    c = get_container()
    auth = await _resolve_order_for_thread(c, body.thread_id, order_name)
    if auth is None:
        _audit("order_mark_paid", "failure", resource=f"thread:{body.thread_id}")
        raise HTTPException(status_code=404, detail="order not found")
    res = _sanitize_path(f"order:{auth.order.name}")
    try:
        outcome = await apply_mark_paid(c, auth)
    except MarkPaidRefused as exc:
        _audit("order_mark_paid", "refused", resource=res, detail=f"reason={exc.reason}")
        raise HTTPException(
            status_code=409,
            detail=MARK_PAID_REFUSAL_MESSAGES.get(
                exc.reason, "This order cannot be marked as paid."
            ),
        ) from exc
    except ShopifyError as exc:
        return _shopify_action_error("order_mark_paid", res, exc, response)
    result: dict[str, object] = {"ok": True}
    if outcome.confirmed:
        _audit("order_mark_paid", "success", resource=res)
    else:
        _audit("order_mark_paid", "saved_unconfirmed", resource=res)
        result["saved_unconfirmed"] = True
        result["note"] = _SAVED_UNCONFIRMED_NOTE
    return result


@admin_router.get("/products/search", dependencies=[Depends(require_admin)])
@limiter.limit("60/minute")
async def search_products_for_add(
    request: Request, q: str = Query(..., max_length=200)
) -> dict[str, object]:
    """Catalog search for the Order Items "Add product" picker -- active products with their
    sellable variants inline. Read-only, admin-only; no order/thread context (the catalog is not
    customer-specific), so no ownership check. Rate-limited 60/minute like the sibling reads. Not
    audited (a read). A blank/unsearchable query returns an empty list, never an error."""
    c = get_container()
    try:
        return await build_product_search(c, q)
    except ShopifyThrottled as exc:
        raise HTTPException(status_code=503, detail="Shopify is busy right now.") from exc
    except ShopifyError as exc:
        raise HTTPException(status_code=502, detail="Could not reach Shopify.") from exc


@admin_router.get("/orders/{order_name}/items", dependencies=[Depends(require_admin)])
@limiter.limit("60/minute")
async def get_order_items(
    request: Request, order_name: str, thread_id: int = Query(..., ge=1, le=_MAX_THREAD_ID)
) -> dict[str, object]:
    """Dialog data for the editable Order Items panel (NEW feature).

    Read-only: one live Shopify order read (ownership-checked) + one ``get_product_variants`` per
    distinct product on the order, so it only runs when the admin opens the dialog. Returns each
    live line with its product's variants (for the swap picker), the live total (pre-fill for the
    "New total" field), and whether the order is still editable. Rate-limited 60/minute (same as the
    sibling order-details / exchange reads). Not audited: like every other admin GET, reads carry no
    audit line -- only mutations do."""
    c = get_container()
    auth = await _resolve_order_for_thread(c, thread_id, order_name)
    if auth is None:
        raise HTTPException(status_code=404, detail="order not found")
    try:
        return await build_order_items_dialog(c, auth)
    except ShopifyThrottled as exc:
        raise HTTPException(status_code=503, detail="Shopify is busy right now.") from exc
    except ShopifyError as exc:
        raise HTTPException(status_code=502, detail="Could not reach Shopify.") from exc


@admin_router.post("/orders/{order_name}/items", dependencies=[Depends(require_admin)])
@limiter.limit("30/minute")
async def update_order_items(
    request: Request, order_name: str, body: OrderItemsEditRequest, response: Response
) -> dict[str, object]:
    """Apply the admin's product + amount edits to Shopify as ONE atomic order edit, then refresh
    the local mirror. Deterministic admin action -- no LLM, no customer message (the commit always
    runs with ``notifyCustomer: false``). Re-fetches the order LIVE and ownership-checks it before
    anything; refuses a cancelled/dispatched order (409); validates lines, variants, quantities and
    the target amount (422). A true no-op returns ``{"ok": true}`` with no Shopify call.

    Outcome reporting: Shopify's order-editing model stages every change and applies them only on
    commit, so this edit is all-or-nothing -- there is no partial state. A commit success with a
    failed read-back returns 200 ``{"ok": true, "saved_unconfirmed": true}`` (the edit stands;
    reload). Any Shopify failure (nothing committed) returns 502 ``{"ok": false, ...}`` -- a
    field-level ``userErrors`` message is safe to show; a top-level GraphQL error is never leaked; a
    throttle is a distinct 503."""
    c = get_container()
    auth = await _resolve_order_for_thread(c, body.thread_id, order_name)
    if auth is None:
        _audit("order_items_update", "failure", resource=f"thread:{body.thread_id}")
        raise HTTPException(status_code=404, detail="order not found")
    res = _sanitize_path(f"order:{auth.order.name}")
    detail = (
        f"line_edits={len(body.line_edits)} additions={len(body.additions)} "
        f"target={'yes' if body.target_total else 'no'}"
    )
    try:
        outcome = await apply_order_items_edit(c, auth, body)
    except OrderItemsEditRefused as exc:
        _audit("order_items_update", "refused", resource=res, detail=f"reason={exc.reason}")
        raise HTTPException(
            status_code=409,
            detail=ITEMS_REFUSAL_MESSAGES.get(exc.reason, "This order cannot be edited."),
        ) from exc
    except OrderItemsEditStale as exc:
        # The dialog's view is stale / the payload was replayed: force a reload (409), nothing done.
        _audit("order_items_update", "stale", resource=res, detail=detail)
        raise HTTPException(status_code=409, detail={"error": exc.message}) from exc
    except OrderItemsEditInvalid as exc:
        _audit("order_items_update", "invalid", resource=res, detail=detail)
        raise HTTPException(status_code=422, detail={"error": exc.message}) from exc
    except ShopifyThrottled:
        _audit("order_items_update", "throttled", resource=res, detail=detail)
        response.status_code = 503
        return {"ok": False, "error": "Shopify is busy right now. Please try again in a moment."}
    except ShopifyUserError as exc:
        # Field-level validation messages are meant for display -- safe to pass through.
        _audit("order_items_update", "shopify_error", resource=res, detail=detail)
        response.status_code = 502
        message = "; ".join(exc.messages)[:500] or "Shopify rejected the change."
        return {"ok": False, "error": message}
    except ShopifyGraphQLError as exc:
        # A TOP-LEVEL GraphQL error may carry internal detail -- never leak its text to the panel.
        logger.warning("order_items_update top-level graphql error codes=%s", exc.codes)
        _audit("order_items_update", "shopify_error", resource=res, detail=detail)
        response.status_code = 502
        return {"ok": False, "error": "Shopify rejected the change. Nothing was changed."}
    except (SizeEditError, ShopifyError):
        # A self-check (missing/ambiguous line, no line to discount) or any other Shopify failure --
        # nothing was committed (the atomic session is abandoned before commit). Generic message.
        _audit("order_items_update", "shopify_error", resource=res, detail=detail)
        response.status_code = 502
        return {"ok": False, "error": "Could not apply the edit. Nothing was changed."}
    fresh = outcome.order
    result: dict[str, object] = {
        "ok": True,
        "order_name": fresh.name,
        "changed": outcome.changed,
        "old_total": outcome.old_total.amount if outcome.old_total else None,
        "new_total": outcome.new_total.amount if outcome.new_total else None,
        "total_currency": fresh.total.currency if fresh.total else None,
    }
    if outcome.confirmed:
        _audit("order_items_update", "success", resource=res, detail=detail)
    else:
        _audit("order_items_update", "saved_unconfirmed", resource=res, detail=detail)
        result["saved_unconfirmed"] = True
        result["note"] = "Saved to Shopify, but the read-back failed. Reload to confirm."
    return result


@admin_router.post("/conversations/{thread_id}/messages", dependencies=[Depends(require_admin)])
@limiter.limit("30/minute")
async def send_manual_reply(
    request: Request, thread_id: int, body: ManualReplyRequest, response: Response
) -> dict[str, object]:
    """Send a free-text WhatsApp message typed by the admin, mirroring core/conversation.py's
    AI-reply send path so the same delivery-status tick marks and auto-retry machinery apply
    for free (both key off a wamid on a `messages` row, regardless of how the row was created).

    Deliberately bypasses send_decision/send_mode/allowlist_phones -- a manual, targeted admin
    reply is not what the kill switch exists to stop (design decision, see
    docs/superpowers/specs/2026-08-18-admin-manual-reply-design.md). Persisted with
    role="assistant" (so it stays in the AI's memory window and stays eligible for
    delivery_retry.py's role='assistant' filter) and sender="admin" (display-only marker, never
    read by memory/retry logic).

    Send-failure paths return {"ok": false, "error": ...} with a non-2xx status set directly on
    the response object (rather than raising HTTPException) -- the admin UI reads a uniform
    {"ok": bool, ...} body for this endpoint regardless of outcome, unlike the rest of this
    router's error responses.
    """
    c = get_container()
    user_id = await c.conversations.get_user_id(thread_id)
    if user_id is None:
        _audit("admin_manual_reply", "failure", resource=f"thread:{thread_id}")
        raise HTTPException(status_code=404, detail="thread not found")
    text = body.text.strip()
    if not text:
        _audit("admin_manual_reply", "failure", resource=f"thread:{thread_id}")
        raise HTTPException(status_code=400, detail="text must not be empty")

    message_id = await c.conversations.append_message(thread_id, "assistant", text, sender="admin")

    wa_cfg = await load_whatsapp_config(c.config)
    if wa_cfg is None:
        # The row was persisted before this guard; mark it failed so the UI shows the red "!"
        # tick (not a misleading grey "sent" tick) and delivery_retry never treats it as sent.
        await c.conversations.set_message_delivery_status(message_id, "failed")
        _audit("admin_manual_reply", "failure", resource=f"thread:{thread_id}")
        raise HTTPException(status_code=503, detail="whatsapp not configured")

    try:
        result: SendResult = await send_text(c.http, wa_cfg, user_id, text)
    except WhatsAppSendError:
        # Do NOT pause the AI on a failed send: unlike the customer-initiated handoff path, a
        # misconfigured/failing send would otherwise silently mute the AI for 24h with no reply
        # and no owner alert. Mark the row failed (no wamid ever arrived) so it shows the red "!".
        await c.conversations.set_message_delivery_status(message_id, "failed")
        _audit("admin_manual_reply", "failure", resource=f"thread:{thread_id}")
        response.status_code = 502
        return {"ok": False, "error": "failed to send message"}

    if not result.ok:
        await c.conversations.set_message_delivery_status(message_id, "failed")
        _audit("admin_manual_reply", "failure", resource=f"thread:{thread_id}")
        response.status_code = 502
        return {"ok": False, "error": result.error or "send failed"}

    # Stamp the support case only on a genuinely successful send.
    try:
        await c.cases.record_human_reply(thread_id, user_id, datetime.now(UTC))
    except Exception as exc:
        # Case tracking unavailable (e.g. migration not applied): keep the legacy behaviour so the
        # AI never talks over a human who has taken the chat.
        logger.warning("case stamp failed for thread %s: type=%s", thread_id, type(exc).__name__)
        await c.conversations.pause_until(thread_id, datetime.now(UTC) + HANDOFF_PAUSE_WINDOW)

    if result.wamid:
        try:
            await c.conversations.set_message_wamid(message_id, result.wamid)
        except Exception:
            logger.exception("failed to record wamid for manual admin reply")

    _audit("admin_manual_reply", "success", resource=f"thread:{thread_id}")
    # The human has handled whatever the customer was waiting on: clear their unanswered rows so
    # the AI never answers them (or folds them into a prompt) once the pause ends. Runs LAST and
    # guarded: the message already went out, so a store error here must not turn the response
    # into a 500 (inviting a duplicate resend) or skip the wamid / audit above.
    try:
        leftovers = await c.conversations.unanswered_user_messages(thread_id)
        await c.conversations.mark_answered([m.id for m in leftovers if m.id is not None])
    except Exception as exc:
        logger.warning("admin reply leftover clear failed: type=%s", type(exc).__name__)
        await record_event(c, KIND_TURN_FALLBACK, "admin_leftover_clear_failed")
    return {"ok": True, "wamid": result.wamid}


# Admin-edited text is placed in a WhatsApp template body param: Meta rejects a param carrying a
# control/format character (NUL, bidi overrides, zero-width), and such characters are also a
# spoofing/log-injection vector. Strip every C* category -- control (Cc), format (Cf), lone
# surrogate (Cs, e.g. a JSON \ud800 that must never reach the JSON-encoder/Meta) and private-use
# (Co) -- EXCEPT ZWNJ (U+200C) and ZWJ (U+200D): Hindi/Gujarati conjunct and half-forms, and emoji
# ZWJ sequences, depend on those two. This still removes bidi overrides/isolates (U+202A-202E,
# U+2066-2069), zero-width space (U+200B), BOM/ZWNBSP (U+FEFF), the invisible word/math joiners
# (U+2060-2064), soft hyphen (U+00AD) and NUL. Whitespace is collapsed (so a pasted multi-line value
# never reaches the param with raw newlines/tabs); the blank->placeholder step is build_payload's.
_STRIP_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Co"})
_KEEP_FORMAT_CHARS = frozenset({"\u200c", "\u200d"})  # ZWNJ, ZWJ -- Indic conjuncts / emoji


def _sanitize_edit(value: str) -> str:
    collapsed = " ".join(value.split())
    return "".join(
        ch
        for ch in collapsed
        if ch in _KEEP_FORMAT_CHARS or unicodedata.category(ch) not in _STRIP_CATEGORIES
    )


async def _cod_still_offerable(c: Container, phone_e164: str, order_gid: str) -> bool:
    """True only while the order is still awaiting an answer (pending/template_sent) -- the same
    gate the Hindi-replay path uses for v2_cod. Fails CLOSED: a lookup error means do NOT offer the
    Confirm-button template (a stale Confirm button must never go out), degrading safely. Used by
    the single-order POST path; the GET list uses _awaits_answer_in against prefetched mappings."""
    try:
        return await _order_awaits_answer(c, phone_e164, order_gid)
    except Exception as exc:
        logger.warning("admin v2_cod awaits-answer check failed: type=%s", type(exc).__name__)
        return False


def _awaits_answer_in(mappings: list[MappingView], order_gid: str) -> bool:
    """awaits-answer check against an ALREADY-FETCHED mapping list, so the GET template list fetches
    the phone's mappings ONCE per request instead of once per eligible COD order. Mirrors
    outbox_drain._order_awaits_answer; order not found -> False (fail closed)."""
    for mapping in mappings:
        if mapping.order_gid == order_gid:
            return mapping.status in _AWAITING_ANSWER_STATUSES
    return False


@admin_router.get("/conversations/{thread_id}/templates", dependencies=[Depends(require_admin)])
@limiter.limit("60/minute")
async def list_templates(request: Request, thread_id: int) -> dict[str, object]:
    """List every order for this thread's customer with each applicable v2 template's editable
    fields pre-filled from that order, in the customer's saved language -- purely a read, no send.

    The eight v2 templates REPLACE the four v1 ones (owner decision 2026-12-20). Each template's
    state filter (V2TemplateDef.applies) trims it to orders it makes sense for -- support noise,
    not a mutation-safety gate; core/order_actions.py re-validates every button tap independently.
    """
    c = get_container()
    user_id = await c.conversations.get_user_id(thread_id)
    if user_id is None:
        raise HTTPException(status_code=404, detail="thread not found")
    # The v2 manual send uses the customer's SAVED language, the same rule the automatic sends use
    # (owner decision 2026-12-20); prefill the editable fields in that language so the admin sees
    # exactly what will be sent.
    lang = await _customer_language_or_en(c, user_id)
    # Mirror read pulls Task-4's fulfillment columns; pre-migration asyncpg raises
    # UndefinedColumnError. Degrade to "no orders" so the template list renders empty, never 500s.
    try:
        orders = await c.ingest.find_mirrored_orders_by_phone(user_id)
    except Exception as exc:
        logger.warning("admin mirror lookup degraded (template list): type=%s", type(exc).__name__)
        orders = []
    # Fetch the phone's recent mappings ONCE for the whole request: v2_cod's awaits-answer gate is
    # evaluated per eligible COD order, and a per-order lookup would be O(orders) DB round-trips. A
    # lookup failure yields an empty list, so every v2_cod fails CLOSED (not offered) -- the same
    # safe degrade _cod_still_offerable gives for the single-order POST path.
    try:
        mappings = await c.ingest.find_mappings_by_phone(user_id, limit=50)
    except Exception as exc:
        logger.warning("admin mappings lookup degraded (templates): type=%s", type(exc).__name__)
        mappings = []
    order_payloads: list[dict[str, object]] = []
    for order in orders:
        templates: list[dict[str, object]] = []
        for key, tmpl in V2_TEMPLATE_CATALOG.items():
            if not tmpl.applies(order):
                continue
            # v2_cod additionally requires the order to still be awaiting an answer (its Confirm
            # button is meaningless once confirmed/cancelled) -- a check on top of applies, against
            # the once-per-request mapping list.
            if key == V2_COD and not _awaits_answer_in(mappings, order.gid):
                continue
            try:
                params_en, params_hi = tmpl.build_params(order)
            except _V2_BUILD_ERRORS as exc:
                # Corrupt order data (e.g. an out-of-range amount): omit this one template rather
                # than 500 the whole list. The others still render.
                logger.warning(
                    "admin template defaults not built: key=%s type=%s", key, type(exc).__name__
                )
                continue
            values = params_hi if lang == "hi" else params_en
            templates.append(
                {
                    "key": key,
                    "label": tmpl.label,
                    "has_buttons": tmpl.has_confirm_button,
                    "fields": [
                        {
                            "key": f.key,
                            "label": f.label,
                            "value": values.get(f.key, ""),
                            "read_only": f.read_only,
                        }
                        for f in tmpl.fields
                    ],
                }
            )
        order_payloads.append({"order_name": order.name, "templates": templates})
    return {"orders": order_payloads}


@admin_router.post("/conversations/{thread_id}/templates", dependencies=[Depends(require_admin)])
@limiter.limit("30/minute")
async def send_admin_template(
    request: Request, thread_id: int, body: TemplateSendRequest, response: Response
) -> dict[str, object]:
    """Resend one of the store's eight v2 templates for a specific order, with admin-editable text
    values, via the SAME enqueue_outbound + send_inline_outbound pipeline every automatic template
    send already uses -- so it respects send_decision/send_mode/allowlist_phones exactly like those,
    UNLIKE send_manual_reply's free text (which deliberately bypasses the kill switch; a template
    resend does not, since it's the same category of message as every other automatic send).

    The payload is built through the shared v2 builders (v2_fulfillment_payload -> build_payload)
    in the customer's SAVED language. Everything NON-text is server-built from the resolved order,
    not the request body: the header image, the tracking/AWB URL-button suffix, the Confirm button
    payload (the order's gid), and the order identity. `body` carries only the order_name and the
    editable text values, so no request can target a button/URL/image at an order it didn't already
    have visibility into via this same thread.
    """
    c = get_container()
    user_id = await c.conversations.get_user_id(thread_id)
    if user_id is None:
        _audit("admin_template_resend", "failure", resource=f"thread:{thread_id}")
        raise HTTPException(status_code=404, detail="thread not found")

    tmpl = V2_TEMPLATE_CATALOG.get(body.template)
    if tmpl is None:
        _audit("admin_template_resend", "failure", resource=f"thread:{thread_id}")
        raise HTTPException(status_code=400, detail="unknown template")

    # Mirror read pulls Task-4's fulfillment columns; pre-migration asyncpg raises
    # UndefinedColumnError. Unlike the display-only list read, this read GATES a send (incl.
    # v2_cod's live Confirm button) -- degrading to `[]` would 404 "order not found" for a
    # merely-unreadable store and write a misleading audit row. A read gating a mutation propagates
    # as a clean 503 (distinct from 404 not-found), matching update_exchange's precedent and
    # error_learnings.md 2026-08-21 ("degrade a READ, propagate a WRITE"). The store sits behind the
    # IngestStore Protocol -- the failure is caught as Exception.
    try:
        orders = await c.ingest.find_mirrored_orders_by_phone(user_id)
    except Exception as exc:
        logger.warning("admin mirror lookup failed (template resend): type=%s", type(exc).__name__)
        _audit("admin_template_resend", "failure", resource=f"thread:{thread_id}")
        raise HTTPException(status_code=503, detail="order store unavailable") from exc
    order = next((o for o in orders if o.name == body.order_name), None)
    if order is None:
        _audit("admin_template_resend", "failure", resource=f"thread:{thread_id}")
        raise HTTPException(status_code=404, detail="order not found for this customer")

    # Re-apply the SAME state filter the GET list endpoint uses (security review 2026-08-22): the
    # list only offers a template when tmpl.applies is true, but a direct POST could request any
    # catalog template. Reject one that does not apply to this order (e.g. v2_cod -- the only
    # template with a live Confirm button -- for a prepaid order, or v2_rto for a live parcel)
    # outright, rather than silently emitting a dead button or a misleading status message.
    if not tmpl.applies(order):
        _audit("admin_template_resend", "failure", resource=f"thread:{thread_id}")
        raise HTTPException(status_code=400, detail="template does not apply to this order")
    # v2_cod also requires the order to still be awaiting an answer (the GET list applies the same
    # async gate); a stale Confirm button must never be sent, and a lookup failure fails CLOSED.
    if body.template == V2_COD and not await _cod_still_offerable(c, user_id, order.gid):
        _audit("admin_template_resend", "failure", resource=f"thread:{thread_id}")
        raise HTTPException(status_code=400, detail="template does not apply to this order")

    # Read the language ONCE and thread it into the payload builder, so the language that received
    # the admin's edit (below) is EXACTLY the one sent (no second lookup that could flip).
    lang = await _customer_language_or_en(c, user_id)
    try:
        params_en, params_hi = build_template_params(body.template, order)
    except _V2_BUILD_ERRORS as exc:
        logger.warning("admin v2 payload not built: type=%s", type(exc).__name__)
        _audit("admin_template_resend", "failure", resource=f"thread:{thread_id}")
        response.status_code = 502
        return {"ok": False, "error": "could not build template"}

    # Overlay the admin's edits onto ONLY the language actually being sent; the OTHER language keeps
    # the order's own derived defaults. An edited text applies to one language -- we never invent a
    # translation -- so a later Hindi lang-switch resend (which replays body_params_hi) carries the
    # order's valid Hindi defaults, never the admin's English free text. read_only fields (order_id
    # and the money fields order_amount/payment_line) are NEVER overlaid -- the server pins them
    # from the order -- and any `values` key not in this template's fields is dropped. Each edit is
    # stripped of control/format chars + whitespace-collapsed before it goes in (Meta rejects a
    # param with a control char; it is also a spoofing vector). order identity is then force-pinned
    # in BOTH languages so the visible order text can never desync from the server-built button/URL.
    target = params_hi if lang == "hi" else params_en
    editable = {f.key for f in tmpl.fields if not f.read_only}
    for key, value in body.values.items():
        if key in editable:
            target[key] = _sanitize_edit(value)
    params_en["order_id"] = order.name
    params_hi["order_id"] = order.name

    # build_payload (inside v2_fulfillment_payload) runs every param through _safe: a blank becomes
    # EMPTY_PARAM_PLACEHOLDER, so an edited value can never reach Meta as "". Image/URL-suffix are
    # server-built here (the AWB comes from the SAME fulfillment choose_fulfillment picked for the
    # body params, so a split-shipment order never mixes one parcel's text with another's tracking);
    # the Confirm button payload (v2_cod only) is the order's own gid.
    awb: str | None = None
    if tmpl.has_url_button:
        chosen = choose_fulfillment(body.template, order)
        awb = awb_for(chosen.tracking_number, chosen.tracking_url) if chosen else None
    image_url = await order_created_image(c, order.gid) if tmpl.has_image_header else None
    payload = await v2_fulfillment_payload(
        c,
        template=body.template,
        phone_e164=user_id,
        params=(params_en, params_hi),
        awb=awb,
        header_image=tmpl.has_image_header,
        image_url=image_url,
        lang=lang,
    )
    if tmpl.has_confirm_button:
        payload["buttons"] = [f"order:confirm:{order.gid}"]

    # Prefix is "admin_resend:" (registered in outbox_drain.py's _DEDUPE_PREFIXES), followed
    # immediately by the order's gid (required: _gid_from_dedupe_key needs the text right after
    # the matched prefix to start with "gid://"), then the template key and a fresh uuid so a
    # repeat resend of the SAME template for the SAME order never collides on dedupe_key -- this
    # is a deliberate repeat, not a dedupe-guarded automatic trigger.
    # WARNING (Finding 9): _gid_from_dedupe_key's return value for this "admin_resend:" prefix is
    # NOT a clean order gid -- it is "gid://shopify/Order/123:v2_cod:<uuid>" (trailing template-key
    # + uuid text). It passes the startswith("gid://") check but must NEVER be used for anything
    # beyond a truthy/None validity check. The ONLY mapping-status write in the drain is gated on
    # the DIFFERENT order-confirmation prefix family, so this is safe today; do not add any new
    # gid-consuming behavior keyed off an admin_resend dedupe_key.
    draft = OutboundDraft(
        dedupe_key=f"admin_resend:{order.gid}:{body.template}:{uuid.uuid4()}",
        kind="admin_template_resend",
        phone_e164=user_id,
        payload_json=json.dumps(payload),
    )
    outbound_id = await c.ingest.enqueue_outbound(draft)
    if outbound_id is None:
        _audit("admin_template_resend", "failure", resource=f"thread:{thread_id}")
        response.status_code = 502
        return {"ok": False, "error": "failed to queue template"}

    outcome = await send_inline_outbound(c, outbound_id)
    # None means nothing was attempted (send_mode="off", no WhatsApp config, or the row's claim
    # was lost to a race) -- the row stays queued for the backstop drain, which is a SUCCESSFUL
    # enqueue, not a failure the admin needs to retry. OUTCOME_SUPPRESSED means send_decision
    # correctly withheld the send (shadow mode, or allowlist mode with a non-allowlisted phone) --
    # also not a failure, same category as "off" leaving the row queued/withheld by policy.
    # OUTCOME_RETRY (a transport error or non-terminal Meta error on this single inline attempt)
    # is treated as a failure here too -- the admin should retry manually rather than wait for the
    # cron drain's own retry cadence.
    if outcome not in (None, OUTCOME_SENT, OUTCOME_SUPPRESSED):
        _audit("admin_template_resend", "failure", resource=f"thread:{thread_id}")
        response.status_code = 502
        return {"ok": False, "error": f"send failed: {outcome}"}

    # Finding 4: distinguish the three non-failure outcomes for the admin, instead of a bare
    # {"ok": true} that conflates "delivered", "queued for the (not reliably-running) backstop
    # drain", and "permanently withheld by send policy". None -> queued; SENT -> sent; SUPPRESSED
    # -> suppressed. The same distinction is written to the audit detail.
    if outcome == OUTCOME_SENT:
        status = "sent"
    elif outcome == OUTCOME_SUPPRESSED:
        status = "suppressed"
    else:  # None -- nothing attempted, row left queued for the backstop drain
        status = "queued"
    _audit(
        "admin_template_resend",
        "success",
        resource=f"thread:{thread_id}",
        detail=f"outcome={status}",
    )
    return {"ok": True, "status": status}
