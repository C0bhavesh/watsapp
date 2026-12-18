# Tracking Status Sweep (In Your City + RTO, Plan 2 of 4) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking. Per CLAUDE.md, all `app/` code is written by the `developer` agent, never by Main Claude.

**Goal:** One current status per fulfillment, kept fresh by an hourly ad2ship sweep and the Shopify webhook, drives four proactive messages (In Your City, Out for Delivery, Delayed, RTO) with no on/off switch.

**Architecture:** `fulfillments.shipment_status` becomes a forward-only ladder (`in_transit` < `in_city` < `out_for_delivery` < terminal). A shared `apply_tracking_status` records a status and, on the first fresh arrival at `in_city` / `out_for_delivery` / `rto`, enqueues that message through the existing outbox (dedupe key `{kind}:{fulfillment_gid}`). A new `tracking_sweep` job (GitHub Actions hourly cron) replaces `proactive_shipping`; the Shopify webhook and `delivery_confirm` feed the same ladder.

**Tech Stack:** Python 3.12, FastAPI, asyncpg / in-memory store, httpx, pytest + pytest-asyncio (`asyncio_mode=auto`), ruff (E,F,I,UP,B, line 100), mypy strict, vanilla JS admin panel, GitHub Actions.

Spec: `docs/superpowers/specs/2026-12-18-tracking-status-sweep-design.md`.

## Global Constraints

- No schema change, no migration (`shipment_status` is plain text; `in_city` is just a new value). CRITICAL RULE 5.
- No new admin control; the `proactive_shipping` control is removed. `send_mode`, allowlist, stale guard and `delayed_transit_days` stay.
- Forward-only ladder rank: `in_transit`/`picked_up`=1, `in_city`=2, `out_for_delivery`/`attempted_delivery`=3, `delivered`/`rto`/`failure`/`cancelled`/`undelivered`=4; unknown/None=0. A stored terminal state (`delivered`,`failure`,`rto`) is never overwritten (as today).
- Freshness: a message is sent only if the triggering courier scan is at most 1 IST calendar day old (ad2ship gives a date, not a time, so this is "within about 48 h"). A missing scan date is not fresh. A live Shopify event is fresh.
- The LLM triggers nothing; no Shopify mutation anywhere. Messages go only to the order's mapped phone. Outbox `send_mode`/allowlist/stale guard apply to every send.
- v2 template names: `v2_in_city` (params `customer_name, order_id, city_name, delivery_date`, URL button with AWB), `v2_rto` (params `customer_name, order_id, rto_reason`, no button). `delivery_date` fallback "very soon" / "जल्द ही".
- RTO reasons (en / hi): not available "you were not available at the address" / "आप पते पर उपलब्ध नहीं थे"; refused "the delivery was refused" / "डिलीवरी लेने से मना कर दिया गया"; address "the address could not be found" / "पता नहीं मिल पाया"; unreachable "we could not reach you on phone" / "फ़ोन पर आपसे संपर्क नहीं हो पाया"; other "the courier could not complete the delivery" / "कूरियर डिलीवरी पूरी नहीं कर सका".
- Python style: full type hints, no `print`, no bare `except`, Pydantic/async per `.claude/rules/python/`. Compliance grep after every `app/` file: `grep -nE "sk-[A-Za-z0-9]{20,}|AIza[0-9A-Za-z_-]{30,}|shpat_[A-Za-z0-9]{16,}|shpss_[A-Za-z0-9]{16,}|EAA[A-Za-z0-9]{40,}|api[_-]?key\s*=\s*['\"][^'\"]+" <file>` must be empty.
- Logs carry gids and exception type names only, never tracking numbers, phones or exception text.
- Commands run from `backend/`: `python -m pytest <path> -q`, `ruff check .`, `ruff format --check <files>`, `mypy app`.
- Never `git push` (owner approval; Vercel auto-deploys from `main`). Commit locally per task. Commit trailer: `Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>`.

## File Structure

Create:
- `app/core/city_match.py` — pure city normaliser + alias table + `cities_match`.
- `app/core/rto_reason.py` — pure last-scan text to `RtoReason(en, hi)`.
- `app/core/tracking_status.py` — `derive_status`, `is_fresh`, `MESSAGE_KIND_FOR_STATUS`.
- `app/jobs/tracking_apply.py` — `TrackingTarget`, `Applied`, `send_status_message`, `apply_tracking_status`.
- `app/jobs/tracking_sweep.py` — hourly `run_tracking_sweep` (replaces `proactive_shipping.py`).
- `app/admin/static/tracking_label.js` — pure label + relative-time helpers (node-testable).
- `.github/workflows/cron-tracking-sweep.yml` — hourly cron.
- Tests: `tests/tracking_helpers.py`, `tests/core/test_city_match.py`, `tests/core/test_rto_reason.py`, `tests/core/test_tracking_status.py`, `tests/core/test_notify_guard_tracking_kinds.py`, `tests/store/test_status_ladder.py`, `tests/test_v2_tracking_templates.py`, `tests/test_tracking_apply.py`, `tests/test_tracking_sweep_job.py`, `tests/admin/test_tracking_label_js.py`.

Modify: `app/shopify/models.py`, `app/store/base.py`, `app/store/memory.py`, `app/store/postgres.py`, `app/core/notify_guard.py`, `app/channels/v2_templates.py`, `app/jobs/outbox_drain.py`, `app/jobs/router.py`, `app/channels/shopify_webhook.py`, `app/jobs/delivery_confirm.py`, `app/admin/controls.py`, `app/admin/router.py`, `app/admin/static/{admin.js,index.html,chats.js,chats.html}`, `app/core/order_actions.py` (comment only), existing tests named in tasks.

Delete: `app/jobs/proactive_shipping.py`, `tests/test_proactive_shipping_job.py`.

---

### Task 0: Branch

- [ ] **Step 1:** From the spec branch create the work branch.

```bash
git switch docs/tracking-status-sweep-spec
git add docs/superpowers/plans/2026-12-18-tracking-status-sweep.md
git commit -m "docs: implementation plan for tracking status sweep

Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
git switch -c feat/tracking-status-sweep
cd backend && python -m pytest -q -x 2>&1 | tail -3
```

Expected: baseline suite green (record the pass/skip counts).

---

### Task 1: City matcher

**Files:**
- Create: `app/core/city_match.py`
- Test: `tests/core/test_city_match.py`

**Interfaces:**
- Produces: `normalize_city(raw: str | None) -> str`, `cities_match(scan_city: str | None, delivery_city: str | None) -> bool`.

- [ ] **Step 1: Write the failing test**

```python
import pytest

from app.core.city_match import cities_match, normalize_city


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("Surat", "surat"),
        ("  SURAT  ", "Surat"),
        ("Bangalore", "Bengaluru"),
        ("Bengaluru Hub", "Bangalore"),
        ("Gurgaon", "Gurugram"),
        ("Bombay", "Mumbai"),
        ("Baroda", "Vadodara"),
        ("Calcutta", "Kolkata"),
        ("Madras", "Chennai"),
        ("Pondicherry", "Puducherry"),
        ("Trivandrum", "Thiruvananthapuram"),
        ("Mysore", "Mysuru"),
        ("Allahabad", "Prayagraj"),
        ("Pune Gateway", "Pune"),
        ("Jaipur DC", "jaipur"),
        ("New  Delhi", "new delhi"),
    ],
)
def test_matching_cities(a: str, b: str) -> None:
    assert cities_match(a, b)


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("Surat", "Navsari"),
        ("Delhi", "New Delhi"),
        (None, "Surat"),
        ("Surat", None),
        ("", ""),
        ("Hub", "Hub"),
        ("Surat", "Suratgarh"),
    ],
)
def test_non_matching_cities(a: str | None, b: str | None) -> None:
    assert not cities_match(a, b)


def test_normalize_strips_punctuation_and_hub_words() -> None:
    assert normalize_city("Bengaluru - Hub (North)") == "bengaluru north"
    assert normalize_city(None) == ""
```

- [ ] **Step 2: Run to verify it fails**

Run: `python -m pytest tests/core/test_city_match.py -q`
Expected: FAIL (`ModuleNotFoundError: app.core.city_match`).

- [ ] **Step 3: Implement**

```python
"""Pure city comparison for the "In Your City" message (spec 2026-12-18 section 6.1).

A false match would tell a customer a parcel is in their city when it is not, so the rule is
strict: normalise both sides, then require equality. No match means no message."""

import re
from typing import Final

_HUB_WORDS: Final = frozenset({"hub", "gateway", "dc"})
_ALIASES: Final = {
    "bangalore": "bengaluru",
    "gurgaon": "gurugram",
    "bombay": "mumbai",
    "baroda": "vadodara",
    "calcutta": "kolkata",
    "madras": "chennai",
    "pondicherry": "puducherry",
    "trivandrum": "thiruvananthapuram",
    "mysore": "mysuru",
    "allahabad": "prayagraj",
}
_NON_LETTERS = re.compile(r"[^a-z]+")


def normalize_city(raw: str | None) -> str:
    if not raw:
        return ""
    words = [w for w in _NON_LETTERS.split(raw.lower()) if w and w not in _HUB_WORDS]
    joined = " ".join(words)
    return _ALIASES.get(joined, joined)


def cities_match(scan_city: str | None, delivery_city: str | None) -> bool:
    scan, delivery = normalize_city(scan_city), normalize_city(delivery_city)
    return bool(scan) and scan == delivery
```

- [ ] **Step 4: Run to verify it passes**

Run: `python -m pytest tests/core/test_city_match.py -q`
Expected: PASS.

- [ ] **Step 5: Lint and commit**

```bash
ruff check app/core/city_match.py tests/core/test_city_match.py && ruff format app/core/city_match.py tests/core/test_city_match.py && mypy app/core/city_match.py
git add app/core/city_match.py tests/core/test_city_match.py
git commit -m "feat(core): strict city matcher with alias table for the in-city message

Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

---

### Task 2: RTO reason mapper

**Files:**
- Create: `app/core/rto_reason.py`
- Test: `tests/core/test_rto_reason.py`

**Interfaces:**
- Produces: `@dataclass(frozen=True) class RtoReason: en: str; hi: str`; `rto_reason(last_scan_text: str | None) -> RtoReason`.

- [ ] **Step 1: Write the failing test**

```python
import pytest

from app.core.rto_reason import rto_reason


@pytest.mark.parametrize(
    ("text", "en"),
    [
        ("Customer refused to accept the shipment", "the delivery was refused"),
        ("Consignee REFUSED", "the delivery was refused"),
        ("Incorrect address, RTO initiated", "the address could not be found"),
        ("Address not found", "the address could not be found"),
        ("Consignee not found", "the address could not be found"),
        ("Customer not reachable on phone", "we could not reach you on phone"),
        ("Not responding to calls", "we could not reach you on phone"),
        ("Customer not available at address", "you were not available at the address"),
        ("Door locked", "you were not available at the address"),
        ("Returned to origin", "the courier could not complete the delivery"),
        ("", "the courier could not complete the delivery"),
        (None, "the courier could not complete the delivery"),
    ],
)
def test_english_reason(text: str | None, en: str) -> None:
    assert rto_reason(text).en == en


def test_hindi_reason_pairs_with_english() -> None:
    assert rto_reason("customer refused").hi == "डिलीवरी लेने से मना कर दिया गया"
    assert rto_reason("not available").hi == "आप पते पर उपलब्ध नहीं थे"
    assert rto_reason("address not found").hi == "पता नहीं मिल पाया"
    assert rto_reason("unreachable").hi == "फ़ोन पर आपसे संपर्क नहीं हो पाया"
    assert rto_reason("something else").hi == "कूरियर डिलीवरी पूरी नहीं कर सका"
```

- [ ] **Step 2: Run to verify it fails**

Run: `python -m pytest tests/core/test_rto_reason.py -q`
Expected: FAIL (`ModuleNotFoundError`).

- [ ] **Step 3: Implement**

```python
"""Pure mapping from the courier's last-scan text to the customer-facing RTO reason
(spec 2026-12-18 section 7). Rules are checked in order; anything unrecognised is the generic
reason so we never state a cause we cannot read from the scan."""

import re
from dataclasses import dataclass
from typing import Final


@dataclass(frozen=True)
class RtoReason:
    en: str
    hi: str


_REFUSED: Final = RtoReason("the delivery was refused", "डिलीवरी लेने से मना कर दिया गया")
_ADDRESS: Final = RtoReason("the address could not be found", "पता नहीं मिल पाया")
_UNREACHABLE: Final = RtoReason(
    "we could not reach you on phone", "फ़ोन पर आपसे संपर्क नहीं हो पाया"
)
_NOT_AVAILABLE: Final = RtoReason(
    "you were not available at the address", "आप पते पर उपलब्ध नहीं थे"
)
_OTHER: Final = RtoReason(
    "the courier could not complete the delivery", "कूरियर डिलीवरी पूरी नहीं कर सका"
)

_RULES: Final[tuple[tuple[re.Pattern[str], RtoReason], ...]] = (
    (re.compile(r"refus|reject|not interested"), _REFUSED),
    (
        re.compile(
            r"incorrect address|wrong address|incomplete address|address (?:not found|incomplete"
            r"|incorrect|issue)|consignee (?:not found|unknown)|no such (?:address|consignee)"
        ),
        _ADDRESS,
    ),
    (
        re.compile(
            r"unreachable|not reachable|not responding|no response|switched off"
            r"|could not (?:contact|reach)"
        ),
        _UNREACHABLE,
    ),
    (
        re.compile(
            r"not available|unavailable|door (?:locked|closed)|premises closed|shop closed|absent"
        ),
        _NOT_AVAILABLE,
    ),
)


