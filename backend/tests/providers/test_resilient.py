"""ResilientProvider: retry the primary once, then the backup model, inside the caller's timeout."""

import pytest

from app.providers.base import CompletionResult, Message, ProviderError, ProviderErrorKind
from app.providers.resilient import ResilientProvider, attempt_models, select_backup_model

P = "vertex_ai/gemini-3.5-flash"
B = "vertex_ai/gemini-2.5-flash"
UNK = ProviderErrorKind.UNKNOWN
AUTH = ProviderErrorKind.AUTH
NOT_FOUND = ProviderErrorKind.NOT_FOUND
TIMEOUT = ProviderErrorKind.TIMEOUT


@pytest.mark.parametrize(
    ("primary", "configured", "expected"),
    [
        (P, None, None),
        (P, "", None),
        (P, "   ", None),
        (P, P, None),
        (P, B, B),
        (P, f"  {B}  ", B),
        (P, "gemini/gemini-flash-latest", None),  # other provider prefix = other credentials
        (P, "vertex_ai/", None),
        ("no-prefix-model", B, None),
        ("gemini/gemini-flash-latest", "gemini/gemini-2.5-flash", "gemini/gemini-2.5-flash"),
    ],
)
def test_select_backup_model(primary: str, configured: str | None, expected: str | None) -> None:
    assert select_backup_model(primary, configured) == expected


@pytest.mark.parametrize(("backup", "expected"), [(None, (P, P)), (B, (P, P, B))])
def test_attempt_models(backup: str | None, expected: tuple[str, ...]) -> None:
    assert attempt_models(P, backup) == expected


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class _Scripted:
    """One (outcome, seconds) per call: outcome is reply text or a ProviderError to raise."""

    def __init__(self, script: list[tuple[str | ProviderError, float]], clock: _Clock) -> None:
        self._script = list(script)
        self._clock = clock
        self.calls: list[tuple[str, float]] = []

    async def complete(
        self,
        model: str,
        messages: list[Message],
        api_key: str,
        timeout: float,
        *,
        extra_params: dict[str, object] | None = None,
    ) -> CompletionResult:
        self.calls.append((model, timeout))
        outcome, seconds = self._script.pop(0)
        self._clock.now += seconds
        if isinstance(outcome, ProviderError):
            raise outcome
        return CompletionResult(text=outcome, model=model)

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
        return f"described by {model}"


def _err(kind: ProviderErrorKind) -> ProviderError:
    return ProviderError("boom", kind)


CASES = [
    ("first_ok", None, [("ok", 0.1)], [P], "ok", 0),
    ("retry_ok", None, [(_err(UNK), 0.1), ("ok", 0.1)], [P, P], "ok", 1),
    ("backup_ok", B, [(_err(UNK), 0.1), (_err(UNK), 0.1), ("ok", 0.1)], [P, P, B], "ok", 1),
    ("exhausted_no_backup", None, [(_err(UNK), 0.1), (_err(UNK), 0.1)], [P, P], None, 1),
    ("auth_stops_at_once", B, [(_err(AUTH), 0.1)], [P], None, 0),
    ("not_found_skips_the_retry", B, [(_err(NOT_FOUND), 0.1), ("ok", 0.1)], [P, B], "ok", 0),
    ("timeout_skips_the_retry", B, [(_err(TIMEOUT), 5.0), ("ok", 0.1)], [P, B], "ok", 0),
    ("budget_spent", B, [(_err(UNK), 19.0)], [P], None, 0),
]


@pytest.mark.parametrize(
    ("name", "backup", "script", "models", "result", "sleeps"), CASES, ids=[c[0] for c in CASES]
)
async def test_resilient_complete(
    name: str,
    backup: str | None,
    script: list[tuple[str | ProviderError, float]],
    models: list[str],
    result: str | None,
    sleeps: int,
) -> None:
    clock = _Clock()
    inner = _Scripted(script, clock)
    slept: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        slept.append(seconds)

    provider = ResilientProvider(inner, backup, sleep=fake_sleep, clock=clock)
    msgs = [Message(role="user", content="hi")]
    if result is None:
        with pytest.raises(ProviderError):
            await provider.complete(P, msgs, "", 20.0)
        assert provider.exhausted == 1
    else:
        reply = await provider.complete(P, msgs, "", 20.0)
        assert reply.text == result
        assert provider.exhausted == 0
    assert [m for m, _t in inner.calls] == models
    assert inner.calls[0][1] == 20.0  # the first attempt gets the caller's whole budget
    assert all(t <= 20.0 for _m, t in inner.calls)
    assert len(slept) == sleeps


async def test_later_attempts_share_the_callers_budget() -> None:
    clock = _Clock()
    inner = _Scripted([(_err(UNK), 3.0), (_err(UNK), 4.0), ("ok", 0.1)], clock)

    async def no_sleep(seconds: float) -> None:
        return None

    provider = ResilientProvider(inner, B, sleep=no_sleep, clock=clock)
    await provider.complete(P, [Message(role="user", content="hi")], "", 20.0)
    assert [t for _m, t in inner.calls] == [20.0, 17.0, 13.0]


async def test_describe_image_passes_straight_through() -> None:
    inner = _Scripted([], _Clock())
    provider = ResilientProvider(inner, B)
    assert await provider.describe_image(b"x", "image/jpeg", "", P, 5.0) == f"described by {P}"
