import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from app.core import health
from app.core.health import (
    KIND_DB_ERROR,
    KIND_WEBHOOK_5XX,
    classify_failure,
    record_event,
    safe_detail,
)
from app.deps import get_container, reset_container


@pytest.fixture(autouse=True)
def _fresh(master_key: str, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("APP_MASTER_KEY", master_key)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    reset_container()
    health._pending.clear()
    yield
    health._pending.clear()
    reset_container()


def test_safe_detail_strips_phones_tokens_and_truncates() -> None:
    raw = "call +919925491610 token EAAabc123 shpat_abcdef0123456789 " + "x" * 400
    out = safe_detail(raw)
    assert "9925491610" not in out
    assert "EAAabc123" not in out
    assert "shpat_" not in out
    assert len(out) <= 200


@pytest.mark.parametrize(
    "phone", ["+91 99254 91610", "99254-91610", "+91-99254-91610", "+919925491610"]
)
def test_safe_detail_redacts_formatted_phones(phone: str) -> None:
    out = safe_detail(f"failed for {phone} today")
    assert out == "failed for [redacted] today"


def test_safe_detail_redacts_aiza_and_sk_tokens() -> None:
    out = safe_detail("keys AIzaSyA1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q sk-abcdefghijklmnopqrstuv end")
    assert "AIza" not in out
    assert "sk-" not in out
    assert out.endswith("end")


def test_safe_detail_keeps_durations_and_status_codes() -> None:
    assert safe_detail("elapsed=25s") == "elapsed=25s"
    assert safe_detail("status=503") == "status=503"
    assert safe_detail("status=503 elapsed=25s retries=3") == "status=503 elapsed=25s retries=3"


def test_safe_detail_collapses_whitespace() -> None:
    assert safe_detail("a\n\tb   c") == "a b c"


def test_classify_failure_db_vs_other() -> None:
    class FakePgError(Exception):
        pass

    FakePgError.__module__ = "asyncpg.exceptions"
    assert classify_failure(FakePgError()) == KIND_DB_ERROR
    assert classify_failure(OSError("down")) == KIND_DB_ERROR
    assert classify_failure(ValueError("x")) == KIND_WEBHOOK_5XX


async def test_record_event_writes_sanitized_row() -> None:
    c = get_container()
    await record_event(c, KIND_WEBHOOK_5XX, "status=500 phone +919925491610")
    since = datetime.now(UTC) - timedelta(minutes=1)
    assert await c.health.count_events([KIND_WEBHOOK_5XX], since) == 1
    assert [e[2] for e in c.health._events] == ["status=500 phone [redacted]"]  # type: ignore[attr-defined]


async def test_record_event_never_raises_buffers_then_flushes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    c = get_container()
    real_add = c.health.add_event

    async def boom(*a: object, **k: object) -> None:
        raise RuntimeError("db down")

    monkeypatch.setattr(c.health, "add_event", boom)
    await record_event(c, KIND_DB_ERROR, "first")  # must not raise
    assert len(health._pending) == 1

    monkeypatch.setattr(c.health, "add_event", real_add)
    await record_event(c, KIND_DB_ERROR, "second")  # flushes buffer, then writes
    assert len(health._pending) == 0
    since = datetime.now(UTC) - timedelta(minutes=1)
    assert await c.health.count_events([KIND_DB_ERROR], since) == 2


async def test_buffer_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    c = get_container()

    async def boom(*a: object, **k: object) -> None:
        raise RuntimeError("db down")

    monkeypatch.setattr(c.health, "add_event", boom)
    for i in range(health._BUFFER_MAX + 20):
        await record_event(c, KIND_DB_ERROR, f"e{i}")
    assert len(health._pending) == health._BUFFER_MAX


async def test_slow_store_times_out_and_event_is_buffered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    c = get_container()

    async def slow(*a: object, **k: object) -> None:
        await asyncio.sleep(1)

    monkeypatch.setattr(health, "_RECORD_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(c.health, "add_event", slow)
    await record_event(c, KIND_DB_ERROR, "slow store")  # must not raise
    assert len(health._pending) == 1


async def test_concurrent_record_events_write_each_buffered_event_exactly_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    c = get_container()
    now = datetime.now(UTC)
    health._pending.extend(
        [("db_error", "error", "buf1", now), ("db_error", "error", "buf2", now)]
    )
    writes: list[str] = []

    async def recording_add(
        kind: str, severity: str, detail: str, created_at: object = None
    ) -> None:
        await asyncio.sleep(0)  # yield so the two flushes interleave
        writes.append(detail)
        await asyncio.sleep(0)

    monkeypatch.setattr(c.health, "add_event", recording_add)
    await asyncio.gather(
        record_event(c, KIND_DB_ERROR, "new1"), record_event(c, KIND_DB_ERROR, "new2")
    )

    assert sorted(writes) == ["buf1", "buf2", "new1", "new2"]
    assert len(health._pending) == 0


async def test_failed_flush_write_keeps_event_at_head_of_buffer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    c = get_container()
    now = datetime.now(UTC)
    health._pending.extend([("db_error", "error", "buf1", now), ("db_error", "error", "buf2", now)])

    async def boom(*a: object, **k: object) -> None:
        raise RuntimeError("db down")

    monkeypatch.setattr(c.health, "add_event", boom)
    await record_event(c, KIND_DB_ERROR, "new")
    assert [e[2] for e in health._pending] == ["buf1", "buf2", "new"]


def test_record_timeout_is_one_second() -> None:
    assert health._RECORD_TIMEOUT_SECONDS == 1.0