def rto_reason(last_scan_text: str | None) -> RtoReason:
    text = (last_scan_text or "").lower()
    for pattern, reason in _RULES:
        if pattern.search(text):
            return reason
    return _OTHER
```

- [ ] **Step 4: Run to verify it passes**

Run: `python -m pytest tests/core/test_rto_reason.py -q`
Expected: PASS.

- [ ] **Step 5: Lint and commit**

```bash
ruff check app/core/rto_reason.py tests/core/test_rto_reason.py && ruff format app/core/rto_reason.py tests/core/test_rto_reason.py && mypy app/core/rto_reason.py
git add app/core/rto_reason.py tests/core/test_rto_reason.py
git commit -m "feat(core): map courier last-scan text to a customer-facing RTO reason

Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

---

### Task 3: Forward-only status ladder in the store

**Files:**
- Modify: `app/shopify/models.py` (next to `TERMINAL_SHIPMENT_STATES`, ~line 131), `app/store/base.py` (lines 74-90, 405-420, 545-555), `app/store/memory.py` (`set_fulfillment_shipment_status` ~381, `find_transit_candidates` ~1118), `app/store/postgres.py` (`set_fulfillment_shipment_status` ~838, `find_transit_candidates` ~1754)
- Create: `tests/tracking_helpers.py`
- Test: `tests/store/test_status_ladder.py`; existing tests that reference `find_transit_candidates` / `DELAYED_DEDUPE_PREFIX` (`grep -rn "find_transit_candidates\|DELAYED_DEDUPE_PREFIX\|TRANSIT_SWEEP_EXCLUDED" tests app`).

**Interfaces:**
- Produces: `STATUS_RANK: dict[str, int]` and `status_rank(status: str | None) -> int` in `app.shopify.models`; `IngestStore.set_fulfillment_shipment_status(...) -> str | None` returning the status stored after the write (None when the fulfillment gid is unknown); `TRANSIT_SWEEP_EXCLUDED_STATES = ("delivered","failure","rto","undelivered","cancelled")`; `DELAYED_DEDUPE_PREFIX` is deleted; `find_transit_candidates` no longer excludes a fulfillment that already has a delayed message.
- Produces (tests): `tests/tracking_helpers.py` with `PHONE`, `NOW`, `seed_fulfillment(n, *, days_ago=5, city="Surat") -> tuple[str, str]` (order gid, fulfillment gid) and `tracking(status, *, scan_on=None, city=None, remark=None, expected=None) -> Ad2shipTracking`.

- [ ] **Step 1: Write the shared test helper**

```python
"""Shared seeding helpers for the tracking-status tests."""

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

from app.deps import get_container
from app.shopify.ad2ship import Ad2shipTracking
from app.shopify.models import Customer, Fulfillment, Order

PHONE = "+919664290413"
NOW = datetime.now(UTC)


async def seed_fulfillment(
    n: int, *, days_ago: float = 5, city: str | None = "Surat"
) -> tuple[str, str]:
    store = get_container().ingest
    order_gid, fgid = f"gid://shopify/Order/{n}", f"gid://shopify/Fulfillment/{n}"
    await store.upsert_order_mirror(
        Order(
            gid=order_gid,
            name=f"tavas{n}",
            email=None,
            phone=PHONE,
            shipping_phone=None,
            billing_phone=None,
            financial_status="PENDING",
            fulfillment_status="FULFILLED",
            cancelled_at=None,
            tags=(),
            payment_gateway_names=(),
            total=None,
            customer_locale=None,
        )
    )
    customer = Customer(
        gid=f"gid://shopify/Customer/{n}",
        first_name="Suman",
        last_name="B",
        email=None,
        phone=None,
        address_line1=None,
        address_line2=None,
        city=city,
        state=None,
        postal_code=None,
        country=None,
    )
    store.orders[order_gid] = replace(store.orders[order_gid], customer=customer)  # type: ignore[attr-defined]
    await store.upsert_fulfillment(
        order_gid,
        Fulfillment(
            gid=fgid,
            status="success",
            tracking_company="Delhivery",
            tracking_number=f"AWB{n}",
            tracking_url=None,
            created_at=(NOW - timedelta(days=days_ago)).isoformat(),
        ),
    )
    return order_gid, fgid


def tracking(
    status: str,
    *,
    scan_on: date | None = None,
    city: str | None = None,
    remark: str | None = None,
    expected: str | None = None,
) -> Ad2shipTracking:
    return Ad2shipTracking(
        status=status,
        status_label=status,
        current_city=city,
        current_hub=None,
        last_scan=None,
        last_scan_remark=remark,
        last_scan_at=None,
        expected_date=expected,
        last_scan_on=scan_on,
    )
```

- [ ] **Step 2: Write the failing tests**

```python
"""Forward-only shipment_status ladder and the sweep candidate query (in-memory store)."""

from datetime import UTC, datetime, timedelta

import pytest

from app.deps import get_container, reset_container
from app.shopify.models import status_rank
from tests.tracking_helpers import seed_fulfillment


@pytest.fixture(autouse=True)
async def _fresh(master_key: str, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("APP_MASTER_KEY", master_key)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    reset_container()
    yield
    reset_container()


def test_status_rank_orders_the_ladder() -> None:
    ranks = [status_rank(s) for s in ("in_transit", "in_city", "out_for_delivery", "rto")]
    assert ranks == sorted(ranks) and len(set(ranks)) == 4
    assert status_rank("picked_up") == status_rank("in_transit")
    assert status_rank("attempted_delivery") == status_rank("out_for_delivery")
    assert status_rank(None) == status_rank("something_unknown") == 0


async def test_write_returns_the_stored_status() -> None:
    _, fgid = await seed_fulfillment(1)
    store = get_container().ingest
    assert await store.set_fulfillment_shipment_status(fgid, "in_transit") == "in_transit"
    assert await store.set_fulfillment_shipment_status(fgid, "in_city") == "in_city"
    assert await store.set_fulfillment_shipment_status("gid://nope", "in_city") is None


async def test_status_never_moves_backwards() -> None:
    _, fgid = await seed_fulfillment(2)
    store = get_container().ingest
    await store.set_fulfillment_shipment_status(fgid, "out_for_delivery")
    assert await store.set_fulfillment_shipment_status(fgid, "in_city") == "out_for_delivery"
    assert await store.set_fulfillment_shipment_status(fgid, "in_transit") == "out_for_delivery"
    assert await store.set_fulfillment_shipment_status(fgid, "something_unknown") == (
        "out_for_delivery"
    )
    assert await store.set_fulfillment_shipment_status(fgid, "rto") == "rto"


async def test_terminal_status_is_never_overwritten() -> None:
    _, fgid = await seed_fulfillment(3)
    store = get_container().ingest
    await store.set_fulfillment_shipment_status(fgid, "rto")
    assert await store.set_fulfillment_shipment_status(fgid, "delivered") == "rto"


async def test_snapshot_is_written_even_when_status_is_held() -> None:
    _, fgid = await seed_fulfillment(4)
    store = get_container().ingest
    await store.set_fulfillment_shipment_status(fgid, "out_for_delivery")
    when = datetime.now(UTC)
    await store.set_fulfillment_shipment_status(
        fgid, "in_transit", tracking_city="Surat", checked_at=when
    )
    state = await store.get_fulfillment_notify_state(fgid)
    assert state is not None and state.shipment_status == "out_for_delivery"
    order_gid = "gid://shopify/Order/4"
    (fulfillment,) = (await store.get_mirrored_order(order_gid)).fulfillments  # type: ignore[union-attr]
    assert fulfillment.tracking_city == "Surat"


async def test_candidates_keep_out_for_delivery_and_delayed_parcels() -> None:
    _, ofd = await seed_fulfillment(5)
    _, delayed = await seed_fulfillment(6)
    _, delivered = await seed_fulfillment(7)
    store = get_container().ingest
    await store.set_fulfillment_shipment_status(ofd, "out_for_delivery")
    await store.set_fulfillment_shipment_status(delivered, "delivered")
    from app.store.base import OutboundDraft

    await store.enqueue_outbound(
        OutboundDraft(
            dedupe_key=f"fulfillment_delayed_in_transit:{delayed}",
            kind="fulfillment_delayed_in_transit",
            phone_e164="+919664290413",
            payload_json="{}",
        )
    )
    now = datetime.now(UTC)
    found = await store.find_transit_candidates(
        shipped_after=now - timedelta(days=15), checked_before=now, limit=50
    )
    assert {c.fulfillment_gid for c in found} == {ofd, delayed}
```

- [ ] **Step 3: Run to verify it fails**

Run: `python -m pytest tests/store/test_status_ladder.py -q`
Expected: FAIL (`ImportError: status_rank`).

- [ ] **Step 4: Implement the rank table**

In `app/shopify/models.py`, directly after `TERMINAL_SHIPMENT_STATES`:

```python
# Forward-only ladder for `shipment_status`. A write whose rank is LOWER than the stored rank is
# ignored (the tracking snapshot is still written). Unknown tokens rank 0, so they never displace
# a known status. `in_city` is derived by the sweep (scan city == delivery city), not an ad2ship
# value. NOTE: store/postgres.py builds its SQL CASE from this dict -- keep it the single source.
STATUS_RANK: dict[str, int] = {
    "in_transit": 1,
    "picked_up": 1,
    "in_city": 2,
    "out_for_delivery": 3,
    "attempted_delivery": 3,
    "delivered": 4,
    "rto": 4,
    "failure": 4,
    "cancelled": 4,
    "undelivered": 4,
}


def status_rank(status: str | None) -> int:
    return STATUS_RANK.get(status or "", 0)
```

- [ ] **Step 5: Implement the store changes**

`app/store/base.py`:
1. Replace `TRANSIT_SWEEP_EXCLUDED_STATES` and delete `DELAYED_DEDUPE_PREFIX`:

```python
# shipment_status values that take a fulfillment out of the tracking sweep: nothing more can
# happen to it. An out-for-delivery or delayed parcel is still watched (it can still be delivered
# or returned).
TRANSIT_SWEEP_EXCLUDED_STATES: tuple[str, ...] = (
    "delivered",
    "failure",
    "rto",
    "undelivered",
    "cancelled",
)
```
2. Update the comment above `find_transit_candidates` (line ~405-413) to say: candidates are shipped, tracked, uncancelled, not excluded, not parked in `pending_delivery_confirmations`, never checked or last checked before `checked_before`, oldest-checked first.
3. Change the protocol signature of `set_fulfillment_shipment_status` to `-> str | None` and document: returns the status stored after the write (the higher-ranked of existing and new unless the existing one is terminal), None when the gid is unknown.

`app/store/memory.py` (`set_fulfillment_shipment_status`): import `status_rank` from `app.shopify.models`; compute

```python
            keep_existing = existing.shipment_status in TERMINAL_SHIPMENT_STATES or (
                status_rank(existing.shipment_status) > status_rank(shipment_status)
            )
            new_status = existing.shipment_status if keep_existing else shipment_status
```
and after the `fmap[fulfillment_gid] = replace(...)` assignment `return new_status`; after the loop `return None`. Signature `-> str | None`. In `find_transit_candidates` delete the `DELAYED_DEDUPE_PREFIX` check and its import.

`app/store/postgres.py`: add near the top-level helpers

```python
def _rank_sql(expr: str) -> str:
    # Built only from the constant STATUS_RANK table (never user input).
    whens = " ".join(f"WHEN '{status}' THEN {rank}" for status, rank in STATUS_RANK.items())
    return f"(CASE {expr} {whens} ELSE 0 END)"
```

and rewrite the `UPDATE` in `set_fulfillment_shipment_status` (use `fetchval`, add `RETURNING`):

```python
        async with self._pool.acquire() as conn:
            stored = await conn.fetchval(
                "UPDATE fulfillments SET "
                "shipment_status = CASE "
                "WHEN fulfillments.shipment_status IN ('delivered','failure','rto') "
                "THEN fulfillments.shipment_status "
                f"WHEN {_rank_sql('fulfillments.shipment_status')} > {_rank_sql('$2::text')} "
                "THEN fulfillments.shipment_status "
                "ELSE $2 END, "
                "tracking_checked_at = COALESCE($3, fulfillments.tracking_checked_at), "
                "tracking_city = COALESCE($4, fulfillments.tracking_city), "
                "tracking_hub = COALESCE($5, fulfillments.tracking_hub), "
                "tracking_last_scan = COALESCE($6, fulfillments.tracking_last_scan), "
                "tracking_expected_date = COALESCE($7, fulfillments.tracking_expected_date), "
                "updated_at = now() "
                "WHERE gid = $1 RETURNING shipment_status",
                fulfillment_gid,
                shipment_status,
                checked_at,
                tracking_city,
                tracking_hub,
                last_scan,
                expected_date,
            )
        return None if stored is None else str(stored)
```

Update the stale comment above it ("Monotonic ... only terminal") to describe the ladder. In `find_transit_candidates` remove the `NOT EXISTS ... outbound_messages ... dedupe_key = $4 || f.gid` clause, the `DELAYED_DEDUPE_PREFIX` argument and import, and renumber `LIMIT $5` to `LIMIT $4`. Fix the surrounding comment.

Then fix every existing test the `grep` in Files lists (they assumed the old exclusions / delayed-dedupe exclusion): update expectations so out-for-delivery/attempted-delivery and delayed-messaged fulfillments are now candidates. The Postgres-gated tests (`tests/store/test_transit_candidates.py`) stay skipped locally but must be edited consistently; ruff-check them.

