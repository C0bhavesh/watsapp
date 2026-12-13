"""Retry-then-backup wrapper around an LLMProvider (chat quality improvements, 2026-12-09).

Every specialist agent and the intent router catch ProviderError themselves and degrade to the
fixed fallback copy, so a retry has to happen BELOW them, inside the provider object they call.
This wrapper keeps the LLMProvider shape: one ``complete`` call tries the primary model, then the
primary once more, then the owner's backup model, all inside the CALLER's timeout (the 20 s agent
/ 10 s router timeout bounds the total, per the spec). An AUTH error stops at once (the backup
shares the credentials); NOT_FOUND and TIMEOUT skip the same-model retry. Logs carry the attempt
number, the model id and the error kind only -- never prompts, replies or keys.
"""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable

from app.providers.base import (
    CompletionResult,
    LLMProvider,
    Message,
    ProviderError,
    ProviderErrorKind,
)

logger = logging.getLogger("app.providers.resilient")

# Pause before the same-model retry: long enough to step past a transient 500, short enough to
# keep the turn snappy. A later attempt starts only if at least MIN_ATTEMPT_SECONDS remain.
RETRY_DELAY_SECONDS = 0.5
MIN_ATTEMPT_SECONDS = 2.0

_NO_SAME_MODEL_RETRY = (ProviderErrorKind.NOT_FOUND, ProviderErrorKind.TIMEOUT)


def select_backup_model(primary: str, configured: str | None) -> str | None:
    """The configured backup model if it can run on the primary's credentials, else None.

    Same LiteLLM provider prefix ("vertex_ai/", "gemini/") means same auth path, so the api_key /
    env credentials resolved for the primary work for it too. Blank, identical or cross-provider
    values are ignored, which simply skips the backup step."""
    if configured is None:
        return None
    candidate = configured.strip()
    if not candidate or candidate == primary or "/" not in primary:
        return None
    prefix = primary.split("/", 1)[0] + "/"
    if not candidate.startswith(prefix) or len(candidate) == len(prefix):
        return None
    return candidate


def attempt_models(primary: str, backup: str | None) -> tuple[str, ...]:
    """Primary, primary again, then the backup when one is usable."""
    return (primary, primary, backup) if backup else (primary, primary)


class ResilientProvider:
    def __init__(
        self,
        inner: LLMProvider,
        backup_model: str | None,
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._inner = inner
        self._backup_model = backup_model
        self._sleep = sleep
        self._clock = clock
        # complete() calls in which EVERY attempt failed; conversation.py records one
        # turn_fallback event per batch when this is non-zero.
        self.exhausted = 0

    async def complete(
        self,
        model: str,
        messages: list[Message],
        api_key: str,
        timeout: float,
        *,
        extra_params: dict[str, object] | None = None,
    ) -> CompletionResult:
        deadline = self._clock() + timeout
        models = attempt_models(model, select_backup_model(model, self._backup_model))
        last_error: ProviderError | None = None
        for index, attempt_model in enumerate(models):
            if last_error is not None:
                if last_error.kind is ProviderErrorKind.AUTH:
                    break
                if attempt_model == model and last_error.kind in _NO_SAME_MODEL_RETRY:
                    continue
                if deadline - self._clock() < MIN_ATTEMPT_SECONDS:
                    break
                if index == 1:
                    await self._sleep(RETRY_DELAY_SECONDS)
            remaining = deadline - self._clock()
            try:
                return await self._inner.complete(
                    attempt_model, messages, api_key, remaining, extra_params=extra_params
                )
            except ProviderError as exc:
                last_error = exc
                logger.warning(
                    "llm attempt %d of %d failed: model=%s kind=%s",
                    index + 1,
                    len(models),
                    attempt_model,
                    exc.kind.value,
                )
        if last_error is None:
            raise ProviderError("no LLM attempt was made")
        self.exhausted += 1
        raise last_error

    async def describe_image(
        self,
        image_bytes: bytes,
        mime_type: str,
        api_key: str,
        model: str,
        timeout: float,
        *,
        extra_params: dict[str, object] | None = None,
    ) -> str:
        return await self._inner.describe_image(
            image_bytes, mime_type, api_key, model, timeout, extra_params=extra_params
        )
