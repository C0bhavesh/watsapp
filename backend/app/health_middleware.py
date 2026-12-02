"""Records webhook failures (unhandled exception or 5xx) as health events. Only /webhook* paths
are watched, so admin/jobs/health traffic never pollutes the signal."""

import logging
from collections.abc import Awaitable, Callable

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

from app.core.health import KIND_WEBHOOK_5XX, classify_failure, record_event
from app.deps import get_container

logger = logging.getLogger("app.health_middleware")


async def _safe_record(kind: str, detail: str) -> None:
    """Recording a failure must never change the webhook's outcome."""
    try:
        await record_event(get_container(), kind, detail)
    except Exception as exc:  # noqa: BLE001 - observability must not break the request
        logger.warning("health recording failed: %s", type(exc).__name__)


class WebhookHealthMiddleware(BaseHTTPMiddleware):
    async def dispatch(
        self, request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        watched = request.url.path.startswith("/webhook")
        try:
            response = await call_next(request)
        except Exception as exc:
            if watched:
                await _safe_record(classify_failure(exc), type(exc).__name__)
            raise
        if watched and response.status_code >= 500:
            await _safe_record(KIND_WEBHOOK_5XX, f"status={response.status_code}")
        return response