- [ ] **Step 6: Run to verify it passes**

Run: `python -m pytest tests/store/test_status_ladder.py tests/store tests/test_ingest_store.py -q`
Expected: PASS (PG-gated tests skip).

- [ ] **Step 7: Lint, types, commit**

```bash
ruff check app tests && ruff format app/shopify/models.py app/store tests/tracking_helpers.py tests/store/test_status_ladder.py && mypy app
git add -A app/shopify/models.py app/store tests
git commit -m "feat(store): forward-only shipment_status ladder; sweep keeps watching out-for-delivery and delayed parcels

Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

---

### Task 4: Notify-guard kinds and stale rules

**Files:**
- Modify: `app/core/notify_guard.py`
- Test: `tests/core/test_notify_guard_tracking_kinds.py`

**Interfaces:**
- Produces: `KIND_IN_CITY = "fulfillment_in_city"`, `KIND_RTO = "fulfillment_rto"`; `PROACTIVE_KINDS` now has four members; `is_stale_notification` handles both; `PROACTIVE_OFF_SUPPRESS_CODE` is removed (Task 7 deletes its only user).

- [ ] **Step 1: Write the failing test**

```python
import pytest

from app.core.notify_guard import (
    KIND_IN_CITY,
    KIND_OUT_FOR_DELIVERY,
    KIND_RTO,
    PROACTIVE_KINDS,
    FulfillmentNotifyState,
    is_stale_notification,
    kind_of,
    needs_stale_check,
)


def _state(status: str | None, *, cancelled: bool = False, confirmation: str | None = None):
    return FulfillmentNotifyState("gid://o", cancelled, status, confirmation)


def test_new_kinds_are_proactive_and_stale_checked() -> None:
    assert {KIND_IN_CITY, KIND_RTO} <= PROACTIVE_KINDS
    assert needs_stale_check(KIND_IN_CITY, 0) and needs_stale_check(KIND_RTO, 0)
    assert kind_of(f"{KIND_IN_CITY}:gid://shopify/Fulfillment/1") == KIND_IN_CITY


@pytest.mark.parametrize("status", ["out_for_delivery", "attempted_delivery", "delivered", "rto"])
def test_in_city_is_stale_once_the_parcel_is_past_the_city(status: str) -> None:
    assert is_stale_notification(KIND_IN_CITY, _state(status))


@pytest.mark.parametrize("status", [None, "in_transit", "in_city"])
def test_in_city_is_not_stale_while_in_transit_or_in_city(status: str | None) -> None:
    assert not is_stale_notification(KIND_IN_CITY, _state(status))


def test_in_city_is_stale_when_a_delivery_confirmation_exists() -> None:
    assert is_stale_notification(KIND_IN_CITY, _state("in_city", confirmation="pending"))


def test_rto_is_never_stale_by_status_or_confirmation() -> None:
    assert not is_stale_notification(KIND_RTO, _state("rto", confirmation="rto"))
    assert not is_stale_notification(KIND_RTO, _state("rto"))


@pytest.mark.parametrize("kind", [KIND_IN_CITY, KIND_RTO, KIND_OUT_FOR_DELIVERY])
def test_cancelled_order_is_stale_for_every_proactive_kind(kind: str) -> None:
    assert is_stale_notification(kind, _state("in_transit", cancelled=True))


@pytest.mark.parametrize("kind", [KIND_IN_CITY, KIND_RTO])
def test_unmirrored_fulfillment_drops_the_proactive_message(kind: str) -> None:
    assert is_stale_notification(kind, None)


def test_out_for_delivery_is_not_stale_at_its_own_status() -> None:
    assert not is_stale_notification(KIND_OUT_FOR_DELIVERY, _state("out_for_delivery"))
```

- [ ] **Step 2: Run to verify it fails**

Run: `python -m pytest tests/core/test_notify_guard_tracking_kinds.py -q`
Expected: FAIL (`ImportError: KIND_IN_CITY`).

- [ ] **Step 3: Implement**

In `app/core/notify_guard.py`:

```python
KIND_IN_CITY: Final = "fulfillment_in_city"
KIND_RTO: Final = "fulfillment_rto"
REQUEUE_ON_TIMEOUT_KINDS: Final = frozenset({KIND_SHIPPED, KIND_DELIVERED})
PROACTIVE_KINDS: Final = frozenset({KIND_OUT_FOR_DELIVERY, KIND_DELAYED, KIND_IN_CITY, KIND_RTO})
```

Add `_PAST_CITY: Final = frozenset({"out_for_delivery", "attempted_delivery"})` beside `_FINISHED`. Delete the `PROACTIVE_OFF_SUPPRESS_CODE` constant and its comment. In `is_stale_notification`, between the `KIND_DELAYED` block and the final `return`, add:

```python
    if kind == KIND_IN_CITY:
        return status in _FINISHED or status in _PAST_CITY or confirmation is not None
    if kind == KIND_RTO:
        return False
```

(Cancelled orders are already handled by the existing `state.order_cancelled` return above, and an unmirrored fulfillment by the `state is None` branch.) Update the module docstring's last sentence to mention in-city and RTO.

- [ ] **Step 4: Run to verify it passes**

Run: `python -m pytest tests/core/test_notify_guard_tracking_kinds.py tests/core -q -k notify_guard`
Expected: PASS. (`app/jobs/outbox_drain.py` still imports `PROACTIVE_OFF_SUPPRESS_CODE`, so the full suite is red until Task 7; run only the notify-guard tests here.)

- [ ] **Step 5: Commit**

```bash
ruff check app/core/notify_guard.py tests/core/test_notify_guard_tracking_kinds.py && ruff format app/core/notify_guard.py tests/core/test_notify_guard_tracking_kinds.py
git add app/core/notify_guard.py tests/core/test_notify_guard_tracking_kinds.py
git commit -m "feat(core): in-city and RTO notification kinds with stale rules

Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

---

### Task 5: Status derivation and freshness

**Files:**
- Create: `app/core/tracking_status.py`
- Test: `tests/core/test_tracking_status.py`

**Interfaces:**
- Consumes: `normalized_shipment_status(t: Ad2shipTracking) -> str | None` (`app.core.delivery_outcome`); `cities_match` (Task 1); `KIND_*` (Task 4).
- Produces: `derive_status(t: Ad2shipTracking, delivery_city: str | None) -> str | None`; `is_fresh(scan_on: date | None, today: date) -> bool`; `MESSAGE_KIND_FOR_STATUS: dict[str, str]` mapping `in_city`/`out_for_delivery`/`rto` to their kinds.

- [ ] **Step 1: Write the failing test**

```python
from datetime import date

from app.core.notify_guard import KIND_IN_CITY, KIND_OUT_FOR_DELIVERY, KIND_RTO
from app.core.tracking_status import MESSAGE_KIND_FOR_STATUS, derive_status, is_fresh
from tests.tracking_helpers import tracking

TODAY = date(2026, 12, 18)


def test_in_transit_in_the_delivery_city_is_in_city() -> None:
    t = tracking("in_transit", city="Surat Hub")
    assert derive_status(t, "Surat") == "in_city"


def test_in_transit_elsewhere_stays_in_transit() -> None:
    assert derive_status(tracking("in_transit", city="Mumbai"), "Surat") == "in_transit"
    assert derive_status(tracking("in_transit", city=None), "Surat") == "in_transit"
    assert derive_status(tracking("in_transit", city="Surat"), None) == "in_transit"


def test_picked_up_is_never_in_city() -> None:
    assert derive_status(tracking("picked_up", city="Surat"), "Surat") == "picked_up"


def test_other_statuses_pass_through_the_shared_normaliser() -> None:
    assert derive_status(tracking("out_for_delivery", city="Surat"), "Surat") == "out_for_delivery"
    assert derive_status(tracking("rto_in_transit"), "Surat") == "rto"
    assert derive_status(tracking("delivered"), "Surat") == "delivered"


def test_freshness_window_is_today_or_yesterday_in_ist() -> None:
    assert is_fresh(date(2026, 12, 18), TODAY)
    assert is_fresh(date(2026, 12, 17), TODAY)
    assert not is_fresh(date(2026, 12, 16), TODAY)
    assert not is_fresh(None, TODAY)


def test_message_kind_table() -> None:
    assert MESSAGE_KIND_FOR_STATUS == {
        "in_city": KIND_IN_CITY,
        "out_for_delivery": KIND_OUT_FOR_DELIVERY,
        "rto": KIND_RTO,
    }
```

- [ ] **Step 2: Run to verify it fails**

Run: `python -m pytest tests/core/test_tracking_status.py -q`
Expected: FAIL (`ModuleNotFoundError`).

- [ ] **Step 3: Implement**

```python
"""Pure status derivation and freshness rule for the tracking sweep (spec 2026-12-18 sections 3-5)."""

from datetime import date
from typing import Final

from app.core.city_match import cities_match
from app.core.delivery_outcome import normalized_shipment_status
from app.core.notify_guard import KIND_IN_CITY, KIND_OUT_FOR_DELIVERY, KIND_RTO
from app.shopify.ad2ship import Ad2shipTracking

MESSAGE_KIND_FOR_STATUS: Final = {
    "in_city": KIND_IN_CITY,
    "out_for_delivery": KIND_OUT_FOR_DELIVERY,
    "rto": KIND_RTO,
}
# ad2ship gives the last scan as a DATE, so "under 48 hours" is: scanned today or yesterday (IST).
_MAX_SCAN_AGE_DAYS: Final = 1


def derive_status(t: Ad2shipTracking, delivery_city: str | None) -> str | None:
    """The status to store for this snapshot, or None when it must not be written (a raw terminal
    badge without upstream confirmation). `in_transit` becomes `in_city` only when the courier's
    scan city matches the delivery city; `picked_up` never does (that is the origin scan)."""
    status = normalized_shipment_status(t)
    if status == "in_transit" and cities_match(t.current_city, delivery_city):
        return "in_city"
    return status


def is_fresh(scan_on: date | None, today: date) -> bool:
    return scan_on is not None and (today - scan_on).days <= _MAX_SCAN_AGE_DAYS
```

- [ ] **Step 4: Run to verify it passes**

Run: `python -m pytest tests/core/test_tracking_status.py -q`
Expected: PASS.

- [ ] **Step 5: Lint and commit**

```bash
ruff check app/core/tracking_status.py tests/core/test_tracking_status.py && ruff format app/core/tracking_status.py tests/core/test_tracking_status.py && mypy app/core/tracking_status.py
git add app/core/tracking_status.py tests/core/test_tracking_status.py
git commit -m "feat(core): derive tracking status (in_city) and the 48 hour freshness rule

Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

---

### Task 6: v2 in-city and RTO payload builders

**Files:**
- Modify: `app/channels/v2_templates.py`
- Test: `tests/test_v2_tracking_templates.py`

**Interfaces:**
- Consumes: `RtoReason` (Task 2), `_normalise`, `_safe`.
- Produces: `V2_IN_CITY = "v2_in_city"`, `V2_RTO = "v2_rto"`; `in_city_params(customer_name: str, order_name: str, city: str, expected_date: str | None) -> tuple[dict[str, str], dict[str, str]]`; `rto_params(customer_name: str, order_name: str, reason: RtoReason) -> tuple[dict[str, str], dict[str, str]]` (both return `(params_en, params_hi)` like `dispatched_params`).

- [ ] **Step 1: Write the failing test**

```python
from app.channels.v2_templates import V2_IN_CITY, V2_RTO, build_payload, in_city_params, rto_params
from app.core.rto_reason import rto_reason


def test_template_names() -> None:
    assert (V2_IN_CITY, V2_RTO) == ("v2_in_city", "v2_rto")


def test_in_city_params_with_a_date() -> None:
    en, hi = in_city_params("Suman B", "tavas1", "Surat", "Dec 20, 2026")
    assert en == {
        "customer_name": "Suman B",
        "order_id": "tavas1",
        "city_name": "Surat",
        "delivery_date": "Dec 20, 2026",
    }
    assert hi == en


def test_in_city_params_fall_back_to_very_soon() -> None:
    en, hi = in_city_params("Suman B", "tavas1", "Surat", None)
    assert en["delivery_date"] == "very soon"
    assert hi["delivery_date"] == "जल्द ही"
    en, hi = in_city_params("Suman B", "tavas1", "Surat", "  ")
    assert en["delivery_date"] == "very soon"


def test_rto_params_carry_both_languages() -> None:
    en, hi = rto_params("Suman B", "tavas1", rto_reason("customer refused"))
    assert en == {
        "customer_name": "Suman B",
        "order_id": "tavas1",
        "rto_reason": "the delivery was refused",
    }
    assert hi["rto_reason"] == "डिलीवरी लेने से मना कर दिया गया"


def test_rto_payload_has_no_button_and_picks_the_customer_language() -> None:
    en, hi = rto_params("Suman B", "tavas1", rto_reason(None))
    payload = build_payload(V2_RTO, "hi", en, hi)
    assert payload["body_params"]["rto_reason"] == "कूरियर डिलीवरी पूरी नहीं कर सका"  # type: ignore[index]
    assert "url_suffix" not in payload and "buttons" not in payload


def test_in_city_payload_carries_the_awb_suffix() -> None:
    en, hi = in_city_params("Suman B", "tavas1", "Surat", None)
    payload = build_payload(V2_IN_CITY, "en", en, hi, url_suffix="AWB123")
    assert payload["url_suffix"] == "AWB123"
    assert payload["template"] == "v2_in_city"
