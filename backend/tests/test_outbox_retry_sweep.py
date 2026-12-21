"""Scheduled outbox-retry sweep: the safety contract for running run_outbox_drain on a cron.

These tests pin the behaviour the ``outbox-retry-sweep`` pg_cron job relies on. The sweep reuses
``run_outbox_drain`` (and its single send-error classification) unchanged except for a per-run time
budget and a bounded per-call send timeout, so a run always fits inside the function's maxDuration.

Owner decisions under test (2026-12-01):
- A definite retryable failure (Meta 5xx / 429 / network error before any response) stays queued
  and is re-sent by a later run; a never-attempted row (reminders, send_mode off) is sent.
- A terminal Meta rejection (undeliverable code, carried over HTTP 400) is NEVER re-sent.
- An outcome-unknown row (inline_timeout / inline_error -> terminal 'failed') is NEVER re-sent,
  especially an order confirmation.
- send_mode off sends nothing; the attempts cap is respected; two overlapping runs never
  double-send the same row (atomic claim).
"""

import asyncio
import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from app.admin.controls import AdminControls, save_controls
from app.channels.whatsapp_sender import SendResult, WhatsAppSendError
from app.deps import get_container, reset_container
from app.jobs.outbox_drain import _DRAIN_SEND_TIMEOUT_SECONDS, run_outbox_drain
from app.store.base import MappingUpsert, OutboundDraft

PHONE = "+919664290413"
CRON_SECRET = "topsecret-1234567"  # >= 16 chars (jobs router entropy floor)