```

- [ ] **Step 2: Run to verify it fails**

Run: `python -m pytest tests/test_v2_tracking_templates.py -q`
Expected: FAIL (`ImportError`).

- [ ] **Step 3: Implement**

In `app/channels/v2_templates.py` add `from app.core.rto_reason import RtoReason`, the constants beside `V2_DELAYED`, and after `out_for_delivery_params`:

```python
V2_IN_CITY = "v2_in_city"
V2_RTO = "v2_rto"
```

```python
def in_city_params(
    customer_name: str, order_name: str, city: str, expected_date: str | None
) -> tuple[dict[str, str], dict[str, str]]:
    base = {"customer_name": customer_name, "order_id": order_name, "city_name": city}
    date_text = (expected_date or "").strip()
    en = _normalise({**base, "delivery_date": date_text or "very soon"})
    hi = _normalise({**base, "delivery_date": date_text or "जल्द ही"})
    return en, hi


def rto_params(
    customer_name: str, order_name: str, reason: RtoReason
) -> tuple[dict[str, str], dict[str, str]]:
    base = {"customer_name": customer_name, "order_id": order_name}
    return (
        _normalise({**base, "rto_reason": reason.en}),
        _normalise({**base, "rto_reason": reason.hi}),
    )
```

- [ ] **Step 4: Run to verify it passes**

Run: `python -m pytest tests/test_v2_tracking_templates.py tests/test_v2_templates.py -q`
Expected: PASS (adjust the second path to whatever existing v2 template test file `ls tests | grep v2` shows).

- [ ] **Step 5: Lint and commit**

```bash
ruff check app/channels/v2_templates.py tests/test_v2_tracking_templates.py && ruff format app/channels/v2_templates.py tests/test_v2_tracking_templates.py && mypy app/channels/v2_templates.py
git add app/channels/v2_templates.py tests/test_v2_tracking_templates.py
git commit -m "feat(channels): v2 in-city and RTO payload builders (en/hi)

Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

---

### Task 7: Outbox drain recognises the new kinds and drops the proactive switch

**Files:**
- Modify: `app/jobs/outbox_drain.py` (lines ~39-60 imports, 84-106 prefixes/lang-resend map, 444-453 switch block)
- Modify tests: `tests/test_outbox_drain_job.py` (lines ~1216-1345 and ~1525-1538)

**Interfaces:**
- Consumes: `KIND_IN_CITY`, `KIND_RTO` (Task 4); `V2_IN_CITY`, `V2_RTO` (Task 6).
- Produces: the drain sends `fulfillment_in_city:` and `fulfillment_rto:` rows (valid dedupe prefixes), a Hindi `lang_resend` copy of either is gated like the original kind, and NO row is suppressed for a proactive switch.

- [ ] **Step 1: Rewrite the switch tests first (they must fail against the old code)**

In `tests/test_outbox_drain_job.py`:
1. Delete `test_proactive_row_suppressed_when_switch_off` and `test_lang_resend_of_a_proactive_update_obeys_the_proactive_switch`.
2. Rename `test_proactive_row_sends_when_switch_on` to `test_proactive_row_sends_with_default_controls` and change its `save_controls` line to `AdminControls(send_mode="live")`.
3. Drop `proactive_shipping="on"` from every `AdminControls(...)` call in the file, and rename `test_shipped_row_unaffected_by_switch_off` to `test_shipped_row_sends_under_default_controls` (its body is unchanged apart from the comment).
4. Update the section banner comment ("Drain honours the proactive_shipping switch ...") to "Proactive rows are sent by the drain under the stale guard (no owner switch since 2026-12-18)."
5. Add these tests after the renamed one:

```python
@pytest.mark.parametrize(
    ("kind", "template", "status"),
    [
        ("fulfillment_in_city", "v2_in_city", "in_city"),
        ("fulfillment_rto", "v2_rto", "rto"),
    ],
)
async def test_in_city_and_rto_rows_are_sent(
    monkeypatch: pytest.MonkeyPatch, kind: str, template: str, status: str
) -> None:
    from app.admin.controls import load_controls
    from app.channels.whatsapp_config import load_whatsapp_config
    from app.jobs.outbox_drain import send_one_outbound

    c = get_container()
    await save_controls(c.config, AdminControls(send_mode="live"))
    n = 8100 if kind == "fulfillment_rto" else 8101
    order_gid, fgid = f"gid://shopify/Order/{n}", f"gid://shopify/Fulfillment/{n}"
    await _mirror_in_transit_fulfillment(order_gid, fgid, status)
    await c.ingest.enqueue_outbound(
        OutboundDraft(
            dedupe_key=f"{kind}:{fgid}",
            kind=kind,
            phone_e164=PHONE,
            payload_json=json.dumps(
                {
                    "template": template,
                    "language": "en",
                    "body_params": {"customer_name": "Suman", "order_id": "tavas3733"},
                }
            ),
        )
    )
    sender = FakeSender(SendResult(ok=True, status_code=200, wamid="w", error=None))
    _install_sender(monkeypatch, sender)
    controls = await load_controls(c.config)
    cfg = await load_whatsapp_config(c.config)
    assert cfg is not None
    (row,) = await c.ingest.claim_queued_outbound()

    assert await send_one_outbound(c, cfg, controls, row) == "sent"
    assert sender.calls[0]["template"] == template


@pytest.mark.parametrize(
    ("template", "status"),
    [("v2_in_city", "out_for_delivery"), ("v2_in_city", "delivered")],
)
async def test_lang_resend_of_an_in_city_update_is_suppressed_once_past_the_city(
    monkeypatch: pytest.MonkeyPatch, template: str, status: str
) -> None:
    c = get_container()
    await save_controls(c.config, AdminControls(send_mode="live"))
    await _mirror_in_transit_fulfillment(_LANG_ORDER_GID, _LANG_FGID, status)
    await _seed_lang_resend(_LANG_FGID, template)

    outcome = await _drain_one(monkeypatch, _ok_sender())

    assert outcome == "suppressed"
    view = await _view(f"lang_resend:{_LANG_FGID}")
    assert view.last_error_code == "stale"  # type: ignore[attr-defined]
```

Also extend the existing parametrized `test_gid_from_dedupe_key_accepts_the_proactive_prefixes` (line ~1210) with `"fulfillment_in_city:"` and `"fulfillment_rto:"`.

- [ ] **Step 2: Run to verify they fail**

Run: `python -m pytest tests/test_outbox_drain_job.py -q`
Expected: FAIL (collection error: `PROACTIVE_OFF_SUPPRESS_CODE`/`proactive_shipping` still referenced, new prefixes unknown).

- [ ] **Step 3: Implement**

In `app/jobs/outbox_drain.py`:
1. Imports: from `app.channels.v2_templates` add `V2_IN_CITY`, `V2_RTO`; from `app.core.notify_guard` add `KIND_IN_CITY`, `KIND_RTO` and remove `PROACTIVE_OFF_SUPPRESS_CODE` (and `PROACTIVE_KINDS` if it becomes unused: ruff F401 decides).
2. `_FULFILLMENT_DEDUPE_PREFIXES` gains `"fulfillment_in_city:"` and `"fulfillment_rto:"`.
3. `_LANG_RESEND_FULFILLMENT_KINDS` gains `V2_IN_CITY: KIND_IN_CITY, V2_RTO: KIND_RTO`; reword the comment above it to "always stale-checked (it is a resend by definition)".
4. Delete the whole `if kind in PROACTIVE_KINDS and controls.proactive_shipping != "on": ...` block and its 5-line comment. (The `needs_stale_check` block after it is unchanged and now covers all four kinds.)

- [ ] **Step 4: Run the drain suite**

Run: `python -m pytest tests/test_outbox_drain_job.py tests/test_outbox_resend.py tests/test_outbox_retry_sweep.py -q`
Expected: PASS. (Other suites still reference the removed control until Task 12.)

- [ ] **Step 5: Commit**

```bash
ruff check app/jobs/outbox_drain.py tests/test_outbox_drain_job.py && ruff format app/jobs/outbox_drain.py tests/test_outbox_drain_job.py && mypy app/jobs/outbox_drain.py
git add app/jobs/outbox_drain.py tests/test_outbox_drain_job.py
git commit -m "feat(jobs): outbox drain sends in-city and RTO rows; proactive rows no longer need a switch

Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

---

### Task 8: `apply_tracking_status` and `send_status_message`

**Files:**
- Create: `app/jobs/tracking_apply.py`
- Test: `tests/test_tracking_apply.py`

**Interfaces:**
- Consumes: `derive_status`, `is_fresh`, `MESSAGE_KIND_FOR_STATUS` (Task 5); `in_city_params`, `rto_params`, `V2_IN_CITY`, `V2_RTO` (Task 6); `rto_reason` (Task 2); `IngestStore.set_fulfillment_shipment_status -> str | None` (Task 3); existing `_enqueue_and_send_fulfillment_notification`, `_v2_or_none`, `order_created_image`, `v2_fulfillment_payload`, `SWEEP_SEND_TIMEOUT_SECONDS`, `TEMPLATE_NAME_OUT_FOR_DELIVERY`, `TEMPLATE_NAME_DELAYED` from `app.channels.shopify_webhook`; `customer_display_name`.
- Produces:

```python
@dataclass(frozen=True)
class TrackingTarget:
    fulfillment_gid: str
    order_gid: str
    tracking_number: str

@dataclass(frozen=True)
class Applied:
    status: str | None          # status stored after the write; None = not written / unknown gid
    notified: str | None        # message kind enqueued by THIS call, else None

async def send_status_message(
    c: Container, target: TrackingTarget, kind: str, tracking: Ad2shipTracking | None,
    *, order: Order | None = None,
) -> bool

async def apply_tracking_status(
    c: Container, target: TrackingTarget, tracking: Ad2shipTracking, *, now: datetime,
    live: bool = False,
) -> Applied
```

`send_status_message` returns True only when this call created a new outbound row (an existing row for the key, a cancelled/unmirrored order, no phone, or an un-buildable in-city payload all return False).

- [ ] **Step 1: Write the failing tests**

```python
"""apply_tracking_status: record the status, message once on the first fresh arrival."""

import json
from datetime import UTC, datetime, timedelta

import pytest

from app.admin.controls import AdminControls, save_controls
from app.core.transit_delay import ist_today
from app.deps import get_container, reset_container
from app.jobs.tracking_apply import TrackingTarget, apply_tracking_status, send_status_message
from tests.tracking_helpers import seed_fulfillment, tracking

NOW = datetime.now(UTC)
TODAY = ist_today(NOW)


@pytest.fixture(autouse=True)
async def _fresh(master_key: str, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("APP_MASTER_KEY", master_key)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    reset_container()
    await save_controls(get_container().config, AdminControls(send_mode="live"))
    yield
    reset_container()


@pytest.fixture
def sends(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    budgets: list[float] = []

    async def spy(c: object, outbound_id: int | None, timeout: float = 3.0) -> None:
        budgets.append(timeout)

    monkeypatch.setattr("app.channels.shopify_webhook.send_inline_outbound", spy)
    return budgets


def _target(n: int) -> TrackingTarget:
    return TrackingTarget(
        f"gid://shopify/Fulfillment/{n}", f"gid://shopify/Order/{n}", f"AWB{n}"
    )


def _payload(key: str) -> dict[str, object]:
    return json.loads(get_container().ingest.outbound[key].payload_json)  # type: ignore[attr-defined]


def _keys() -> list[str]:
    return list(get_container().ingest.outbound)  # type: ignore[attr-defined]


async def test_fresh_in_city_scan_is_stored_and_messaged_once(sends: list[float]) -> None:
    _, fgid = await seed_fulfillment(1, city="Surat")
    snap = tracking("in_transit", scan_on=TODAY, city="Surat Hub", expected="Dec 20, 2026")
    first = await apply_tracking_status(get_container(), _target(1), snap, now=NOW)
    assert (first.status, first.notified) == ("in_city", "fulfillment_in_city")
    payload = _payload(f"fulfillment_in_city:{fgid}")
    assert payload["template"] == "v2_in_city"
    assert payload["body_params"] == {  # type: ignore[comparison-overlap]
        "customer_name": "Suman B",
        "order_id": "tavas1",
        "city_name": "Surat",
        "delivery_date": "Dec 20, 2026",
    }
    assert payload["url_suffix"] == "AWB1"
    assert sends == [4.0]
    again = await apply_tracking_status(get_container(), _target(1), snap, now=NOW)
    assert (again.status, again.notified) == ("in_city", None)
    assert sends == [4.0] and len(_keys()) == 1


async def test_a_stale_scan_is_recorded_silently(sends: list[float]) -> None:
    await seed_fulfillment(2)
    snap = tracking("in_transit", scan_on=TODAY - timedelta(days=3), city="Surat")
    result = await apply_tracking_status(get_container(), _target(2), snap, now=NOW)
    assert (result.status, result.notified) == ("in_city", None)
    assert _keys() == [] and sends == []


async def test_a_missing_scan_date_is_not_fresh(sends: list[float]) -> None:
    await seed_fulfillment(3)
    result = await apply_tracking_status(
        get_container(), _target(3), tracking("out_for_delivery", scan_on=None), now=NOW
    )
    assert (result.status, result.notified) == ("out_for_delivery", None)
    assert _keys() == []


async def test_a_live_event_is_fresh_without_a_scan_date(sends: list[float]) -> None:
    _, fgid = await seed_fulfillment(4)
    result = await apply_tracking_status(
        get_container(), _target(4), tracking("out_for_delivery"), now=NOW, live=True
    )
    assert result.notified == "fulfillment_out_for_delivery"
    assert _payload(f"fulfillment_out_for_delivery:{fgid}")["template"] == "v2_out_for_delivery"


async def test_city_mismatch_sends_no_in_city_message(sends: list[float]) -> None:
    await seed_fulfillment(5, city="Surat")
    snap = tracking("in_transit", scan_on=TODAY, city="Mumbai")
    result = await apply_tracking_status(get_container(), _target(5), snap, now=NOW)
    assert (result.status, result.notified) == ("in_transit", None)
    assert _keys() == []


async def test_a_lower_status_is_held_and_sends_nothing(sends: list[float]) -> None:
    _, fgid = await seed_fulfillment(6, city="Surat")
    store = get_container().ingest
    await store.set_fulfillment_shipment_status(fgid, "out_for_delivery")
    snap = tracking("in_transit", scan_on=TODAY, city="Surat")
    result = await apply_tracking_status(get_container(), _target(6), snap, now=NOW)
    assert (result.status, result.notified) == ("out_for_delivery", None)
    assert _keys() == []


async def test_rto_message_carries_the_reason_in_both_languages(sends: list[float]) -> None:
    _, fgid = await seed_fulfillment(7)
    snap = tracking("rto_in_transit", scan_on=TODAY, remark="Customer refused to accept")
    result = await apply_tracking_status(get_container(), _target(7), snap, now=NOW)
    assert (result.status, result.notified) == ("rto", "fulfillment_rto")
    payload = _payload(f"fulfillment_rto:{fgid}")
    assert payload["template"] == "v2_rto"
    assert payload["body_params"]["rto_reason"] == "the delivery was refused"  # type: ignore[index]
    assert payload["body_params_hi"]["rto_reason"] == "डिलीवरी लेने से मना कर दिया गया"  # type: ignore[index]
    assert "url_suffix" not in payload


async def test_delivered_is_recorded_and_never_messaged(sends: list[float]) -> None:
    _, fgid = await seed_fulfillment(8)
    result = await apply_tracking_status(
        get_container(), _target(8), tracking("delivered", scan_on=TODAY), now=NOW
    )
    assert (result.status, result.notified) == ("delivered", None)
    assert _keys() == []


async def test_cancelled_order_gets_no_message(sends: list[float]) -> None:
    order_gid, _ = await seed_fulfillment(9)
    store = get_container().ingest
    from dataclasses import replace

    store.orders[order_gid] = replace(  # type: ignore[attr-defined]
        store.orders[order_gid],  # type: ignore[attr-defined]
        cancelled_at="2026-12-17T00:00:00Z",
    )
    result = await apply_tracking_status(
        get_container(), _target(9), tracking("rto", scan_on=TODAY), now=NOW
    )
    assert result.notified is None and _keys() == []


async def test_unreadable_status_anomaly_writes_nothing(sends: list[float]) -> None:
    _, fgid = await seed_fulfillment(10)
    result = await apply_tracking_status(
        get_container(), _target(10), tracking("failure", scan_on=TODAY), now=NOW
    )
    assert result.status is None and result.notified is None


async def test_send_status_message_skips_an_existing_row(sends: list[float]) -> None:
    await seed_fulfillment(11)
    snap = tracking("rto_in_transit", scan_on=TODAY)
    c = get_container()
    assert await send_status_message(c, _target(11), "fulfillment_rto", snap) is True
    assert await send_status_message(c, _target(11), "fulfillment_rto", snap) is False
```

- [ ] **Step 2: Run to verify it fails**

Run: `python -m pytest tests/test_tracking_apply.py -q`
Expected: FAIL (`ModuleNotFoundError: app.jobs.tracking_apply`).

- [ ] **Step 3: Implement**

```python
"""Record a fulfillment's current tracking status and message the customer on the first fresh
arrival at in_city / out_for_delivery / rto (spec 2026-12-18 section 4).

Shared by the hourly sweep and the delivery-confirm sweep. The Shopify webhook cannot import this
(jobs import channels), so it records its own instant status write and shares only the outbox
dedupe key, which is what guarantees one message per fulfillment and kind.

Safety: nothing here touches Shopify state. Sends go through the outbox, so `send_mode`, the
allowlist and the drain's stale guard apply. Logs carry gids and exception type names only."""

import logging
from dataclasses import dataclass
from datetime import datetime

from app.channels.shopify_orders import customer_display_name
from app.channels.shopify_webhook import (
    SWEEP_SEND_TIMEOUT_SECONDS,
    TEMPLATE_NAME_DELAYED,
    TEMPLATE_NAME_OUT_FOR_DELIVERY,
    _enqueue_and_send_fulfillment_notification,
    _v2_or_none,
    order_created_image,
    v2_fulfillment_payload,
)
from app.channels.v2_templates import (
    V2_DELAYED,
    V2_IN_CITY,
    V2_OUT_FOR_DELIVERY,
    V2_RTO,
    awb_for,
    delayed_params,
    in_city_params,
    out_for_delivery_params,
    rto_params,
)
from app.core.notify_guard import KIND_DELAYED, KIND_IN_CITY, KIND_OUT_FOR_DELIVERY, KIND_RTO
from app.core.phone import normalize_phone
from app.core.rto_reason import rto_reason
from app.core.tracking_status import MESSAGE_KIND_FOR_STATUS, derive_status, is_fresh
from app.core.transit_delay import ist_today
from app.deps import Container
from app.shopify.ad2ship import Ad2shipTracking
from app.shopify.models import Fulfillment, Order

logger = logging.getLogger("app.jobs.tracking_apply")

# v1 template names only matter for the v1 fallback envelope (out-for-delivery and delayed). The
# in-city and RTO templates exist only as v2, so their payload is never None when sent.
_TEMPLATE_FOR_KIND = {
    KIND_OUT_FOR_DELIVERY: TEMPLATE_NAME_OUT_FOR_DELIVERY,
    KIND_DELAYED: TEMPLATE_NAME_DELAYED,
    KIND_IN_CITY: V2_IN_CITY,
    KIND_RTO: V2_RTO,
}


@dataclass(frozen=True)
class TrackingTarget:
    fulfillment_gid: str
    order_gid: str
    tracking_number: str


@dataclass(frozen=True)
class Applied:
    status: str | None
    notified: str | None


async def _build_payload(
    c: Container,
    kind: str,
    order: Order,
    fulfillment: Fulfillment | None,
    awb: str | None,
    phone: str,
    name: str,
    tracking: Ad2shipTracking | None,
) -> dict[str, object] | None:
    if kind == KIND_RTO:
        scan_text = (tracking.last_scan_remark or tracking.last_scan) if tracking else None
        return await v2_fulfillment_payload(
            c,
            template=V2_RTO,
            phone_e164=phone,
            params=rto_params(name, order.name, rto_reason(scan_text)),
        )
    if awb is None:
        return None
    if kind == KIND_IN_CITY:
        city = order.customer.city if order.customer and order.customer.city else ""
        return await v2_fulfillment_payload(
            c,
            template=V2_IN_CITY,
            phone_e164=phone,
            params=in_city_params(
                name, order.name, city, tracking.expected_date if tracking else None
            ),
            awb=awb,
        )
    if kind == KIND_OUT_FOR_DELIVERY:
        return await v2_fulfillment_payload(
            c,
            template=V2_OUT_FOR_DELIVERY,
            phone_e164=phone,
            params=out_for_delivery_params(
                name,
                order.name,
                order.is_cod_by_gateway(),
                order.total.amount if order.total else "",
            ),
            awb=awb,
            header_image=True,
            image_url=await order_created_image(c, order.gid),
        )
    courier = (fulfillment.tracking_company if fulfillment else None) or ""
    return await v2_fulfillment_payload(
        c,
        template=V2_DELAYED,
        phone_e164=phone,
        params=delayed_params(name, order.name, courier),
        awb=awb,
    )


async def send_status_message(
    c: Container,
    target: TrackingTarget,
    kind: str,
    tracking: Ad2shipTracking | None,
    *,
    order: Order | None = None,
) -> bool:
    """Queue + send ONE proactive message. True only when this call created the outbox row."""
    key = f"{kind}:{target.fulfillment_gid}"
    if key in await c.ingest.find_outbound_by_dedupe_keys([key]):
        return False
    if order is None:
        order = await c.ingest.get_mirrored_order(target.order_gid)
    if order is None or order.is_cancelled():
        return False
    to = await c.ingest.get_mapping_phone(target.order_gid) or normalize_phone(order.best_phone())
    if to is None:
        logger.info("tracking message: no deliverable phone for %s", target.order_gid)
        return False
    name = customer_display_name(order)
    fulfillment = next((f for f in order.fulfillments if f.gid == target.fulfillment_gid), None)
    awb = awb_for(target.tracking_number, fulfillment.tracking_url if fulfillment else None)
    payload = await _v2_or_none(
        lambda: _build_payload(c, kind, order, fulfillment, awb, to, name, tracking), kind
    )
    if payload is None and kind in (KIND_IN_CITY, KIND_RTO):
        logger.info("tracking message: %s not built for %s", kind, target.fulfillment_gid)
        return False
    return await _enqueue_and_send_fulfillment_notification(
        c,
        order_gid=target.order_gid,
        dedupe_key=key,
        phone=to,
        template=_TEMPLATE_FOR_KIND[kind],
        body_params=[name, order.name],
        send_timeout=SWEEP_SEND_TIMEOUT_SECONDS,
        payload=payload,
    )


async def apply_tracking_status(
    c: Container,
    target: TrackingTarget,
    tracking: Ad2shipTracking,
    *,
    now: datetime,
    live: bool = False,
) -> Applied:
    order = await c.ingest.get_mirrored_order(target.order_gid)
    delivery_city = order.customer.city if order and order.customer else None
    status = derive_status(tracking, delivery_city)
    if status is None:
        return Applied(None, None)
    stored = await c.ingest.set_fulfillment_shipment_status(
        target.fulfillment_gid,
        status,
        tracking_city=tracking.current_city,
        tracking_hub=tracking.current_hub,
        last_scan=tracking.last_scan_remark or tracking.last_scan,
        expected_date=tracking.expected_date,
        checked_at=now,
    )
    kind = MESSAGE_KIND_FOR_STATUS.get(status)
    if stored != status or kind is None:
        return Applied(stored, None)
    if not (live or is_fresh(tracking.last_scan_on, ist_today(now))):
        return Applied(stored, None)
    sent = await send_status_message(c, target, kind, tracking, order=order)
    return Applied(stored, kind if sent else None)
```

Note: `delayed` keeps using `send_status_message` directly from the sweep (it is a condition, not a status).

- [ ] **Step 4: Run to verify it passes**

Run: `python -m pytest tests/test_tracking_apply.py -q`
Expected: PASS. If `get_container().ingest.orders` does not preserve `customer` for `get_mirrored_order`, the helper's direct `store.orders[...]` replace (Task 3) already covers the in-memory store.

- [ ] **Step 5: Lint, compliance grep, commit**

```bash
ruff check app/jobs/tracking_apply.py tests/test_tracking_apply.py && ruff format app/jobs/tracking_apply.py tests/test_tracking_apply.py && mypy app/jobs/tracking_apply.py
grep -nE "sk-[A-Za-z0-9]{20,}|AIza[0-9A-Za-z_-]{30,}|shpat_[A-Za-z0-9]{16,}|shpss_[A-Za-z0-9]{16,}|EAA[A-Za-z0-9]{40,}|api[_-]?key\s*=\s*['\"][^'\"]+" app/jobs/tracking_apply.py
git add app/jobs/tracking_apply.py tests/test_tracking_apply.py
git commit -m "feat(jobs): apply_tracking_status records the ladder and messages once on first fresh arrival

Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

Expected: grep prints nothing.

---

### Task 9: Hourly `tracking_sweep` replaces `proactive_shipping`

**Files:**
- Create: `app/jobs/tracking_sweep.py`
- Delete: `app/jobs/proactive_shipping.py`, `tests/test_proactive_shipping_job.py`
- Modify: `app/jobs/router.py` (import line 13, `JOBS` entry line 32), `tests/test_jobs_router.py` (any `proactive_shipping` reference)
- Test: `tests/test_tracking_sweep_job.py`

**Interfaces:**
- Consumes: `apply_tracking_status`, `send_status_message`, `TrackingTarget` (Task 8); `find_transit_candidates` (Task 3); `fetch_tracking`; `is_delayed_in_transit`, `ist_today`; `load_controls`.
- Produces: `async def run_tracking_sweep(c: Container) -> dict[str, Any]` returning counts `checked, in_city, out_for_delivery, rto, delayed, settled, unreadable, errors, skipped`; job key `tracking_sweep` in `JOBS`; constants `_BATCH_LIMIT = 500`, `_LOOKBACK = timedelta(days=15)`, `_RECHECK_AFTER = timedelta(minutes=50)`, `_CONCURRENCY = 8`, `_TIME_BUDGET_SECONDS = 120.0`.

- [ ] **Step 1: Write the failing tests**

```python
"""tracking_sweep: hourly ad2ship poll that drives in-city, out-for-delivery, delayed and RTO."""

import json
from datetime import UTC, datetime, timedelta

import pytest

from app.admin.controls import AdminControls, save_controls
from app.core.transit_delay import ist_today
from app.deps import get_container, reset_container
from app.jobs import tracking_sweep
from app.jobs.tracking_sweep import run_tracking_sweep
from app.shopify.ad2ship import Ad2shipTracking
from tests.tracking_helpers import seed_fulfillment, tracking

NOW = datetime.now(UTC)
TODAY = ist_today(NOW)


@pytest.fixture(autouse=True)
async def _fresh(master_key: str, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("APP_MASTER_KEY", master_key)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    reset_container()
    await save_controls(get_container().config, AdminControls(send_mode="live"))
    yield
    reset_container()


@pytest.fixture
def sends(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    budgets: list[float] = []

    async def spy(c: object, outbound_id: int | None, timeout: float = 3.0) -> None:
        budgets.append(timeout)

    monkeypatch.setattr("app.channels.shopify_webhook.send_inline_outbound", spy)
    return budgets


def _ad2ship(
    monkeypatch: pytest.MonkeyPatch, by_awb: dict[str, Ad2shipTracking | None]
) -> list[str]:
    fetched: list[str] = []

    async def fake_fetch(http: object, awb: str, *, timeout: float = 4.0) -> Ad2shipTracking | None:
        fetched.append(awb)
        return by_awb.get(awb)

    monkeypatch.setattr("app.jobs.tracking_sweep.fetch_tracking", fake_fetch)
    return fetched


def _keys() -> list[str]:
    return sorted(get_container().ingest.outbound)  # type: ignore[attr-defined]


def _payload(key: str) -> dict[str, object]:
    return json.loads(get_container().ingest.outbound[key].payload_json)  # type: ignore[attr-defined]


async def test_runs_without_any_switch(monkeypatch: pytest.MonkeyPatch, sends: list[float]) -> None:
    _, fgid = await seed_fulfillment(2001)
    _ad2ship(monkeypatch, {"AWB2001": tracking("out_for_delivery", scan_on=TODAY)})
    result = await run_tracking_sweep(get_container())
    assert result["out_for_delivery"] == 1
    assert _payload(f"fulfillment_out_for_delivery:{fgid}")["template"] == "v2_out_for_delivery"


async def test_in_city_then_out_for_delivery_each_message_once(
    monkeypatch: pytest.MonkeyPatch, sends: list[float]
) -> None:
    _, fgid = await seed_fulfillment(2002, city="Surat")
    by_awb = {"AWB2002": tracking("in_transit", scan_on=TODAY, city="Surat Hub")}
    _ad2ship(monkeypatch, by_awb)
    c = get_container()
    assert (await run_tracking_sweep(c))["in_city"] == 1
    # Re-check is gated by the 50 minute window: age the stored check, then sweep again.
    by_awb["AWB2002"] = tracking("out_for_delivery", scan_on=TODAY, city="Surat")
    await c.ingest.set_fulfillment_shipment_status(
        fgid, "in_city", checked_at=NOW - timedelta(hours=2)
    )
    assert (await run_tracking_sweep(c))["out_for_delivery"] == 1
    assert _keys() == [
        f"fulfillment_in_city:{fgid}",
        f"fulfillment_out_for_delivery:{fgid}",
    ]


async def test_a_recently_checked_parcel_is_not_fetched_again(
    monkeypatch: pytest.MonkeyPatch, sends: list[float]
) -> None:
    await seed_fulfillment(2003)
    fetched = _ad2ship(monkeypatch, {"AWB2003": tracking("in_transit", scan_on=TODAY)})
    c = get_container()
    await run_tracking_sweep(c)
    again = await run_tracking_sweep(c)
    assert fetched == ["AWB2003"] and again["checked"] == 0


async def test_rto_is_messaged_and_recorded(
    monkeypatch: pytest.MonkeyPatch, sends: list[float]
) -> None:
    _, fgid = await seed_fulfillment(2004)
    _ad2ship(
        monkeypatch,
        {"AWB2004": tracking("rto_in_transit", scan_on=TODAY, remark="Address not found")},
    )
    result = await run_tracking_sweep(get_container())
    assert result["rto"] == 1 and result["settled"] == 1
    assert _payload(f"fulfillment_rto:{fgid}")["body_params"]["rto_reason"] == (  # type: ignore[index]
        "the address could not be found"
    )
    state = await get_container().ingest.get_fulfillment_notify_state(fgid)
    assert state is not None and state.shipment_status == "rto"


async def test_delivered_is_recorded_and_never_messaged(
    monkeypatch: pytest.MonkeyPatch, sends: list[float]
) -> None:
    _, fgid = await seed_fulfillment(2005)
    _ad2ship(monkeypatch, {"AWB2005": tracking("delivered", scan_on=TODAY)})
    result = await run_tracking_sweep(get_container())
    assert result["settled"] == 1 and _keys() == [] and sends == []


async def test_old_events_are_recorded_silently_on_the_first_run(
    monkeypatch: pytest.MonkeyPatch, sends: list[float]
) -> None:
    await seed_fulfillment(2006)
    await seed_fulfillment(2007)
    _ad2ship(
        monkeypatch,
        {
            "AWB2006": tracking("out_for_delivery", scan_on=TODAY - timedelta(days=6)),
            "AWB2007": tracking("rto_in_transit", scan_on=TODAY - timedelta(days=20)),
        },
    )
    result = await run_tracking_sweep(get_container())
    assert result["out_for_delivery"] == 0 and result["rto"] == 0
    assert _keys() == [] and sends == []


async def test_no_scan_for_n_days_sends_the_delayed_message_once(
    monkeypatch: pytest.MonkeyPatch, sends: list[float]
) -> None:
    _, fgid = await seed_fulfillment(2008)
    _ad2ship(monkeypatch, {"AWB2008": tracking("in_transit", scan_on=TODAY - timedelta(days=3))})
    c = get_container()
    assert (await run_tracking_sweep(c))["delayed"] == 1
    assert _payload(f"fulfillment_delayed_in_transit:{fgid}")["template"] == "v2_delayed"
    await c.ingest.set_fulfillment_shipment_status(
        fgid, "in_transit", checked_at=NOW - timedelta(hours=2)
    )
    assert (await run_tracking_sweep(c))["delayed"] == 0  # same key: no second message
    assert sends == [4.0]


async def test_a_fresh_scan_is_not_delayed(
    monkeypatch: pytest.MonkeyPatch, sends: list[float]
) -> None:
    await seed_fulfillment(2009)
    _ad2ship(monkeypatch, {"AWB2009": tracking("in_transit", scan_on=TODAY)})
    result = await run_tracking_sweep(get_container())
    assert result["delayed"] == 0 and sends == []


async def test_unreadable_tracking_sends_nothing(
    monkeypatch: pytest.MonkeyPatch, sends: list[float]
) -> None:
    await seed_fulfillment(2010)
    _ad2ship(monkeypatch, {"AWB2010": None})
    result = await run_tracking_sweep(get_container())
    assert result["unreadable"] == 1 and sends == []


async def test_one_failing_row_does_not_stop_the_run(
    monkeypatch: pytest.MonkeyPatch, sends: list[float]
) -> None:
    await seed_fulfillment(2011)
    await seed_fulfillment(2012)

    async def flaky(http: object, awb: str, *, timeout: float = 4.0) -> Ad2shipTracking | None:
        if awb == "AWB2011":
            raise RuntimeError("boom")
        return tracking("out_for_delivery", scan_on=TODAY)

    monkeypatch.setattr("app.jobs.tracking_sweep.fetch_tracking", flaky)
    result = await run_tracking_sweep(get_container())
    assert result["errors"] == 1 and result["out_for_delivery"] == 1


async def test_rows_past_the_time_budget_roll_into_the_next_run(
    monkeypatch: pytest.MonkeyPatch, sends: list[float]
) -> None:
    await seed_fulfillment(2013)
    await seed_fulfillment(2014)
    fetched = _ad2ship(
        monkeypatch,
        {
            "AWB2013": tracking("in_transit", scan_on=TODAY),
            "AWB2014": tracking("in_transit", scan_on=TODAY),
        },
    )
    monkeypatch.setattr(tracking_sweep, "_TIME_BUDGET_SECONDS", 0.0)
    result = await run_tracking_sweep(get_container())
    assert result["skipped"] == 2 and result["checked"] == 2 and fetched == []
    monkeypatch.setattr(tracking_sweep, "_TIME_BUDGET_SECONDS", 120.0)
    again = await run_tracking_sweep(get_container())
    assert again["skipped"] == 0 and sorted(fetched) == ["AWB2013", "AWB2014"]


async def test_send_mode_off_keeps_the_row_queued(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await save_controls(get_container().config, AdminControls(send_mode="off"))
    _, fgid = await seed_fulfillment(2015)
    _ad2ship(monkeypatch, {"AWB2015": tracking("out_for_delivery", scan_on=TODAY)})
    await run_tracking_sweep(get_container())
    meta = get_container().ingest._outbound_meta  # type: ignore[attr-defined]
    assert meta[f"fulfillment_out_for_delivery:{fgid}"].state == "queued"
```

(The `send_mode=off` test relies on the real inline-send path, so it intentionally does NOT use the `sends` spy fixture.)

- [ ] **Step 2: Run to verify it fails**

Run: `python -m pytest tests/test_tracking_sweep_job.py -q`
Expected: FAIL (`ModuleNotFoundError: app.jobs.tracking_sweep`).

- [ ] **Step 3: Implement**

```python
"""Hourly tracking sweep (spec 2026-12-18): polls ad2ship for every shipped, not-yet-final parcel,
records its current status on the forward-only ladder and sends the in-city, out-for-delivery and
RTO messages on first fresh arrival, plus the delayed message when no courier scan for N days.

Replaces proactive_shipping. No owner switch: `send_mode`, the allowlist and the drain's stale
guard still apply to every send (they go through the outbox). Delivered parcels are recorded and
never messaged here (the delivery-confirm flow owns that message). Nothing touches Shopify state.
One row's failure never aborts the run. Logs carry gids and exception type names only."""

import asyncio
import logging
import time
import traceback
from datetime import UTC, datetime, timedelta
from typing import Any

from app.admin.controls import load_controls
from app.core.notify_guard import KIND_DELAYED
from app.core.transit_delay import is_delayed_in_transit, ist_today
from app.deps import Container
from app.jobs.tracking_apply import TrackingTarget, apply_tracking_status, send_status_message
from app.shopify.ad2ship import fetch_tracking
from app.shopify.models import TERMINAL_SHIPMENT_STATES
from app.store.base import TransitCandidate

logger = logging.getLogger("app.jobs.tracking_sweep")

# 100-500 parcels in flight: 8 parallel fetches (4 s cap each) finish a full pass well inside the
# time budget; rows not reached stay oldest-checked and go first next hour.
_BATCH_LIMIT = 500
_CONCURRENCY = 8
_TIME_BUDGET_SECONDS = 120.0
# Shipments older than this are left alone (p95 transit is 8 days).
_LOOKBACK = timedelta(days=15)
# Re-check at most every 50 minutes, so a late hourly cron tick never skips a parcel.
_RECHECK_AFTER = timedelta(minutes=50)


def _log_row_failure(fulfillment_gid: str, exc: BaseException) -> None:
    frames = traceback.extract_tb(exc.__traceback__)
    location = f"{frames[-1].filename}:{frames[-1].lineno}" if frames else "unknown"
    logger.error(
        "tracking sweep: row failed gid=%s type=%s at=%s",
        fulfillment_gid,
        type(exc).__name__,
        location,
    )


async def _check_one(
    c: Container, cand: TransitCandidate, now: datetime, delayed_days: int
) -> dict[str, int]:
    tracking = await fetch_tracking(c.http, cand.tracking_number)
    if tracking is None:
        return {"unreadable": 1}
    target = TrackingTarget(cand.fulfillment_gid, cand.order_gid, cand.tracking_number)
    applied = await apply_tracking_status(c, target, tracking, now=now)
    counts: dict[str, int] = {}
    if applied.notified is not None:
        counts[_COUNT_KEY[applied.notified]] = 1
    if applied.status in TERMINAL_SHIPMENT_STATES:
        counts["settled"] = 1
    elif is_delayed_in_transit(
        tracking.status, tracking.last_scan_on, ist_today(now), delayed_days
    ) and await send_status_message(c, target, KIND_DELAYED, tracking):
        counts["delayed"] = 1
    return counts


_COUNT_KEY = {
    "fulfillment_in_city": "in_city",
    "fulfillment_out_for_delivery": "out_for_delivery",
    "fulfillment_rto": "rto",
}


async def run_tracking_sweep(c: Container) -> dict[str, Any]:
    controls = await load_controls(c.config)
    now = datetime.now(UTC)
    candidates = await c.ingest.find_transit_candidates(
        shipped_after=now - _LOOKBACK,
        checked_before=now - _RECHECK_AFTER,
        limit=_BATCH_LIMIT,
    )
    totals = {
        "in_city": 0,
        "out_for_delivery": 0,
        "rto": 0,
        "delayed": 0,
        "settled": 0,
        "unreadable": 0,
        "errors": 0,
        "skipped": 0,
    }
    deadline = time.monotonic() + _TIME_BUDGET_SECONDS
    gate = asyncio.Semaphore(_CONCURRENCY)

    async def worker(cand: TransitCandidate) -> None:
        async with gate:
            if time.monotonic() >= deadline:
                totals["skipped"] += 1
                return
            try:
                for key, n in (await _check_one(c, cand, now, controls.delayed_transit_days)).items():
                    totals[key] += n
            except Exception as exc:  # noqa: BLE001 - one row never fails the run (see reconcile)
                totals["errors"] += 1
                _log_row_failure(cand.fulfillment_gid, exc)

    await asyncio.gather(*(worker(cand) for cand in candidates))
    return {"checked": len(candidates), **totals}
```

Then in `app/jobs/router.py`: replace `from app.jobs.proactive_shipping import run_proactive_shipping` with `from app.jobs.tracking_sweep import run_tracking_sweep`, and the `JOBS` entry `"proactive_shipping": run_proactive_shipping,` with `"tracking_sweep": run_tracking_sweep,` (keep alphabetical-ish import order for ruff `I`). Delete `app/jobs/proactive_shipping.py` and `tests/test_proactive_shipping_job.py` with `git rm`. Fix any `proactive_shipping` reference in `tests/test_jobs_router.py` (`grep -n proactive tests/test_jobs_router.py`).

- [ ] **Step 4: Run to verify it passes**

Run: `python -m pytest tests/test_tracking_sweep_job.py tests/test_jobs_router.py -q`
Expected: PASS.

- [ ] **Step 5: Lint, compliance grep, commit**

```bash
git rm app/jobs/proactive_shipping.py tests/test_proactive_shipping_job.py
ruff check app/jobs tests/test_tracking_sweep_job.py tests/test_jobs_router.py && ruff format app/jobs/tracking_sweep.py app/jobs/router.py tests/test_tracking_sweep_job.py && mypy app
grep -nE "sk-[A-Za-z0-9]{20,}|AIza[0-9A-Za-z_-]{30,}|shpat_[A-Za-z0-9]{16,}|shpss_[A-Za-z0-9]{16,}|EAA[A-Za-z0-9]{40,}|api[_-]?key\s*=\s*['\"][^'\"]+" app/jobs/tracking_sweep.py
git add -A app/jobs tests
git commit -m "feat(jobs): hourly tracking_sweep drives in-city, out-for-delivery, delayed and RTO; replaces proactive_shipping

Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

Expected: grep prints nothing.

---

### Task 10: Shopify webhook: instant status write, no switch

**Files:**
- Modify: `app/channels/shopify_webhook.py` (docstring ~193-197; `_proactive_enabled` ~322-329; OFD block ~265; constants comment ~86)
- Modify tests: `tests/test_shopify_webhook.py` (lines ~1473, 1488-1498, 1505, 1656, 1676, 1699, 1757)

**Interfaces:**
- Produces: a signed `fulfillments/update` with `shipment_status == "out_for_delivery"` (a) records `out_for_delivery` on the ladder immediately and (b) queues `fulfillment_out_for_delivery:{gid}` unconditionally (still not for a cancelled order, still queued not inline). `_proactive_enabled` is deleted.

- [ ] **Step 1: Update the tests first**

In `tests/test_shopify_webhook.py`:
1. Delete every `await ...config.set_plain("proactive_shipping", "on")` line (lines ~1473, 1505, 1656, 1676, 1699, 1757).
2. Delete `test_out_for_delivery_is_not_queued_while_the_switch_is_off` (it asserts the removed switch). Rename `test_out_for_delivery_is_queued_not_sent_inline_when_enabled` to `test_out_for_delivery_is_queued_not_sent_inline`.
3. Add:

```python
async def test_out_for_delivery_event_records_the_status_instantly() -> None:
    order_gid, fgid = "gid://shopify/Order/610", "gid://shopify/Fulfillment/610"
    body = json.dumps(payload(order_gid)).encode()
    await post(body, headers(body, webhook_id="wh-o-610"))
    await _ofd_event(order_gid, fgid, "wh-f-610")
    state = await get_container().ingest.get_fulfillment_notify_state(fgid)
    assert state is not None and state.shipment_status == "out_for_delivery"


async def test_out_for_delivery_status_is_recorded_even_for_a_cancelled_order() -> None:
    order_gid, fgid = "gid://shopify/Order/611", "gid://shopify/Fulfillment/611"
    body = json.dumps(payload(order_gid)).encode()
    await post(body, headers(body, webhook_id="wh-o-611"))
    store = get_container().ingest
    store.orders[order_gid] = replace(  # type: ignore[attr-defined]
        store.orders[order_gid], cancelled_at="2026-12-09T00:00:00Z"  # type: ignore[attr-defined]
    )
    await _ofd_event(order_gid, fgid, "wh-f-611")
    state = await store.get_fulfillment_notify_state(fgid)
    assert state is not None and state.shipment_status == "out_for_delivery"
    assert f"fulfillment_out_for_delivery:{fgid}" not in store.outbound  # type: ignore[attr-defined]
```

- [ ] **Step 2: Run to verify the new tests fail**

Run: `python -m pytest tests/test_shopify_webhook.py -q -k "out_for_delivery"`
Expected: FAIL (the queue test: no row without the switch; status tests: status is None).

- [ ] **Step 3: Implement**

In `app/channels/shopify_webhook.py`:
1. Add a best-effort writer next to `_log_notify_failure`:

```python
async def _record_live_status(c: Container, fulfillment_gid: str, status: str) -> None:
    """Instant status write from a live Shopify event (the hourly sweep is the backstop). Never
    raises past the ack; no checked_at, because that column means "ad2ship last polled"."""
    try:
        await c.ingest.set_fulfillment_shipment_status(fulfillment_gid, status)
    except Exception as exc:
        logger.warning("live status write failed: type=%s", type(exc).__name__)
```

2. At the top of `_notify_fulfillment_events` body (right after `if not is_shipped and not is_delivered and not is_out_for_delivery: return`), add:

```python
    if is_out_for_delivery:
        await _record_live_status(c, fulfillment.gid, "out_for_delivery")
```

3. Change the OFD condition to `if is_out_for_delivery and not order.is_cancelled():` and delete `_proactive_enabled` entirely.
4. Update the docstring paragraph ("ONLY when the proactive switch is on and ...") to: "it records the status on the ladder immediately and queues the order_out_for_delivery template (dedupe key per fulfillment) unless the order is cancelled; QUEUED not sent inline (the drain's stale guard re-checks the order) ...". Update the comment at line ~86 to say the sweep budget is shared by `delivery_confirm` and `tracking_sweep`.

- [ ] **Step 4: Run the webhook suite**

Run: `python -m pytest tests/test_shopify_webhook.py tests/test_fulfillment_send_budgets.py -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
ruff check app/channels/shopify_webhook.py tests/test_shopify_webhook.py && ruff format app/channels/shopify_webhook.py tests/test_shopify_webhook.py && mypy app/channels/shopify_webhook.py
git add app/channels/shopify_webhook.py tests/test_shopify_webhook.py
git commit -m "feat(channels): webhook records out-for-delivery instantly and queues without a switch

Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

---

### Task 11: delivery_confirm sends the RTO message

**Files:**
- Modify: `app/jobs/delivery_confirm.py` (the `elif tracking is not None and tracking.is_rto():` branch ~179-191; module docstring line ~17)
- Modify tests: `tests/test_delivery_confirm_job.py` (the existing RTO test)

**Interfaces:**
- Consumes: `apply_tracking_status`, `TrackingTarget` (Task 8).
- Produces: when a parked "delivered" row is found to be an RTO via ad2ship, the row state becomes `rto`, the status `rto` is recorded and the `fulfillment_rto:{gid}` message is queued once if the scan is fresh. The `order_delivered` message is still never sent for it.

- [ ] **Step 1: Write the failing test**

Look at the existing ad2ship-RTO test in `tests/test_delivery_confirm_job.py` (`grep -n "rto" tests/test_delivery_confirm_job.py`); extend its seeded tracking so `last_scan_on` is today (use `tracking("rto_delivered", scan_on=ist_today(datetime.now(UTC)), remark="Customer refused")` from `tests/tracking_helpers.py`) and add assertions in a new test copying its setup:

```python
async def test_rto_found_by_ad2ship_also_messages_the_customer_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Arrange exactly like the existing ad2ship-RTO test, but with a fresh scan date.
    ...  # reuse that test's seeding helper and fetch_tracking monkeypatch
    result = await run_delivery_confirm(get_container())
    assert result["rto"] == 1
    key = f"fulfillment_rto:{FGID}"
    payload = json.loads(get_container().ingest.outbound[key].payload_json)  # type: ignore[attr-defined]
    assert payload["template"] == "v2_rto"
    assert not any(k.startswith("fulfillment_delivered:") for k in get_container().ingest.outbound)  # type: ignore[attr-defined]
    await run_delivery_confirm(get_container())
    assert len([k for k in get_container().ingest.outbound if k == key]) == 1  # type: ignore[attr-defined]
```

Fill the `...` by copying the arrange block of the existing RTO test verbatim (the plan cannot restate it because its seed helper names are local to that file); the assertions above are the new behaviour. Also patch `app.channels.shopify_webhook.send_inline_outbound` with a no-op spy like Task 8's `sends` fixture so no real send is attempted.

- [ ] **Step 2: Run to verify it fails**

Run: `python -m pytest tests/test_delivery_confirm_job.py -q -k rto`
Expected: FAIL (no `fulfillment_rto:` row).

- [ ] **Step 3: Implement**

In the `elif tracking is not None and tracking.is_rto():` branch, keep the `set_delivery_confirmation_state(..., "rto")` call and replace the direct `c.ingest.set_fulfillment_shipment_status(... "rto" ...)` call with:

```python
                await apply_tracking_status(
                    c,
                    TrackingTarget(row.fulfillment_gid, row.order_gid, awb or ""),
                    tracking,
                    now=now,
                )
```

(`apply_tracking_status` writes the same snapshot, derives `rto`, and messages once when the scan is fresh.) Add `from app.jobs.tracking_apply import TrackingTarget, apply_tracking_status`. Update the module docstring: an RTO is recorded and the customer is sent the RTO message (never the delivered message).

- [ ] **Step 4: Run to verify it passes**

Run: `python -m pytest tests/test_delivery_confirm_job.py tests/test_tracking_apply.py -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
ruff check app/jobs/delivery_confirm.py tests/test_delivery_confirm_job.py && ruff format app/jobs/delivery_confirm.py tests/test_delivery_confirm_job.py && mypy app/jobs/delivery_confirm.py
git add app/jobs/delivery_confirm.py tests/test_delivery_confirm_job.py
git commit -m "feat(jobs): delivery_confirm sends the RTO message for a parked delivered-looking RTO

Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

Known accepted gap (record in the registry in Task 15): an RTO whose `rto` status was already stored by the order-tracking agent before `delivery_confirm` ran (the early `shipment_status == "rto"` branch) is marked `rto` but not messaged, because there is no scan date to apply the freshness rule to.

---

### Task 12: Remove the `proactive_shipping` control

**Files:**
- Modify: `app/admin/controls.py` (line ~85 field, ~148 key), `app/admin/static/admin.js` (lines ~320, ~360), `app/admin/static/index.html` (the `c-proactive` field block ~191), `app/core/order_actions.py` (comment ~379)
- Modify tests: `tests/admin/test_controls.py` (~29-40, ~103), `tests/admin/test_controls_ui_fields.py` (~11)

**Interfaces:**
- Produces: `AdminControls` has no `proactive_shipping`; `delayed_transit_days` stays; the admin page has no "Proactive shipping messages" selector; no `proactive_shipping` string remains in `app/` or `tests/` (a stale stored `app_config` key is harmless and ignored).

- [ ] **Step 1: Update the tests first**

1. `tests/admin/test_controls.py`: rewrite `test_proactive_controls_default_off_and_validate` as `test_delayed_transit_days_default_and_validate`: assert the default `delayed_transit_days == 3`, that a PUT with `delayed_transit_days: 4` round-trips, and that `delayed_transit_days: 1` and `: 11` are rejected (422). Remove `"proactive_shipping": "on"` from the payload at line ~103.
2. `tests/admin/test_controls_ui_fields.py`: delete the `("c-proactive", "proactive_shipping")` tuple.
3. Add to `tests/admin/test_controls.py`:

```python
def test_controls_no_longer_expose_proactive_shipping(client: TestClient) -> None:
    login(client)
    assert "proactive_shipping" not in client.get("/admin/controls").json()
```

(Use the same `login` helper and URL the neighbouring tests use; check `grep -n "def login\|/admin/controls" tests/admin/test_controls.py`.)

- [ ] **Step 2: Run to verify it fails**

Run: `python -m pytest tests/admin/test_controls.py tests/admin/test_controls_ui_fields.py -q`
Expected: FAIL (`proactive_shipping` still exposed).

- [ ] **Step 3: Implement**

Remove the `proactive_shipping` field (and update its comment to cover only `delayed_transit_days`: "N days without a courier scan before the delayed message"), remove it from `_STR_KEYS`, delete the `el("c-proactive")` lines in `admin.js` and the whole `<div class="field">` for `c-proactive` in `index.html`, and reword the `order_actions.py` comment at ~379 so it no longer mentions the proactive switch (read the surrounding lines: the comment explains the drain re-check of the size_change switch, keep that meaning). If `AdminControls` forbids extra fields, confirm a PUT from a stale browser tab still saves (`model_config`); if it forbids, set `extra="ignore"` only if the existing tests allow it, otherwise leave and note in the report.

- [ ] **Step 4: Full-suite check for stragglers**

Run: `grep -rn "proactive_shipping" app tests ../docs/memory ; python -m pytest -q`
Expected: the grep shows only the registry/learning docs (handled in Task 15); the suite passes.

- [ ] **Step 5: Commit**

```bash
ruff check app tests && mypy app
git add -A app tests
git commit -m "refactor(admin): remove the proactive_shipping control; delayed_transit_days stays

Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

---

### Task 13: Admin chat panel shows the tracking status

**Files:**
- Create: `app/admin/static/tracking_label.js`, `tests/admin/test_tracking_label_js.py`
- Modify: `app/admin/router.py` (`_order_summary`, ~line 1020-1035), `app/admin/static/chats.js` (`renderOrderDetail`, ~453-471), `app/admin/static/chats.html` (script tag), `tests/admin/test_views.py` (one new assertion test)

**Interfaces:**
- Produces: each order summary gains `"fulfillments": [{"courier", "tracking_number", "shipment_status", "tracking_checked_at"}]`; `tracking_label.js` exports `trackingStatusLabel(f)` and `relativeTime(iso, nowMs)`; the card shows "Payment status", then per fulfillment "Tracking status" and "Last checked".

- [ ] **Step 1: Write the failing tests**

`tests/admin/test_tracking_label_js.py` (same harness style as `test_wa_format_js.py`):

```python
import json
import shutil
import subprocess
from pathlib import Path

import pytest

STATIC = Path(__file__).resolve().parents[2] / "app" / "admin" / "static"
LABELS = STATIC / "tracking_label.js"
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node not installed")

RUNNER = """
const t = require(process.argv[1]);
let s = ""; process.stdin.on("data", d => s += d).on("end", () => {
  const job = JSON.parse(s);
  console.log(JSON.stringify(job.items.map(i =>
    job.op === "label" ? t.trackingStatusLabel(i) : t.relativeTime(i[0], i[1]))));
});
"""


def _run(op: str, items: list[object]) -> list[str]:
    proc = subprocess.run(
        [NODE, "-e", RUNNER, str(LABELS)],
        input=json.dumps({"op": op, "items": items}),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


@needs_node
def test_status_labels() -> None:
    items = [
        {"shipment_status": "in_transit", "tracking_number": "A"},
        {"shipment_status": "in_city", "tracking_number": "A"},
        {"shipment_status": "out_for_delivery", "tracking_number": "A"},
        {"shipment_status": "delivered", "tracking_number": "A"},
        {"shipment_status": "rto", "tracking_number": "A"},
        {"shipment_status": None, "tracking_number": "A"},
        {"shipment_status": None, "tracking_number": None},
        {"shipment_status": "weird", "tracking_number": "A"},
    ]
    assert _run("label", items) == [
        "In transit",
        "In your city",
        "Out for delivery",
        "Delivered",
        "Returned (RTO)",
        "Dispatched",
        "-",
        "In transit",
    ]


@needs_node
def test_relative_time() -> None:
    now = 1_800_000_000_000
    iso = lambda ms: __import__("datetime").datetime.fromtimestamp(  # noqa: E731
        ms / 1000, __import__("datetime").UTC
    ).isoformat()
    cases = [
        [iso(now - 30_000), now],
        [iso(now - 40 * 60_000), now],
        [iso(now - 5 * 3_600_000), now],
        [iso(now - 3 * 86_400_000), now],
        [None, now],
    ]
    assert _run("rel", cases) == ["just now", "40 min ago", "5 h ago", "3 d ago", "never"]
```

Add to `tests/admin/test_views.py` (next to `test_conversation_thread_includes_order_summary`) a test that mirrors an order plus a fulfillment with `shipment_status` set via `set_fulfillment_shipment_status`, calls the thread endpoint, and asserts `summary["fulfillments"] == [{"courier": "Delhivery", "tracking_number": "AWB1", "shipment_status": "in_city", "tracking_checked_at": ...}]` (use `ANY`-style: assert the first three keys exactly and that `tracking_checked_at` is a non-empty string). Seed with the same `order_from_webhook_payload` + `upsert_fulfillment` pattern used nearby.

- [ ] **Step 2: Run to verify they fail**

Run: `python -m pytest tests/admin/test_tracking_label_js.py tests/admin/test_views.py -q -k "tracking or summary"`
Expected: FAIL (no `tracking_label.js`; no `fulfillments` key).

- [ ] **Step 3: Implement**

`app/admin/static/tracking_label.js`:

```javascript
(function (root) {
  const LABELS = {
    in_transit: "In transit",
    picked_up: "In transit",
    in_city: "In your city",
    out_for_delivery: "Out for delivery",
    attempted_delivery: "Delivery attempted",
    delivered: "Delivered",
    rto: "Returned (RTO)",
    failure: "Delivery failed",
    cancelled: "Cancelled",
    undelivered: "Undelivered",
  };

  function trackingStatusLabel(f) {
    if (f.shipment_status) return LABELS[f.shipment_status] || "In transit";
    return f.tracking_number ? "Dispatched" : "-";
  }

  function relativeTime(iso, nowMs) {
    if (!iso) return "never";
    const ms = nowMs - new Date(iso).getTime();
    if (!(ms >= 0)) return "just now";
    const min = Math.floor(ms / 60000);
    if (min < 1) return "just now";
    if (min < 60) return min + " min ago";
    const hours = Math.floor(min / 60);
    if (hours < 24) return hours + " h ago";
    return Math.floor(hours / 24) + " d ago";
  }

  const api = { trackingStatusLabel, relativeTime };
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  else root.TrackingLabel = api;
})(typeof window !== "undefined" ? window : globalThis);
```

`app/admin/router.py` `_order_summary`: add to the returned dict

```python
        "fulfillments": [
            {
                "courier": f.tracking_company,
                "tracking_number": f.tracking_number,
                "shipment_status": f.shipment_status,
                "tracking_checked_at": f.tracking_checked_at,
            }
            for f in order.fulfillments
        ],
```

`chats.html`: add `<script src="tracking_label.js"></script>` immediately before the `chats.js` script tag (match how `wa_format.js` is referenced). `chats.js` `renderOrderDetail`: change `["Status", order.financial_status || "-"]` to `["Payment status", order.financial_status || "-"]`, and after the `fields` array literal append per-fulfillment rows:

```javascript
  const parcels = order.fulfillments || [];
  parcels.forEach((f, i) => {
    const suffix = parcels.length > 1 ? " (" + (i + 1) + ")" : "";
    fields.push(["Tracking status" + suffix, TrackingLabel.trackingStatusLabel(f)]);
    fields.push(["Last checked" + suffix, TrackingLabel.relativeTime(f.tracking_checked_at, Date.now())]);
  });
```

Check `tests/admin/test_static_mount.py` for a list of static files that must be served and add `tracking_label.js` if such a list exists. Render the page in a browser against a seeded thread (golden path: a COD order with one fulfillment in `in_city`; edge: no fulfillment shows no tracking rows; two fulfillments show "(1)"/"(2)") before reporting done.

- [ ] **Step 4: Run to verify it passes**

Run: `python -m pytest tests/admin -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
ruff check app tests && mypy app
git add app/admin tests/admin
git commit -m "feat(admin): chat panel shows tracking status and last checked per parcel

Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

---

### Task 14: Hourly cron workflow

**Files:**
- Create: `.github/workflows/cron-tracking-sweep.yml`
- Test: `tests/test_jobs_router.py` (job registered)

**Interfaces:**
- Produces: a GitHub Actions workflow calling `POST /internal/jobs/tracking_sweep` hourly with `X-Cron-Secret: ${{ secrets.CRON_SECRET }}` (same secret `cron-reminders.yml` uses), failing the run on any non-200.

- [ ] **Step 1: Write the failing test**

Add to `tests/test_jobs_router.py`:

```python
def test_tracking_sweep_is_registered_and_proactive_shipping_is_gone() -> None:
    from app.jobs.router import JOBS

    assert "tracking_sweep" in JOBS
    assert "proactive_shipping" not in JOBS
```

(Already green after Task 9; keep it as the regression guard. If it passes immediately, that is expected: this task's deliverable is the workflow file.)

- [ ] **Step 2: Create the workflow**

```yaml
name: cron-tracking-sweep

on:
  schedule:
    # Every hour at :20, after the outbox drain (:00/:05 ticks) and send_reminders (:05).
    - cron: "20 * * * *"
  workflow_dispatch: # manual trigger for testing

jobs:
  tracking-sweep:
    runs-on: ubuntu-latest
    steps:
      - name: Call tracking_sweep job
        run: |
          response=$(curl -s -o /dev/null -w "%{http_code}" \
            --max-time 280 \
            -X POST \
            -H "X-Cron-Secret: ${{ secrets.CRON_SECRET }}" \
            "https://thetavas-bot.vercel.app/internal/jobs/tracking_sweep")
          echo "HTTP status: $response"
          if [ "$response" != "200" ]; then
            echo "Job returned non-200 status: $response"
            exit 1
          fi
```

- [ ] **Step 3: Validate and commit**

```bash
python -c "import yaml,sys; yaml.safe_load(open('../.github/workflows/cron-tracking-sweep.yml'))" && python -m pytest tests/test_jobs_router.py -q
git add ../.github/workflows/cron-tracking-sweep.yml tests/test_jobs_router.py
git commit -m "chore(jobs): GitHub Actions hourly cron for tracking_sweep

Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

Owner gate (not done by the developer): the job needs the Vercel function `maxDuration` high enough for the 120 s budget plus sends (the existing `outbox_drain` sweep note already asks for >= 70 s; confirm the project limit is 300 s) and the workflow only runs after the owner approves the push.

---

### Task 15: Registries, status docs, spec amendment, full verification

**Files:**
- Modify (via the `doc-updater` agent): `docs/memory/component_registry.md`, `docs/memory/api_registry.md`, `docs/memory/error_learnings.md`, `docs/FR/_pipeline_status.md`
- Modify: `docs/superpowers/specs/2026-12-18-tracking-status-sweep-design.md` (freshness wording)

- [ ] **Step 1:** Amend spec section 5 and Global Constraints wording: "under 48 hours" becomes "the scan date is today or yesterday in IST (ad2ship gives a date, not a time)". Commit as `docs:`.
- [ ] **Step 2:** `doc-updater`: register the new modules (`city_match`, `rto_reason`, `tracking_status`, `tracking_apply`, `tracking_sweep`, `tracking_label.js`, `v2_in_city`/`v2_rto` builders, ladder + `STATUS_RANK`), mark `proactive_shipping` (job, control, `PROACTIVE_OFF_SUPPRESS_CODE`) removed, add the new job and cron to `api_registry.md`, and add `error_learnings.md` entries only for genuine surprises met during the build (for example: the sweep's old candidate exclusions hid out-for-delivery parcels from RTO detection). Update `_pipeline_status.md`: Plan 2 REVIEW, Plans 3-4 NOT STARTED, owner gates, and the accepted gap (agent-written `rto` status never messaged).
- [ ] **Step 3: Full verification** (superpowers:verification-before-completion)

```bash
cd backend && python -m pytest -q && ruff check . && mypy app
grep -rn "proactive_shipping" app tests ../.github
grep -rnE "sk-[A-Za-z0-9]{20,}|AIza[0-9A-Za-z_-]{30,}|shpat_[A-Za-z0-9]{16,}|shpss_[A-Za-z0-9]{16,}|EAA[A-Za-z0-9]{40,}" app/jobs/tracking_apply.py app/jobs/tracking_sweep.py app/core/city_match.py app/core/rto_reason.py app/core/tracking_status.py
grep -rn "print(" app/jobs/tracking_apply.py app/jobs/tracking_sweep.py app/core/city_match.py app/core/rto_reason.py app/core/tracking_status.py
```

Expected: suite green (baseline pass count + the new tests, same skips), ruff and mypy clean, every grep empty.

- [ ] **Step 4:** Dispatch `code-reviewer` (changed files), then `security-reviewer` (webhook, outbox gating, cron secret, admin payload). Fix findings.
- [ ] **Step 5:** Commit docs. Do not push; present the owner gates below.

**Owner gates after review (never done by the developer):**
1. Approve `git push` (Vercel auto-deploys from `main`); the new workflow starts on the first push.
2. Confirm the `CRON_SECRET` repo secret exists (already used by `cron-reminders.yml`).
3. Before the first hourly tick: set `send_mode` to allowlist-only with your own number, run `workflow_dispatch` once, and confirm in the admin chat card that Tracking status and Last checked fill in.
4. Live check on an allowlisted number: in-city, RTO, out for delivery, delayed. Then open `send_mode`.
5. Verify `v2_in_city` and `v2_rto` structure against the parent spec section 8a in Meta.
6. If a pg_cron `proactive-shipping` job was ever created, unschedule it.

---

## Self-Review (against the spec)

- Spec 3 (ladder, `in_city`, no migration): Task 3 (rank table, store), Task 5 (`derive_status`).
- Spec 4 (apply function, kinds, drop switch, stale guard): Tasks 4, 7, 8.
- Spec 5 (freshness): Task 5 `is_fresh`, applied in Task 8; amended wording in Task 15.
- Spec 6.1 (sweep, candidates, concurrency, budget, city match, cron, job key): Tasks 1, 3, 9, 14.
- Spec 6.2 (webhook instant): Task 10 (own status write + shared dedupe key, because `jobs` imports `channels`, so the webhook cannot import `apply_tracking_status`; deliberate deviation from the spec's "calls apply").
- Spec 6.3 (delivery-confirm RTO): Task 11.
- Spec 7 (messages, reasons, builders, AWB rules): Tasks 2, 6, 8.
- Spec 8 (panel): Task 13.
- Spec 9 (no mutation, ownership, no secrets): Global Constraints, compliance greps in Tasks 8, 9, 15.
- Spec 10 (tests) and 11 (owner gates): per-task tests; gates listed in Tasks 14-15.
- Placeholder scan: Task 11's test arranges "like the existing RTO test" because that file's seed helper names are file-local; the developer copies that block verbatim (explicit instruction, not a TBD).
- Type consistency: `TrackingTarget(fulfillment_gid, order_gid, tracking_number)`, `Applied(status, notified)`, `send_status_message(c, target, kind, tracking, *, order=None)`, `apply_tracking_status(c, target, tracking, *, now, live=False)`, `set_fulfillment_shipment_status -> str | None`, `KIND_IN_CITY`/`KIND_RTO`, `V2_IN_CITY`/`V2_RTO`, `in_city_params`/`rto_params` are used with identical names in every task.