@pytest.fixture(autouse=True)
def _no_pincode_sweep(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests assert the pre-pincode drain result; the sweep has its own wiring tests."""

    async def idle(c: object, now: object = None, deadline: object = None) -> dict[str, int]:
        return {"due": 0}

    monkeypatch.setattr("app.jobs.outbox_drain.run_pincode_sweep", idle)


@pytest.fixture(autouse=True)
async def _fresh(master_key: str, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("APP_MASTER_KEY", master_key)
    monkeypatch.setenv("CRON_SECRET", CRON_SECRET)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    reset_container()
    c = get_container()
    await c.config.set_secret("whatsapp:access_token", "tok")
    await c.config.set_secret("whatsapp:app_secret", "sec")
    await c.config.set_secret("whatsapp:verify_token", "ver")
    await c.config.set_plain("whatsapp:phone_number_id", "1298805403309058")
    await c.config.set_plain("whatsapp:waba_id", "2454816495000045")
    await c.config.set_plain("whatsapp:api_version", "v23.0")
    yield
    reset_container()


class FakeSender:
    """Records send_template calls; returns scripted results (list = one per call, or a single)."""

    def __init__(self, results: list[object] | object) -> None:
        self.calls: list[dict[str, object]] = []
        self._results = results

    async def __call__(
        self,
        http,
        cfg,
        to,
        template_name,
        language,
        body_params,
        button_payloads=(),
        header_image_url=None,
        timeout=20.0,
    ) -> SendResult:
        self.calls.append({"to": to, "template": template_name, "timeout": timeout})
        result = self._results.pop(0) if isinstance(self._results, list) else self._results
        if isinstance(result, Exception):
            raise result
        assert isinstance(result, SendResult)
        return result


def _install_sender(monkeypatch: pytest.MonkeyPatch, sender: FakeSender) -> None:
    monkeypatch.setattr("app.jobs.outbox_drain.send_template", sender)


async def _view(c, dedupe_key: str):
    """Fetch the single outbound row with this dedupe_key from the recent-outbound view."""
    return next(v for v in await c.ingest.recent_outbound(10) if v.dedupe_key == dedupe_key)


def _wrapped(exc: httpx.HTTPError) -> WhatsAppSendError:
    """Build the WhatsAppSendError exactly as whatsapp_sender._post_message would for this httpx
    transport error: connect_phase set from the exception type, original attached as __cause__."""
    connect_phase = isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout))
    err = WhatsAppSendError(str(exc), connect_phase=connect_phase)
    err.__cause__ = exc
    return err


async def _seed_row(gid: str, dedupe_key: str | None = None) -> int | None:
    c = get_container()
    payload = {
        "template": "cod_confirmation",
        "language": "en",
        "body_params": {"customer_name": "Suman", "order_id": "tavas1"},
        "buttons": [f"order:confirm:{gid}", f"order:cancel:{gid}"],
    }
    mapping = MappingUpsert(
        order_gid=gid,
        order_name="tavas1",
        order_number_int=1,
        phone_e164=PHONE,
        customer_name="Suman",
        email=None,
        language="hi",
        financial_status_at_create="PENDING",
        is_cod=True,
    )
    draft = OutboundDraft(
        dedupe_key=dedupe_key or f"order_created:{gid}",
        kind="order_confirmation",
        phone_e164=PHONE,
        payload_json=json.dumps(payload),
    )
    result = await c.ingest.ingest_order_created(f"wh-{gid}", "orders/create", mapping, draft)
    return result.outbound_id


# --- retryable failures: sent on a later run -------------------------------------------------


async def test_transient_5xx_row_is_retried_and_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    # A row whose last attempt was a Meta 5xx was bumped back to 'queued' by the inline/previous
    # run. The scheduled sweep re-claims it and, on a healthy Meta, sends it -> the 20-hour-stuck
    # confirmation finally goes out.
    c = get_container()
    await save_controls(c.config, AdminControls(send_mode="live"))
    gid = "gid://shopify/Order/1"
    await _seed_row(gid)
    sender = FakeSender(
        [
            SendResult(
                ok=False, status_code=503, wamid=None, error=None
            ),  # first run: 5xx -> requeue
            SendResult(
                ok=True, status_code=200, wamid="wamid.ok", error=None
            ),  # next run: delivered
        ]
    )
    _install_sender(monkeypatch, sender)

    first = await run_outbox_drain(c)
    assert first["sent"] == 0
    views = {v.dedupe_key: v for v in await c.ingest.recent_outbound(10)}
    assert views[f"order_created:{gid}"].state == "queued"
    assert views[f"order_created:{gid}"].attempts == 1

    second = await run_outbox_drain(c)
    assert second["sent"] == 1
    views = {v.dedupe_key: v for v in await c.ingest.recent_outbound(10)}
    assert views[f"order_created:{gid}"].state == "sent"
    assert len(sender.calls) == 2


async def test_429_backs_off_stays_queued(monkeypatch: pytest.MonkeyPatch) -> None:
    # A 429 (rate limit) is a retryable failure: the row is bumped (attempt counted) and left
    # 'queued' for a later tick -- it backs off, it is NOT marked terminal and NOT re-sent this run.
    c = get_container()
    await save_controls(c.config, AdminControls(send_mode="live"))
    gid = "gid://shopify/Order/2"
    await _seed_row(gid)
    sender = FakeSender(SendResult(ok=False, status_code=429, wamid=None, error=None))
    _install_sender(monkeypatch, sender)

    result = await run_outbox_drain(c)

    assert result["sent"] == 0
    assert result["failed"] == 0  # not terminal
    view = await _view(c, f"order_created:{gid}")
    assert view.state == "queued"
    assert view.attempts == 1
    assert view.last_error_code == "429"
    assert len(sender.calls) == 1  # one send per tick -> backs off, no immediate re-send


# --- terminal rejections: never re-sent ------------------------------------------------------


async def test_4xx_undeliverable_rejection_is_terminal_not_retried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A definite terminal Meta rejection (undeliverable recipient code, carried over HTTP 400) is
    # terminal: the row goes 'undeliverable' and a SECOND sweep run must never re-send it.
    c = get_container()
    await save_controls(c.config, AdminControls(send_mode="live"))
    gid = "gid://shopify/Order/3"
    await _seed_row(gid)
    sender = FakeSender(
        SendResult(ok=False, status_code=400, wamid=None, error="code=131026; message=undeliv")
    )
    _install_sender(monkeypatch, sender)

    first = await run_outbox_drain(c)
    assert first["undeliverable"] == 1
    assert first["failed"] == 0
    view = await _view(c, f"order_created:{gid}")
    assert view.state == "undeliverable"

    second = await run_outbox_drain(c)
    assert second["drained"] == 0  # nothing left to claim -> not retried
    assert len(sender.calls) == 1  # only the first attempt ever reached Meta


async def test_inline_timeout_row_is_never_resent(monkeypatch: pytest.MonkeyPatch) -> None:
    # inline_timeout is terminal (owner decision 2026-12-01): an outcome-unknown row (Meta may
    # already have accepted it) is written terminal 'failed'/'inline_timeout' and the sweep must
    # NEVER re-claim or re-send it.
    c = get_container()
    await save_controls(c.config, AdminControls(send_mode="live"))
    gid = "gid://shopify/Order/4"
    outbound_id = await _seed_row(gid)
    assert outbound_id is not None
    # Reproduce the inline terminal write: claim (-> processing) then fail with inline_timeout.
    (claim,) = await c.ingest.claim_queued_outbound()
    await c.ingest.fail_outbound_if_processing(claim.id, "inline_timeout")
    sender = FakeSender([])  # any send would IndexError -> proves no send happened
    _install_sender(monkeypatch, sender)

    result = await run_outbox_drain(c)

    assert result["drained"] == 0
    assert sender.calls == []
    view = await _view(c, f"order_created:{gid}")
    assert view.state == "failed"
    assert view.last_error_code == "inline_timeout"


async def test_order_confirmation_after_unknown_outcome_is_never_resent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The owner decision calls out order confirmations specifically: once an order_confirmation
    # send's outcome is unknown (terminal 'failed'/'inline_error'), the sweep must never resend it
    # -- a duplicate confirmation is worse than a missing one.
    c = get_container()
    await save_controls(c.config, AdminControls(send_mode="live"))
    gid = "gid://shopify/Order/5"
    outbound_id = await _seed_row(gid, dedupe_key=f"order_created:{gid}")
    assert outbound_id is not None
    (claim,) = await c.ingest.claim_queued_outbound()
    await c.ingest.fail_outbound_if_processing(claim.id, "inline_error")
    sender = FakeSender([])
    _install_sender(monkeypatch, sender)

    result = await run_outbox_drain(c)

    assert result["drained"] == 0
    assert sender.calls == []  # the confirmation is never resent after an unknown outcome


# --- cron transport errors: connect-phase retryable vs ambiguous terminal --------------------


async def test_cron_read_timeout_is_terminal_not_resent(monkeypatch: pytest.MonkeyPatch) -> None:
    # A ReadTimeout happens AFTER the request was written: Meta may already have accepted the
    # message, so the outcome is unknown. The owner rule (an outcome-unknown row is never resent)
    # means the sweep must mark this row TERMINAL ('failed'/'inline_timeout'), NOT bump it back to
    # 'queued' for a later run. Proven by running the sweep twice: exactly ONE send attempt.
    c = get_container()
    await save_controls(c.config, AdminControls(send_mode="live"))
    gid = "gid://shopify/Order/20"  # an order confirmation -> the owner-called-out case
    await _seed_row(gid)
    sender = FakeSender([_wrapped(httpx.ReadTimeout("read timed out"))])
    _install_sender(monkeypatch, sender)

    first = await run_outbox_drain(c)
    assert first["sent"] == 0
    view = await _view(c, f"order_created:{gid}")
    assert view.state == "failed"
    assert view.last_error_code == "inline_timeout"

    second = await run_outbox_drain(c)
    assert second["drained"] == 0  # terminal row is never re-claimed
    assert len(sender.calls) == 1  # the ambiguous send was attempted exactly once


async def test_cron_write_timeout_is_terminal_not_resent(monkeypatch: pytest.MonkeyPatch) -> None:
    # A WriteTimeout is also ambiguous (the request may have been partially/fully written).
    c = get_container()
    await save_controls(c.config, AdminControls(send_mode="live"))
    gid = "gid://shopify/Order/21"
    await _seed_row(gid)
    sender = FakeSender([_wrapped(httpx.WriteTimeout("write timed out"))])
    _install_sender(monkeypatch, sender)

    await run_outbox_drain(c)
    await run_outbox_drain(c)

    view = await _view(c, f"order_created:{gid}")
    assert view.state == "failed"
    assert view.last_error_code == "inline_timeout"
    assert len(sender.calls) == 1


async def test_cron_remote_protocol_error_is_terminal_not_resent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A RemoteProtocolError (server disconnected mid-exchange) is ambiguous and NOT a timeout, so
    # it is terminal with the 'inline_error' code (mirrors the inline path's _inline_failure_code).
    c = get_container()
    await save_controls(c.config, AdminControls(send_mode="live"))
    gid = "gid://shopify/Order/22"
    await _seed_row(gid)
    sender = FakeSender([_wrapped(httpx.RemoteProtocolError("server disconnected"))])
    _install_sender(monkeypatch, sender)

    await run_outbox_drain(c)
    await run_outbox_drain(c)

    view = await _view(c, f"order_created:{gid}")
    assert view.state == "failed"
    assert view.last_error_code == "inline_error"
    assert len(sender.calls) == 1


async def test_cron_connect_error_stays_retryable_and_sends_next_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A ConnectError (DNS / connection refused) happens BEFORE the request is written: nothing
    # reached Meta, so a resend is safe. The sweep must bump it back to 'queued' (retryable) and a
    # later run sends it -- it must NOT be made terminal.
    c = get_container()
    await save_controls(c.config, AdminControls(send_mode="live"))
    gid = "gid://shopify/Order/23"
    await _seed_row(gid)
    sender = FakeSender(
        [
            _wrapped(httpx.ConnectError("connection refused")),
            SendResult(ok=True, status_code=200, wamid="wamid.ok", error=None),
        ]
    )
    _install_sender(monkeypatch, sender)

    first = await run_outbox_drain(c)
    assert first["sent"] == 0
    view = await _view(c, f"order_created:{gid}")
    assert view.state == "queued"
    assert view.attempts == 1

    second = await run_outbox_drain(c)
    assert second["sent"] == 1
    view = await _view(c, f"order_created:{gid}")
    assert view.state == "sent"
    assert len(sender.calls) == 2  # retried on the next run after the connect-phase failure


async def test_cron_connect_timeout_stays_retryable(monkeypatch: pytest.MonkeyPatch) -> None:
    # ConnectTimeout is also connect-phase (nothing sent) -> retryable, even though it is a
    # TimeoutException (which the ambiguous path would otherwise classify 'inline_timeout').
    c = get_container()
    await save_controls(c.config, AdminControls(send_mode="live"))
    gid = "gid://shopify/Order/24"
    await _seed_row(gid)
    sender = FakeSender([_wrapped(httpx.ConnectTimeout("connect timed out"))])
    _install_sender(monkeypatch, sender)

    result = await run_outbox_drain(c)

    assert result["sent"] == 0
    assert result["failed"] == 0
    view = await _view(c, f"order_created:{gid}")
    assert view.state == "queued"
    assert view.attempts == 1


async def test_cron_pool_timeout_stays_retryable(monkeypatch: pytest.MonkeyPatch) -> None:
    # Owner decision (2026-12-11): a PoolTimeout means NO connection was acquired from the pool, so
    # nothing was sent -> it is connect-phase (retryable), NOT ambiguous/terminal. Bump -> queued.
    c = get_container()
    await save_controls(c.config, AdminControls(send_mode="live"))
    gid = "gid://shopify/Order/25"
    await _seed_row(gid)
    sender = FakeSender([_wrapped(httpx.PoolTimeout("no connection from pool"))])
    _install_sender(monkeypatch, sender)

    result = await run_outbox_drain(c)

    assert result["sent"] == 0
    assert result["failed"] == 0
    view = await _view(c, f"order_created:{gid}")
    assert view.state == "queued"
    assert view.attempts == 1


# --- stale 'processing' rows: terminal, never resent (owner decision 2026-12-11) ------------


async def test_sweep_fails_stale_processing_row_never_resent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A row stranded 'processing' by an invocation killed mid-send has an UNKNOWN outcome. The next
    # sweep must mark it TERMINAL 'failed'/'stale_processing' (via claim_queued_outbound's staleness
    # expiry), NOT re-claim and resend it.
    c = get_container()
    await save_controls(c.config, AdminControls(send_mode="live"))
    gid = "gid://shopify/Order/40"
    outbound_id = await _seed_row(gid)
    assert outbound_id is not None
    (claim,) = await c.ingest.claim_queued_outbound()  # -> 'processing'
    # Simulate the invocation dying mid-send: backdate updated_at past the staleness threshold.
    meta = c.ingest._meta_by_id(outbound_id)
    assert meta is not None
    meta.updated_at = datetime.now(UTC) - timedelta(minutes=15)
    sender = FakeSender([])  # any send attempt would IndexError -> proves nothing was resent
    _install_sender(monkeypatch, sender)

    result = await run_outbox_drain(c)

    assert result["drained"] == 0  # the stale row is NOT claimed
    assert sender.calls == []
    view = await _view(c, f"order_created:{gid}")
    assert view.state == "failed"
    assert view.last_error_code == "stale_processing"


async def test_budget_skipped_row_is_released_to_queued_and_sent_next_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Design improvement (2026-12-11 review): a row the time budget SKIPS was claimed but NEVER
    # attempted -- its outcome is KNOWN (not sent) -- so the run RELEASES it back to 'queued' at the
    # end (not left 'processing', so it never goes stale/terminal). A later run then sends it: a
    # skipped send is DEFERRED, not dropped. Attempted rows are untouched by the release.
    c = get_container()
    await save_controls(c.config, AdminControls(send_mode="live"))
    for n in (50, 51, 52):
        await _seed_row(f"gid://shopify/Order/{n}")

    async def _slow_ok(*args: object, **kwargs: object) -> SendResult:
        await asyncio.sleep(0.2)  # wider than the 0.1 budget -> only the first row fits
        return SendResult(ok=True, status_code=200, wamid="w", error=None)

    monkeypatch.setattr("app.jobs.outbox_drain.send_template", _slow_ok)

    first = await run_outbox_drain(c, time_budget=0.1)

    assert first["sent"] == 1
    assert first["skipped"] == 2
    sent_view = await _view(c, "order_created:gid://shopify/Order/50")
    assert sent_view.state == "sent"  # attempted row unaffected by the release
    for n in (51, 52):
        v = await _view(c, f"order_created:gid://shopify/Order/{n}")
        assert v.state == "queued"  # released, NOT left 'processing' and NOT failed
        assert v.last_error_code is None

    # A later run with time to spare sends the two released rows (deferred, not dropped).
    fast = FakeSender(SendResult(ok=True, status_code=200, wamid="w2", error=None))
    _install_sender(monkeypatch, fast)
    second = await run_outbox_drain(c)

    assert second["sent"] == 2
    for n in (51, 52):
        assert (await _view(c, f"order_created:gid://shopify/Order/{n}")).state == "sent"


# --- kill switch, attempts cap, concurrency --------------------------------------------------


async def test_send_mode_off_sends_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    c = get_container()
    await save_controls(c.config, AdminControls(send_mode="off"))
    await _seed_row("gid://shopify/Order/6")
    sender = FakeSender([])
    _install_sender(monkeypatch, sender)

    result = await run_outbox_drain(c)

    assert result == {"drained": 0, "sent": 0, "suppressed": 0, "reason": "send_mode off"}
    assert sender.calls == []


async def test_attempts_cap_respected_then_not_resent(monkeypatch: pytest.MonkeyPatch) -> None:
    # A row that keeps hitting a retryable 5xx is bumped each tick until it reaches the attempts cap
    # (default 5), then lands terminal 'failed' and is never re-sent. The sweep must respect that
    # cap -- it does not retry a 'failed' row forever.
    c = get_container()
    await save_controls(c.config, AdminControls(send_mode="live"))
    gid = "gid://shopify/Order/7"
    await _seed_row(gid)
    sender = FakeSender(SendResult(ok=False, status_code=503, wamid=None, error=None))
    _install_sender(monkeypatch, sender)

    for _ in range(5):  # five retryable ticks -> attempts 1..5 -> cap -> 'failed'
        await run_outbox_drain(c)
    view = await _view(c, f"order_created:{gid}")
    assert view.state == "failed"
    assert view.attempts == 5
    assert len(sender.calls) == 5

    sixth = await run_outbox_drain(c)
    assert sixth["drained"] == 0  # the capped 'failed' row is never re-claimed
    assert len(sender.calls) == 5  # no sixth send


async def test_overlapping_runs_do_not_double_send_the_same_row() -> None:
    # The claim is atomic (FOR UPDATE SKIP LOCKED on Postgres; state flip on the in-memory store),
    # so a row claimed by one in-flight run is invisible to a second overlapping run -> it can never
    # be sent twice. Proven at the claim boundary, the single point the guarantee lives.
    c = get_container()
    await _seed_row("gid://shopify/Order/8")

    first_claim = await c.ingest.claim_queued_outbound()
    second_claim = await c.ingest.claim_queued_outbound()

    assert len(first_claim) == 1  # the first run gets the row
    assert second_claim == []  # the overlapping run sees nothing -> no double-send


# --- scheduling safety: per-run time budget + bounded per-call timeout ------------------------


async def test_cron_send_uses_bounded_per_call_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    # The scheduled sweep passes a bounded per-call send timeout (strictly below send_template's
    # 20s default) so one slow/hung Meta connection cannot overrun the per-run budget / maxDuration.
    c = get_container()
    await save_controls(c.config, AdminControls(send_mode="live"))
    await _seed_row("gid://shopify/Order/9")
    sender = FakeSender(SendResult(ok=True, status_code=200, wamid="w", error=None))
    _install_sender(monkeypatch, sender)

    await run_outbox_drain(c)

    assert sender.calls[0]["timeout"] == _DRAIN_SEND_TIMEOUT_SECONDS
    assert _DRAIN_SEND_TIMEOUT_SECONDS < 20.0


async def test_exhausted_time_budget_sends_nothing_and_reports_skipped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # With a zero time budget the run claims its batch but sends nothing: the remaining rows are
    # reported 'skipped' and left for the staleness reclaim, and the run returns cleanly rather than
    # being killed mid-send by the platform.
    c = get_container()
    await save_controls(c.config, AdminControls(send_mode="live"))
    await _seed_row("gid://shopify/Order/10")
    await _seed_row("gid://shopify/Order/11")
    sender = FakeSender([])  # any send would IndexError -> proves nothing was sent
    _install_sender(monkeypatch, sender)

    result = await run_outbox_drain(c, time_budget=0.0)

    assert result["sent"] == 0
    assert result["skipped"] == result["drained"]
    assert sender.calls == []


async def test_budget_expires_mid_batch_sends_some_skips_rest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Realistic case: the per-run budget runs out partway through the claimed batch. Rows already
    # sent stay sent; the rest are left (claimed, 'processing') and reported 'skipped' for a later
    # reclaim -- the run must not keep sending past the budget. A per-send sleep (0.2s) wider than
    # the 0.1s budget makes exactly the first row land before the deadline and the rest skip.
    c = get_container()
    await save_controls(c.config, AdminControls(send_mode="live"))
    for n in (30, 31, 32):
        await _seed_row(f"gid://shopify/Order/{n}")

    calls = 0

    async def _slow_ok(*args: object, **kwargs: object) -> SendResult:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.2)
        return SendResult(ok=True, status_code=200, wamid="w", error=None)

    monkeypatch.setattr("app.jobs.outbox_drain.send_template", _slow_ok)

    result = await run_outbox_drain(c, time_budget=0.1)

    assert result["drained"] == 3
    assert result["sent"] == 1  # only the first row fit inside the budget
    assert result["skipped"] == 2  # the other two were left for a later reclaim
    assert calls == 1  # nothing was sent after the budget expired


async def test_normal_budget_omits_skipped_key(monkeypatch: pytest.MonkeyPatch) -> None:
    # Steady state: when the budget is not hit, the result dict carries no 'skipped' key, so every
    # existing exact-match assertion on run_outbox_drain's result is unchanged.
    c = get_container()
    await save_controls(c.config, AdminControls(send_mode="live"))
    await _seed_row("gid://shopify/Order/12")
    sender = FakeSender(SendResult(ok=True, status_code=200, wamid="w", error=None))
    _install_sender(monkeypatch, sender)

    result = await run_outbox_drain(c)

    assert "skipped" not in result
    assert result == {"drained": 1, "sent": 1, "suppressed": 0, "failed": 0, "undeliverable": 0}


# --- endpoint: secret enforcement (reuses the shared /internal/jobs/{name} router) ------------


async def _post(name: str, secret: str | None) -> httpx.Response:
    from app.main import app as fastapi_app

    headers = {} if secret is None else {"X-Cron-Secret": secret}
    transport = httpx.ASGITransport(app=fastapi_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.post(f"/internal/jobs/{name}", headers=headers)


async def test_endpoint_rejects_missing_secret() -> None:
    resp = await _post("outbox_drain", None)
    assert resp.status_code == 403


async def test_endpoint_rejects_wrong_secret() -> None:
    resp = await _post("outbox_drain", "wrong-but-long-enough")
    assert resp.status_code == 403


async def test_endpoint_runs_with_valid_secret() -> None:
    resp = await _post("outbox_drain", CRON_SECRET)
    assert resp.status_code == 200
    assert resp.json()["job"] == "outbox_drain"
