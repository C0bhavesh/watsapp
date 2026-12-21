# Pincode Verification (Plan 4) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Check every new order's pincode against the India Post directory, tag flagged orders and alert the owner on WhatsApp at once, send the approved `v2_pincode_warning` template to COD customers 2 hours later for hard flags, and let the customer say "my address is correct" (tag `pincode-review`). No automatic cancel.

**Architecture:** A pure checker (`core/pincode_check.py`) compares the order's pincode, state and city with directory rows and admin aliases. A shared sync helper (`core/pincode_sync.py`) is used by (a) a 5-minute sweep inside `outbox_drain` that tags, records status and alerts the owner, (b) the chat address commit (re-check after `orderUpdate`), and (c) the real body of the Plan 3 `pincode_gate`. A second sweep queues template 9 through the outbox. Directory, aliases and per-order state live in Postgres and in-memory twins behind `IngestStore`.

**Tech Stack:** Python 3.12, FastAPI, Pydantic v2, asyncpg (Postgres) plus in-memory stores, httpx, Shopify Admin GraphQL 2026-07, Meta WhatsApp Cloud API, pytest + pytest-asyncio (`asyncio_mode = auto`), ruff, mypy.

## Global Constraints

Copied from the spec (`docs/superpowers/specs/2026-12-21-pincode-verification-design.md`) and CLAUDE.md. Every task implicitly includes these.

- No LLM anywhere in this plan. No mutation without a deterministic path: pincode tags are system-job writes; the only customer-triggered write is the review tap adding `pincode-review`.
- NOTHING is cancelled. No template 10, no COD auto-cancel, no `cancel-review` tag.
- Re-fetch the order from Shopify before every step; stop if cancelled or dispatched. Ownership: system jobs build an `AuthorizedOrder` ONLY via `resolve_by_gid(c.shopify, <mapping phone>, gid)` (never construct it directly); the review tap uses the existing dispatcher's `resolve_by_gid` with the tapper's number.
- Flag levels: HARD = `invalid` (not 6 digits `[1-9][0-9]{5}`, or unknown pincode) and `state_mismatch`; SOFT = `city_mismatch`. Soft flags tag + alert the owner only; they never message the customer and never block a chat change or the "Address is Correct" confirmation.
- Tags: `pincode-invalid` (invalid), `pincode-mismatch` (state or city mismatch), `pincode-review` (customer tap), `address-failed` (courier signal). A passing check removes `pincode-invalid`/`pincode-mismatch` (needs the new `tagsRemove`).
- Template 9: name `v2_pincode_warning`; named variables `customer_name, order_id, pincode, city_name`; quick reply "My Address is Correct" / "मेरा पता सही है" (approved in Meta, English and Hindi). Sent only for HARD flags on COD orders, ~2h after flagging, at most once per order, via the outbox (dedupe key `pincode_warning:{gid}`; send_mode / allowlist enforced by the existing drain).
- Owner alert: through `send_owner_text` (`ops_alert_v2`) to `controls.owner_alert_number`, honouring `send_decision`; once per order (claimed in the store); text has order name, reason and pincode only, NEVER street, name or phone; single line (template variable).
- Customer copy needs all four languages (`en`, `hi`, `hinglish`, `gu`), no emojis; button titles at most 20 characters; button ids at most 256 (`tests/test_copy.py` enforces).
- No secrets in code or logs; log exception TYPE only, never address, phone or message text.
- DB migrations and the directory data load are OWNER-RUN and are NOT applied by any agent or by the app (CRITICAL RULE 5). Do not edit `.github`/Vercel config. No `git push` without explicit owner approval.
- Style: Python 3.12 full type hints, `ruff` + `mypy` clean, no `print` in `app/`, no bare `except:`, frozen dataclasses for data, `async def` for I/O. `core/` depends on Protocols and `store.base` types, never on `store.memory`/`store.postgres`.

## Deviations from the approved spec (mechanical, found while reading the code)

1. `pincode_gate` signature becomes `pincode_gate(ingest, address)` (it must read the directory); both existing callers already hold an `IngestStore`.
2. NO inline check inside `_mark_sent` (it runs shielded under the send budget). The 5-minute drain sweep does the check, so the owner alert arrives within about 5 minutes of the order push.
3. The warning is due `flag time + 2h10m` (order push, then template 8 ten minutes later, then 2h), so no extra read of the template 8 send time.
4. The sweep checks orders created in the last 48 hours; older open orders are handled only by the owner-run backfill script (one batched alert).
5. Giving up: a row that keeps failing is abandoned (status `gave_up`) once older than 6 hours, so a poisoned row cannot sit at the head of the sweep (lesson from Plan 3).

## File Structure

| File | Action | Responsibility |
|---|---|---|
| `backend/app/core/pincode_check.py` | Create | pure checker, `PincodeRow`, status/tag constants |
| `backend/app/core/pincode_sync.py` | Create | `check_address`, `apply_pincode_tags`, `sync_pincode_state` |
| `backend/app/core/pincode_alerts.py` | Create | owner alert texts and `alert_owner_text` |
| `backend/app/core/pincode_payloads.py` | Create | `order:pincode:review:{gid}` encode/decode |
| `backend/app/core/address_gate.py` | Modify | real `pincode_gate(ingest, address)` |
| `backend/app/core/address_flow.py` | Modify | pass `ingest` to the gate; re-sync after a successful update |
| `backend/app/core/order_actions.py` | Modify | review tap; hard-flag prompt on "Address is Correct" |
| `backend/app/core/rto_reason.py` | Modify | `is_address_failure(text)` |
| `backend/app/shopify/client.py` | Modify | `remove_tags` (`tagsRemove`) |
| `backend/app/store/base.py` | Modify | dataclasses + Protocol methods |
| `backend/app/store/memory.py` / `postgres.py` | Modify | implementations |
| `backend/app/store/schema.sql` | Modify | tables and columns (OWNER-RUN migration) |
| `backend/app/channels/v2_templates.py` | Modify | `V2_PINCODE_WARNING`, `pincode_warning_params` |
| `backend/app/channels/copy.py` | Modify | customer copy (4 languages) |
| `backend/app/jobs/pincode_check.py` | Create | `check_order`, `run_pincode_sweep` |
| `backend/app/jobs/pincode_warnings.py` | Create | `run_pincode_warnings` |
| `backend/app/jobs/address_failure.py` | Create | courier signal |
| `backend/app/jobs/pincode_backfill.py` | Create | `run_pincode_backfill` |
| `backend/app/jobs/outbox_drain.py` | Modify | run both sweeps; dedupe prefix; result keys |
| `backend/app/jobs/tracking_sweep.py` | Modify | call the courier signal |
| `backend/app/jobs/address_prompts.py` | Modify | rename `_customer_name` to public `customer_name_for` |
| `backend/app/admin/router.py` + `static/*` | Modify | alias editor API and panel |
| `backend/scripts/load_pincode_directory.py` | Create | owner-run CSV loader |
| `backend/scripts/backfill_pincode_check.py` | Create | owner-run one-time re-check |
| `backend/tests/**` | Create/Modify | per task |

Working directory for commands: `d:\bhvaesh_automation\backend`. Test command: `python -m pytest <path> -v` (interpreter: `C:\Users\cbbha\AppData\Local\Python\bin\python.exe`). Gate before each commit: `python -m ruff check app tests`, `python -m ruff format --check <changed files only>` (5 repo files are pre-existing unformatted; do not run `ruff format` repo-wide), `python -m mypy app`, plus the no-secrets grep from `.claude/rules/python/no-secrets.md` over every changed file under `app/`.

---

### Task 1: Pure pincode checker

**Files:**
- Create: `backend/app/core/pincode_check.py`
- Test: `backend/tests/core/test_pincode_check.py`

**Interfaces:**
- Consumes: `ShippingAddress` (`app.shopify.models`), `province_code_for` (`app.core.address_rules`), `normalize_city` (`app.core.city_match`).
- Produces: `PincodeRow(pincode, office_name, district, state_code, state_name)`, `PincodeResult(status, expected_state, expected_place)`, `PincodeStatus`, `check_pincode(address, rows, aliases)`, `accepted_names`, `name_key`, `is_valid_pincode`, `is_hard`, `tags_for`, tag/action constants, `PINCODE_TAGS`.

- [ ] **Step 1: Write the failing tests** (`backend/tests/core/test_pincode_check.py`)

```python
from dataclasses import replace

import pytest

from app.core.pincode_check import (
    PINCODE_INVALID_TAG,
    PINCODE_MISMATCH_TAG,
    PincodeRow,
    accepted_names,
    check_pincode,
    is_hard,
    is_valid_pincode,
    name_key,
    tags_for,
)
from app.shopify.models import ShippingAddress

SURAT = [
    PincodeRow("395007", "Adajan S.O", "Surat", "GJ", "Gujarat"),
    PincodeRow("395007", "Pal H.O", "Surat", "GJ", "Gujarat"),
]


def _addr(**kw: object) -> ShippingAddress:
    base = ShippingAddress(
        "Suman", "Shah", "12 Ring Road", None, "Surat", "Gujarat", "GJ", "395007", "IN", "+919664290413"
    )
    return replace(base, **kw)  # type: ignore[arg-type]


def test_ok_when_pincode_state_and_city_agree() -> None:
    assert check_pincode(_addr(), SURAT, []).status == "ok"


def test_city_can_be_a_post_office_name() -> None:
    assert check_pincode(_addr(city="Adajan"), SURAT, []).status == "ok"


def test_office_suffix_noise_is_stripped() -> None:
    assert name_key("Pal H.O") == "pal"
    assert name_key("Surat City") == "surat"
    assert name_key("Bangalore Urban") == "bengaluru"


@pytest.mark.parametrize("zip_", ["", "39500", "3950070", "095007", "39500a", "३९५००७"])
def test_malformed_pincode_is_invalid(zip_: str) -> None:
    assert check_pincode(_addr(zip=zip_), SURAT, []).status == "invalid"


def test_unknown_pincode_is_invalid() -> None:
    assert check_pincode(_addr(), [], []).status == "invalid"


def test_wrong_state_is_state_mismatch_with_expected_values() -> None:
    result = check_pincode(_addr(province="Maharashtra", province_code="MH"), SURAT, [])
    assert (result.status, result.expected_state, result.expected_place) == (
        "state_mismatch",
        "Gujarat",
        "Surat",
    )


def test_state_taken_from_name_when_code_missing() -> None:
    assert check_pincode(_addr(province_code=None, province="Gujarat"), SURAT, []).status == "ok"


def test_unmappable_state_does_not_hard_flag() -> None:
    assert check_pincode(_addr(province_code=None, province="Atlantis"), SURAT, []).status == "ok"


def test_wrong_city_is_soft_city_mismatch() -> None:
    result = check_pincode(_addr(city="Ahmedabad"), SURAT, [])
    assert result.status == "city_mismatch"
    assert not is_hard(result.status)


def test_alias_makes_a_city_pass() -> None:
    assert check_pincode(_addr(city="Sunrise Residency"), SURAT, ["Sunrise Residency"]).status == "ok"


def test_blank_city_is_city_mismatch() -> None:
    assert check_pincode(_addr(city=""), SURAT, []).status == "city_mismatch"


def test_hard_and_tags() -> None:
    assert is_hard("invalid") and is_hard("state_mismatch")
    assert not is_hard("city_mismatch") and not is_hard("ok")
    assert tags_for("invalid") == (PINCODE_INVALID_TAG,)
    assert tags_for("state_mismatch") == (PINCODE_MISMATCH_TAG,)
    assert tags_for("city_mismatch") == (PINCODE_MISMATCH_TAG,)
    assert tags_for("ok") == ()


def test_accepted_names_include_district_offices_and_aliases() -> None:
    assert accepted_names(SURAT, ["Sunrise"]) == frozenset({"surat", "adajan", "pal", "sunrise"})


def test_is_valid_pincode_is_ascii_only() -> None:
    assert is_valid_pincode("395007") and not is_valid_pincode("०९५००७")
```

- [ ] **Step 2: Run to verify it fails**

Run: `python -m pytest tests/core/test_pincode_check.py -v`
Expected: FAIL (ModuleNotFoundError: app.core.pincode_check).

- [ ] **Step 3: Write the implementation** (`backend/app/core/pincode_check.py`)

```python
"""Pure pincode check for the order address (spec 2026-12-21 sections 3 and 5).

HARD flags (invalid pincode, wrong state) can reach the customer; the SOFT flag (typed city not
among the pincode's place names) only tags the order and alerts the owner, because postal area
names differ from the city people type. No I/O: directory rows and admin aliases are passed in.
"""

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Final, Literal

from app.core.address_rules import province_code_for
from app.core.city_match import normalize_city
from app.shopify.models import ShippingAddress

PINCODE_INVALID_TAG: Final = "pincode-invalid"
PINCODE_MISMATCH_TAG: Final = "pincode-mismatch"
PINCODE_REVIEW_TAG: Final = "pincode-review"
ADDRESS_FAILED_TAG: Final = "address-failed"
PINCODE_REVIEW_ACTION: Final = "pincode_review"
PINCODE_TAGS: Final = (PINCODE_INVALID_TAG, PINCODE_MISMATCH_TAG)

PincodeStatus = Literal["ok", "invalid", "state_mismatch", "city_mismatch"]
_HARD: Final = frozenset({"invalid", "state_mismatch"})

_PINCODE_RE: Final = re.compile(r"[1-9][0-9]{5}")  # ASCII digits only, like address_rules
_OFFICE_SUFFIX_RE: Final = re.compile(r"\b[hsb]\.?\s?o\b\.?", re.IGNORECASE)
_NOISE_WORDS: Final = frozenset({"urban", "rural", "city", "district", "dist", "taluka", "tehsil"})


@dataclass(frozen=True)
class PincodeRow:
    pincode: str
    office_name: str
    district: str
    state_code: str
    state_name: str


@dataclass(frozen=True)
class PincodeResult:
    status: PincodeStatus
    expected_state: str | None
    expected_place: str | None


def is_valid_pincode(pincode: str) -> bool:
    return _PINCODE_RE.fullmatch(pincode) is not None


def is_hard(status: str) -> bool:
    return status in _HARD


def tags_for(status: PincodeStatus) -> tuple[str, ...]:
    if status == "invalid":
        return (PINCODE_INVALID_TAG,)
    if status in ("state_mismatch", "city_mismatch"):
        return (PINCODE_MISMATCH_TAG,)
    return ()


def name_key(raw: str | None) -> str:
    """Comparable form of a place name: office suffixes (H.O/S.O/B.O) and noise words such as
    "urban"/"city" dropped, then the shared city normaliser (so Bangalore == Bengaluru)."""
    if not raw:
        return ""
    stripped = _OFFICE_SUFFIX_RE.sub(" ", raw)
    words = [w for w in re.findall(r"[a-z]+", stripped.lower()) if w not in _NOISE_WORDS]
    return normalize_city(" ".join(words))


def accepted_names(rows: Iterable[PincodeRow], aliases: Iterable[str]) -> frozenset[str]:
    names = {name_key(r.district) for r in rows}
    names |= {name_key(r.office_name) for r in rows}
    names |= {name_key(a) for a in aliases}
    return frozenset(n for n in names if n)


def check_pincode(
    address: ShippingAddress, rows: Sequence[PincodeRow], aliases: Sequence[str]
) -> PincodeResult:
    pincode = (address.zip or "").strip()
    if not is_valid_pincode(pincode) or not rows:
        return PincodeResult("invalid", None, None)
    expected_state, expected_place = rows[0].state_name, rows[0].district
    state = address.province_code or (
        province_code_for(address.province) if address.province else None
    )
    # An unmappable state gives no evidence either way; never hard-flag on it.
    if state is not None and state not in {r.state_code for r in rows}:
        return PincodeResult("state_mismatch", expected_state, expected_place)
    if name_key(address.city) not in accepted_names(rows, aliases):
        return PincodeResult("city_mismatch", expected_state, expected_place)
    return PincodeResult("ok", expected_state, expected_place)
```

- [ ] **Step 4: Run to verify it passes**

Run: `python -m pytest tests/core/test_pincode_check.py -v`
Expected: PASS (all). If `test_office_suffix_noise_is_stripped` or `test_accepted_names_*` differ, fix the implementation, not the expectation (spec 3).

- [ ] **Step 5: Gates and commit**

```bash
git add backend/app/core/pincode_check.py backend/tests/core/test_pincode_check.py
git commit -m "feat(core): pure pincode checker with hard and soft flags

Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

---

### Task 2: Shopify `remove_tags` (tagsRemove)

**Files:**
- Modify: `backend/app/shopify/client.py` (next to `add_tags`, ~line 650)
- Test: `backend/tests/test_client_remove_tags.py`

**Interfaces:**
- Produces: `ShopifyClient.remove_tags(auth: AuthorizedOrder, tags: Sequence[str]) -> None` (raises `ShopifyGraphQLError` on `userErrors`).

- [ ] **Step 1: Write the failing test.** Mirror the existing `add_tags` tests in `tests/test_client_mutations.py` (same client construction and fake transport). Assertions: the GraphQL body contains `tagsRemove`; variables are `{"id": <order gid>, "tags": ["pincode-mismatch"]}`; a response with `userErrors: [{"message": "boom"}]` raises `ShopifyGraphQLError`; a clean response returns `None`.

- [ ] **Step 2: Run to verify it fails** (`AttributeError: remove_tags`).

- [ ] **Step 3: Implement**

```python
    async def remove_tags(self, auth: AuthorizedOrder, tags: Sequence[str]) -> None:
        data = await self._graphql(
            "mutation($id: ID!, $tags: [String!]!) { tagsRemove(id: $id, tags: $tags) "
            "{ userErrors { message } } }",
            {"id": auth.order.gid, "tags": list(tags)},
        )
        errors = (data.get("tagsRemove") or {}).get("userErrors") or []
        if errors:
            raise ShopifyGraphQLError([str(e.get("message", "")) for e in errors])
```

- [ ] **Step 4: Run the new test and `tests/test_client_mutations.py`** — Expected: PASS.

- [ ] **Step 5: Gates and commit** (`feat(shopify): tagsRemove for pincode tag sync`).

---

### Task 3: Directory and alias store (port, memory, Postgres, schema)

**Files:**
- Modify: `backend/app/store/base.py`, `backend/app/store/memory.py`, `backend/app/store/postgres.py`, `backend/app/store/schema.sql`
- Test: `backend/tests/store/test_pincode_directory_store.py`

**Interfaces:**
- Consumes: `PincodeRow` from `app.core.pincode_check` (store depends inward on core).
- Produces (all on `IngestStore`, implemented in both stores):

```python
@dataclass(frozen=True)
class PincodeAlias:
    id: int
    scope: str          # "pincode" | "district"
    key: str            # 6-digit pincode, or a name_key() of the district
    accepted_name: str

async def pincode_rows(self, pincode: str) -> list[PincodeRow]: ...
async def pincode_alias_names(self, pincode: str, districts: Sequence[str]) -> list[str]: ...
async def add_pincode_alias(self, scope: str, key: str, accepted_name: str) -> None: ...  # idempotent
async def list_pincode_aliases(self, limit: int = 500) -> list[PincodeAlias]: ...
async def delete_pincode_alias(self, alias_id: int) -> bool: ...
async def replace_pincode_directory(self, rows: Sequence[PincodeRow]) -> int: ...  # atomic swap, returns count
```

`districts` passed to `pincode_alias_names` are already `name_key()` forms; district aliases are stored under the `name_key()` of the district.

- [ ] **Step 1: Write failing tests** (`tests/store/test_pincode_directory_store.py`, memory store via `get_container().ingest` after `reset_container()` as in `tests/store/test_address_store.py`; add a `TEST_DATABASE_URL`-gated Postgres twin using the existing pg fixture pattern): `replace_pincode_directory` returns the count and a second call fully replaces the first; `pincode_rows("395007")` returns only that pincode's rows and `[]` for unknown; `add_pincode_alias("pincode","395007","Sunrise")` twice yields one row in `list_pincode_aliases`; `pincode_alias_names("395007", ["surat"])` returns both a pincode-scoped and a district-scoped alias but not another pincode's; `delete_pincode_alias(id)` returns True once, then False.

- [ ] **Step 2: Run to verify it fails.**

- [ ] **Step 3: Implement.** Add the dataclass and Protocol methods to `base.py` (comment each method like the Plan 3 methods). Memory: dicts keyed by pincode and an id counter for aliases; `replace_pincode_directory` rebuilds the dict. Postgres SQL:

```sql
-- pincode_rows
SELECT pincode, office_name, district, state_code, state_name FROM pincode_directory WHERE pincode = $1;
-- pincode_alias_names
SELECT accepted_name FROM pincode_aliases
 WHERE (scope = 'pincode' AND key = $1) OR (scope = 'district' AND key = ANY($2::text[]));
-- add_pincode_alias
INSERT INTO pincode_aliases (scope, key, accepted_name) VALUES ($1, $2, $3)
 ON CONFLICT (scope, key, accepted_name) DO NOTHING;
-- list_pincode_aliases
SELECT id, scope, key, accepted_name FROM pincode_aliases ORDER BY id DESC LIMIT $1;
-- delete_pincode_alias
DELETE FROM pincode_aliases WHERE id = $1 RETURNING 1;
```

`replace_pincode_directory` (Postgres): inside ONE transaction `DELETE FROM pincode_directory` then `conn.copy_records_to_table("pincode_directory", records=[(r.pincode, r.office_name, r.district, r.state_code, r.state_name) ...], columns=[...])`; return `len(rows)`.

Append to `schema.sql` (end of file, with the same OWNER-RUN comment style as the Plan 3 block):

```sql
-- Pincode verification (Plan 4, 2026-12-21). OWNER-RUN manual migration (add_pincode_verification);
-- nothing in the app executes schema.sql. Apply BEFORE the code that uses it deploys.
CREATE TABLE IF NOT EXISTS pincode_directory (
    pincode     text NOT NULL,
    office_name text NOT NULL,
    district    text NOT NULL,
    state_code  text NOT NULL,
    state_name  text NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_pincode_directory_pincode ON pincode_directory (pincode);
ALTER TABLE pincode_directory ENABLE ROW LEVEL SECURITY;

CREATE TABLE IF NOT EXISTS pincode_aliases (
    id            bigserial PRIMARY KEY,
    scope         text NOT NULL CHECK (scope IN ('pincode', 'district')),
    key           text NOT NULL,
    accepted_name text NOT NULL,
    created_at    timestamptz NOT NULL DEFAULT now(),
    UNIQUE (scope, key, accepted_name)
);
ALTER TABLE pincode_aliases ENABLE ROW LEVEL SECURITY;
```

(The `order_mappings` columns are added by Task 4 in the same migration block.)

- [ ] **Step 4: Run** `python -m pytest tests/store/test_pincode_directory_store.py -v` — Expected: PASS (Postgres twin SKIPPED without `TEST_DATABASE_URL`); then `python -m pytest tests/store -q`.

- [ ] **Step 5: Gates and commit** (`feat(store): pincode directory and alias store`). Do NOT apply the SQL.

---

### Task 4: Per-order pincode state in the store

**Files:**
- Modify: `backend/app/store/base.py`, `memory.py`, `postgres.py`, `schema.sql`
- Test: `backend/tests/store/test_pincode_state_store.py`

**Interfaces:**
- Produces (on `IngestStore`, both stores):

```python
@dataclass(frozen=True)
class UncheckedPincode:
    order_gid: str
    created_at: datetime

@dataclass(frozen=True)
class DuePincodeWarning:
    order_gid: str
    phone_e164: str
    due_at: datetime | None

async def find_unchecked_pincode(
    self, created_after: datetime | None, created_before: datetime | None, limit: int = 25
) -> list[UncheckedPincode]: ...   # pincode_checked_at IS NULL, newest first
async def record_pincode_check(
    self, order_gid: str, status: str, now: datetime, warn_due_at: datetime | None
) -> None: ...
async def claim_pincode_alert(self, order_gid: str, now: datetime) -> bool: ...
async def release_pincode_alert(self, order_gid: str) -> None: ...
async def find_due_pincode_warnings(self, now: datetime, limit: int = 25) -> list[DuePincodeWarning]: ...
async def finish_pincode_warning(self, order_gid: str, skip_reason: str | None) -> None: ...
async def mark_pincode_review(self, order_gid: str, now: datetime) -> None: ...
async def claim_address_failed_alert(self, order_gid: str, now: datetime) -> bool: ...
async def release_address_failed_alert(self, order_gid: str) -> None: ...
```

Semantics (the tests pin these):
- `record_pincode_check` stamps `pincode_status` and `pincode_checked_at`. The warning due time: for status `invalid`/`state_mismatch`, keep an existing due time else use `warn_due_at` (so a re-check never pushes it back); for any other status (`ok`, `city_mismatch`, `skipped`, `gave_up`) set it to NULL. It never touches `updated_at` (the reminder sweep ages off it).
- `claim_pincode_alert` / `claim_address_failed_alert` are atomic first-wins (`... WHERE <col> IS NULL RETURNING`); `release_*` sets the column back to NULL.
- `find_due_pincode_warnings`: due time passed, not sent, no skip reason, `pincode_review_at IS NULL`, phone present, oldest due first.
- `finish_pincode_warning(gid, None)` stamps sent_at; a string records the skip reason; terminal either way.
- `mark_pincode_review` sets `pincode_review_at` only if still NULL.

- [ ] **Step 1: Write failing tests** covering each bullet above (memory store; a gated Postgres twin).

- [ ] **Step 2: Run to verify it fails.**

- [ ] **Step 3: Implement.** Memory: extend the mapping record the way `set_address_due` does. Postgres:

```sql
-- find_unchecked_pincode
SELECT order_gid, created_at FROM order_mappings
 WHERE pincode_checked_at IS NULL
   AND ($1::timestamptz IS NULL OR created_at >= $1)
   AND ($2::timestamptz IS NULL OR created_at < $2)
 ORDER BY created_at DESC LIMIT $3;
-- record_pincode_check
UPDATE order_mappings SET pincode_status = $2, pincode_checked_at = $3,
       pincode_warn_due_at = CASE WHEN $2 IN ('invalid', 'state_mismatch')
                                  THEN COALESCE(pincode_warn_due_at, $4) ELSE NULL END
 WHERE order_gid = $1;
-- claim_pincode_alert
UPDATE order_mappings SET pincode_alerted_at = $2
 WHERE order_gid = $1 AND pincode_alerted_at IS NULL RETURNING 1;
-- find_due_pincode_warnings
SELECT order_gid, phone_e164, pincode_warn_due_at FROM order_mappings
 WHERE pincode_warn_due_at <= $1 AND pincode_warn_sent_at IS NULL
   AND pincode_warn_skip_reason IS NULL AND pincode_review_at IS NULL
   AND phone_e164 IS NOT NULL
 ORDER BY pincode_warn_due_at LIMIT $2;
-- finish_pincode_warning
UPDATE order_mappings SET pincode_warn_sent_at = CASE WHEN $2::text IS NULL THEN now() END,
       pincode_warn_skip_reason = $2 WHERE order_gid = $1;
-- mark_pincode_review
UPDATE order_mappings SET pincode_review_at = $2 WHERE order_gid = $1 AND pincode_review_at IS NULL;
-- claim_address_failed_alert
UPDATE order_mappings SET address_failed_alerted_at = $2
 WHERE order_gid = $1 AND address_failed_alerted_at IS NULL RETURNING 1;
```

Append to the `schema.sql` Plan 4 block:

```sql
ALTER TABLE order_mappings ADD COLUMN IF NOT EXISTS pincode_status             text;
ALTER TABLE order_mappings ADD COLUMN IF NOT EXISTS pincode_checked_at         timestamptz;
ALTER TABLE order_mappings ADD COLUMN IF NOT EXISTS pincode_alerted_at         timestamptz;
ALTER TABLE order_mappings ADD COLUMN IF NOT EXISTS pincode_warn_due_at        timestamptz;
ALTER TABLE order_mappings ADD COLUMN IF NOT EXISTS pincode_warn_sent_at       timestamptz;
ALTER TABLE order_mappings ADD COLUMN IF NOT EXISTS pincode_warn_skip_reason   text;
ALTER TABLE order_mappings ADD COLUMN IF NOT EXISTS pincode_review_at          timestamptz;
ALTER TABLE order_mappings ADD COLUMN IF NOT EXISTS address_failed_alerted_at  timestamptz;
CREATE INDEX IF NOT EXISTS idx_order_mappings_pincode_unchecked
    ON order_mappings (created_at) WHERE pincode_checked_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_order_mappings_pincode_warn_due
    ON order_mappings (pincode_warn_due_at)
    WHERE pincode_warn_due_at IS NOT NULL AND pincode_warn_sent_at IS NULL
      AND pincode_warn_skip_reason IS NULL AND pincode_review_at IS NULL;
```

- [ ] **Step 4: Run** the new tests and `python -m pytest tests/store -q` — Expected: PASS.

- [ ] **Step 5: Gates and commit** (`feat(store): per-order pincode check, alert and warning state`). Do NOT apply the SQL.

---

### Task 5: Directory loader script (owner-run)

**Files:**
- Create: `backend/scripts/load_pincode_directory.py`
- Test: `backend/tests/test_load_pincode_directory.py`

**Interfaces:**
- Produces: `parse_directory_csv(text: str) -> tuple[list[PincodeRow], int]` (rows, skipped count) and `main()`.
- India Post CSV columns used (case-insensitive header match): `pincode`, `officename`, `district`, `statename`. Other columns are ignored.

- [ ] **Step 1: Write failing tests** with a small CSV string: header `circlename,regionname,divisionname,officename,pincode,officetype,delivery,district,statename,latitude,longitude`; rows for Adajan (Gujarat, 395007) and Pal (Gujarat); one row with an unmappable state ("ATLANTIS") counted as skipped; one with a non-6-digit pincode counted as skipped; duplicate rows collapse to one; state names such as `GUJARAT`, `DELHI`, `ANDAMAN & NICOBAR ISLANDS` (`&` -> `and`) map through `INDIA_STATE_CODES` and the stored `state_name` is title-cased; office names keep their original text (`Adajan S.O`); a `NA` district is replaced by the state-less empty string and the row is kept.

- [ ] **Step 2: Run to verify it fails.**

- [ ] **Step 3: Implement.** `parse_directory_csv` uses `csv.DictReader`, normalises state names (`str.replace("&", "and")`, collapse whitespace, casefold) and maps with `INDIA_STATE_CODES`; `state_name` is `state.title()`. `main()`: argparse `csv_path`; reads the file; calls `get_container().ingest.replace_pincode_directory(rows)`; prints `loaded N rows, skipped M` (a script, so `print` is allowed here only; it is outside `app/`). The module docstring states it is OWNER-RUN, needs the Plan 4 migration applied first, and that it replaces the whole table atomically.

- [ ] **Step 4: Run** `python -m pytest tests/test_load_pincode_directory.py -v` — Expected: PASS.

- [ ] **Step 5: Gates and commit** (`feat(scripts): India Post pincode directory loader`).

---

### Task 6: Sync helper, owner alerts, and the real `pincode_gate`

**Files:**
- Create: `backend/app/core/pincode_sync.py`, `backend/app/core/pincode_alerts.py`
- Modify: `backend/app/core/address_gate.py`, `backend/app/core/address_flow.py` (gate call, line ~73), `backend/app/core/order_actions.py` (gate call, line ~335; fully reworked in Task 10, only keep it compiling here)
- Test: `backend/tests/core/test_pincode_sync.py`, update the existing gate tests (grep `pincode_gate` in `tests/`)

**Interfaces:**
- Consumes: Tasks 1, 2, 3, 4.
- Produces:

```python
# core/pincode_sync.py
async def check_address(ingest: IngestStore, address: ShippingAddress) -> PincodeResult
async def apply_pincode_tags(shopify: _TagShopify, auth: AuthorizedOrder, result: PincodeResult) -> None
async def sync_pincode_state(
    shopify: _TagShopify, ingest: IngestStore, auth: AuthorizedOrder,
    address: ShippingAddress, now: datetime, *, warn_due_at: datetime | None = None,
) -> PincodeResult   # check + tags + record_pincode_check
# core/address_gate.py
async def pincode_gate(ingest: IngestStore, address: ShippingAddress) -> tuple[AddressProblem, ...]
# core/pincode_alerts.py
def pincode_alert_text(order_name: str, result: PincodeResult, pincode: str) -> str
def address_failed_alert_text(order_name: str) -> str
async def alert_owner_text(c: Container, cfg: WhatsAppConfig, controls: AdminControls, text: str) -> Literal["sent", "suppressed", "failed"]
```

- [ ] **Step 1: Write failing tests** (`tests/core/test_pincode_sync.py`). Use the memory store (`get_container().ingest`, `replace_pincode_directory` with the Task 1 SURAT rows) and a `FakeShopify` recording `add_tags`/`remove_tags` calls (copy the fake style from `tests/core/test_address_taps.py`). Cases:
  - `check_address` returns `ok` for a matching address, `invalid` for zip `"12"` WITHOUT querying the store (assert zero `pincode_rows` calls via a spy), uses a district alias stored under `name_key("Surat")`.
  - `apply_pincode_tags`: `invalid` adds `pincode-invalid`; `state_mismatch`/`city_mismatch` add `pincode-mismatch`; `ok` adds nothing; an order already carrying `pincode-mismatch` gets it removed when the result is `ok`, and `pincode-invalid` is removed when the result becomes `state_mismatch` while `pincode-mismatch` is added; an already-correct tag is not re-added (idempotent); tag comparison is case-insensitive.
  - `sync_pincode_state` records status and the warning due time for a COD (`payment_gateway_names=("Cash on Delivery (COD)",)`) hard flag only; prepaid hard flag and any soft flag record `warn_due_at=None`.
  - `pincode_gate`: `("pincode",)` for `invalid` and `state_mismatch`, `()` for `city_mismatch` and `ok`.
  - `alert_owner_text`: returns `"suppressed"` when `owner_alert_number` is empty or `send_decision(...) == "suppress"` (no send attempted), `"sent"` on success, `"failed"` when `send_owner_text` returns False (monkeypatch `send_owner_text`).
  - alert texts contain the order name, reason and pincode and NO street/name/phone and no newline.

- [ ] **Step 2: Run to verify it fails.**

- [ ] **Step 3: Implement.**

```python
# backend/app/core/pincode_sync.py
"""Check an order address against the directory and keep the Shopify tags and stored status in step.

Shared by the check sweep, the chat address commit and the pincode gate so all three agree.
The tag writes take an AuthorizedOrder (ADR-004): the sweep obtains one through resolve_by_gid.
"""

from collections.abc import Sequence
from datetime import datetime
from typing import TYPE_CHECKING, Protocol

from app.core.pincode_check import (
    PINCODE_TAGS,
    PincodeResult,
    check_pincode,
    is_hard,
    is_valid_pincode,
    name_key,
    tags_for,
)
from app.shopify.models import AuthorizedOrder, ShippingAddress

if TYPE_CHECKING:
    from app.store.base import IngestStore


class _TagShopify(Protocol):
    async def add_tags(self, auth: AuthorizedOrder, tags: Sequence[str]) -> None: ...
    async def remove_tags(self, auth: AuthorizedOrder, tags: Sequence[str]) -> None: ...


async def check_address(ingest: "IngestStore", address: ShippingAddress) -> PincodeResult:
    pincode = (address.zip or "").strip()
    rows = await ingest.pincode_rows(pincode) if is_valid_pincode(pincode) else []
    districts = sorted({name_key(r.district) for r in rows})
    aliases = await ingest.pincode_alias_names(pincode, districts) if rows else []
    return check_pincode(address, rows, aliases)


async def apply_pincode_tags(
    shopify: _TagShopify, auth: AuthorizedOrder, result: PincodeResult
) -> None:
    wanted = tags_for(result.status)
    have = {t.strip().lower() for t in auth.order.tags}
    to_add = [t for t in wanted if t not in have]
    to_remove = [t for t in PINCODE_TAGS if t not in wanted and t in have]
    if to_add:
        await shopify.add_tags(auth, to_add)
    if to_remove:
        await shopify.remove_tags(auth, to_remove)


async def sync_pincode_state(
    shopify: _TagShopify,
    ingest: "IngestStore",
    auth: AuthorizedOrder,
    address: ShippingAddress,
    now: datetime,
    *,
    warn_due_at: datetime | None = None,
) -> PincodeResult:
    result = await check_address(ingest, address)
    await apply_pincode_tags(shopify, auth, result)
    due = warn_due_at if is_hard(result.status) and auth.order.is_cod() else None
    await ingest.record_pincode_check(auth.order.gid, result.status, now, due)
    return result
```

```python
# backend/app/core/address_gate.py  (replace the whole file)
"""The pincode check at the two address decision points (a chat change and the "Address is
Correct" tap). HARD flags only: a soft city mismatch never blocks the customer."""

from typing import TYPE_CHECKING

from app.core.address_rules import AddressProblem
from app.core.pincode_check import is_hard
from app.core.pincode_sync import check_address
from app.shopify.models import ShippingAddress

if TYPE_CHECKING:
    from app.store.base import IngestStore


async def pincode_gate(ingest: "IngestStore", address: ShippingAddress) -> tuple[AddressProblem, ...]:
    result = await check_address(ingest, address)
    return ("pincode",) if is_hard(result.status) else ()
```

```python
# backend/app/core/pincode_alerts.py
"""Owner WhatsApp alerts for flagged orders. Text carries order name, reason and pincode only."""

from typing import Final, Literal

from app.admin.controls import AdminControls
from app.channels.whatsapp_config import WhatsAppConfig
from app.core.conversation import send_owner_text
from app.core.pincode_check import PincodeResult
from app.core.send_policy import send_decision
from app.deps import Container

_REASON: Final = {
    "invalid": "pincode {pincode} is not a valid or known pincode",
    "state_mismatch": "pincode {pincode} belongs to {state}, not the state on the order",
    "city_mismatch": "the city on the order is not among the places for pincode {pincode} ({place}, {state})",
}


def pincode_alert_text(order_name: str, result: PincodeResult, pincode: str) -> str:
    reason = _REASON[result.status].format(
        pincode=pincode, state=result.expected_state or "?", place=result.expected_place or "?"
    )
    return f"Thetavas bot: order {order_name} flagged, {reason}. Tag added; please check the address."


def address_failed_alert_text(order_name: str) -> str:
    return (
        f"Thetavas bot: the courier reported an address problem for order {order_name}. "
        "Tag address-failed added; please contact the customer."
    )


async def alert_owner_text(
    c: Container, cfg: WhatsAppConfig, controls: AdminControls, text: str
) -> Literal["sent", "suppressed", "failed"]:
    owner = controls.owner_alert_number
    if not owner or send_decision(controls.send_mode, controls.allowlist_phones, owner) == "suppress":
        return "suppressed"
    return "sent" if await send_owner_text(c, cfg, owner, text) else "failed"
```

Callers: change `address_flow.py` `pincode_gate(order, address)` to `pincode_gate(ingest, address)` (the enclosing function already has `ingest`; thread it through its helper if the helper lacks it) and `order_actions.py` to `pincode_gate(c.ingest, order.shipping_address)`. Update every existing test that calls the old two-argument gate (they assert a no-op; they now need an empty directory => `invalid` for any zip, so seed `replace_pincode_directory` with a matching row in the fixtures that expect a pass: add the seed to `tests/core/conftest.py`'s harness helper, or per-test). Also in `commit_pending_address` (`address_flow.py`), after the successful update and best-effort tag, add:

```python
    try:
        await sync_pincode_state(shopify, ingest, auth, merged, now_value)
    except ShopifyError as exc:  # the address update already succeeded; the tag re-sync is best effort
        logger.warning("pincode re-sync failed type=%s", type(exc).__name__)
```

(`merged` and the clock variable are whatever the function already names them; add a test: after a chat fix of a previously `pincode-mismatch` order the tag is removed and the stored status is `ok`.)

- [ ] **Step 4: Run** `python -m pytest tests/core -q` — Expected: PASS (fix gate-related expectations you changed deliberately, nothing else).

- [ ] **Step 5: Gates and commit** (`feat(core): pincode sync, owner alerts and the real pincode gate`).

---

### Task 7: Copy, review payload, and template 9 params

**Files:**
- Modify: `backend/app/channels/copy.py`, `backend/app/channels/v2_templates.py`, `backend/tests/test_copy.py` (add `pincode_review_title` to `BUTTON_TITLE_KEYS`)
- Create: `backend/app/core/pincode_payloads.py`
- Test: `backend/tests/test_v2_pincode_template.py`, `backend/tests/core/test_pincode_payloads.py`

**Interfaces:**
- Produces: `V2_PINCODE_WARNING = "v2_pincode_warning"`, `pincode_warning_params(customer_name, order_name, address) -> tuple[dict[str, str], dict[str, str]]` (same shape as `address_params`; keys `customer_name, order_id, pincode, city_name`); `encode_review_payload(gid)`, `decode_review_payload(payload) -> str | None` (prefix `order:pincode:review:`, 256 cap raising `ValueError`, requires `gid://`); copy keys below.

Copy keys (all four languages; placeholders in braces; no emojis):

| key | en | notes |
|---|---|---|
| `pincode_tap_prompt` | "Pincode {pincode} belongs to {place}, {state}, but your address says {city}. Please send the correct full address, or tap the button below if your address is correct." | placeholders `pincode, place, state, city` |
| `pincode_tap_prompt_invalid` | "Pincode {pincode} does not look valid. Please send the correct full address, or tap the button below if your address is correct." | placeholder `pincode` |
| `pincode_review_title` | "Address is correct" | button title, at most 20 characters in every language |
| `pincode_review_done` | "Thank you. We have noted that the address for order {order_name} is correct, and our team will check it." | placeholder `order_name` |

hi, hinglish and gu versions follow the register of the existing `address_*` keys in `copy.py` (use those as the style reference; gu uses Gujarati script, hinglish Roman script). The Hindi button title is "पता सही है".

- [ ] **Step 1: Write failing tests.** Template test mirrors `tests/test_v2_address_template.py` (params dict keys exactly `customer_name, order_id, pincode, city_name`; city cleaned with `_clean_city`; empty values become `EMPTY_PARAM_PLACEHOLDER` via `_normalise`). Payload test: round trip; foreign prefix and non-`gid://` return `None`; over-256 raises `ValueError`. `tests/test_copy.py` already enforces four languages, no emojis and the 20-character title cap once the keys exist.

- [ ] **Step 2: Run to verify it fails.**

- [ ] **Step 3: Implement.** `pincode_warning_params` next to `address_params` in `v2_templates.py`:

```python
V2_PINCODE_WARNING = "v2_pincode_warning"


def pincode_warning_params(
    customer_name: str, order_name: str, address: ShippingAddress
) -> tuple[dict[str, str], dict[str, str]]:
    params = _normalise(
        {
            "customer_name": customer_name,
            "order_id": order_name,
            "pincode": address.zip or "",
            "city_name": _clean_city(address.city or ""),
        }
    )
    return params, dict(params)
```

```python
# backend/app/core/pincode_payloads.py
"""Button-id encoding for the pincode review tap (template 9's quick reply and the tap prompt)."""

from typing import Final

_REVIEW_PREFIX: Final = "order:pincode:review:"
_MAX_PAYLOAD_LEN: Final = 256


def encode_review_payload(order_gid: str) -> str:
    payload = f"{_REVIEW_PREFIX}{order_gid}"
    if len(payload) > _MAX_PAYLOAD_LEN:
        raise ValueError("pincode review payload too long")
    return payload


def decode_review_payload(payload: str) -> str | None:
    if not payload.startswith(_REVIEW_PREFIX):
        return None
    gid = payload[len(_REVIEW_PREFIX) :]
    return gid if gid.startswith("gid://") else None
```

Add the four copy keys to `copy.py` in the same structure as the Plan 3 `address_*` keys.

- [ ] **Step 4: Run** the new tests and `python -m pytest tests/test_copy.py tests/test_v2_templates.py -q` — Expected: PASS.

- [ ] **Step 5: Gates and commit** (`feat(channels): pincode copy, review payload and v2_pincode_warning params`).

---

### Task 8: Flag sweep (`jobs/pincode_check.py`) and drain wiring

**Files:**
- Create: `backend/app/jobs/pincode_check.py`
- Modify: `backend/app/jobs/outbox_drain.py` (run the sweep after the address-prompt sweep, same try/except pattern, result key `pincode_checks` only when something was due)
- Test: `backend/tests/test_pincode_check_job.py`, `backend/tests/test_outbox_drain_pincode_wiring.py`

**Interfaces:**
- Consumes: Tasks 3, 4, 6; `resolve_by_gid` (`app.core.order_resolver`); `load_controls`, `load_whatsapp_config`.
- Produces:

```python
PINCODE_WARNING_DELAY: Final = timedelta(hours=2, minutes=10)
SKIPPED: Final = "skipped"
async def check_order(c: Container, gid: str, now: datetime, *, warn: bool, alert: bool) -> str
    # returns the PincodeStatus, or SKIPPED; raises on a transient failure (the caller retries)
async def run_pincode_sweep(c: Container, now: datetime | None = None) -> dict[str, int]
    # {"due": n, "ok": .., "flagged": .., "skipped": .., "retry": ..}
```

`check_order` behaviour:
1. `order = await c.shopify.get_order(gid)` (a `ShopifyError` propagates => retry).
2. Skip (record status `skipped`, `warn_due_at=None`, return `SKIPPED`) when: order missing, cancelled, dispatched, no shipping address, no mapping phone, or `resolve_by_gid(c.shopify, phone, gid)` returns `None`.
3. `result = await check_address(c.ingest, order.shipping_address)`; `await apply_pincode_tags(c.shopify, auth, result)`.
4. If `result.status != "ok"`: `claimed = await c.ingest.claim_pincode_alert(gid, now)`; when claimed and `alert`: send via `alert_owner_text(...)` using `pincode_alert_text(order.name, result, order.shipping_address.zip or "")`; on `"failed"` call `release_pincode_alert(gid)` and RAISE so the row is retried (tags are idempotent); `"sent"`/`"suppressed"` are final. When claimed and not `alert` (backfill) do not send (the backfill summarises).
5. `await c.ingest.record_pincode_check(gid, result.status, now, now + PINCODE_WARNING_DELAY if warn and order.is_cod() else None)` is the LAST write, so a raise before it leaves the row unchecked.

`run_pincode_sweep`: `rows = await c.ingest.find_unchecked_pincode(now - timedelta(hours=48), None, 25)`; per row `try: status = await check_order(c, row.order_gid, moment, warn=True, alert=True)`; count `ok` / `flagged` / `skipped`; `except Exception as exc:` log `type(exc).__name__` only; if `moment - row.created_at > timedelta(hours=6)`, `record_pincode_check(gid, "gave_up", moment, None)` (count `skipped`, itself wrapped in try/except) else count `retry`. Never lets one row stop the sweep.

- [ ] **Step 1: Write failing tests** (`tests/test_pincode_check_job.py`; copy the header block, `FakeShopify`, `_fresh` fixture and `_seed` helper from `tests/test_address_prompts_job.py`, extending `FakeShopify` with `add_tags`/`remove_tags` recorders and `get_order`; seed the SURAT directory). Cases:
  - good address: status `ok`, no tags, no alert, `record_pincode_check` stamped (a second sweep finds nothing);
  - wrong state COD: tag `pincode-mismatch`, one owner alert, `pincode_warn_due_at == now + 2h10m`;
  - same flag on prepaid: tag + alert, no warn due; soft city mismatch COD: tag + alert, no warn due;
  - invalid pincode: tag `pincode-invalid`;
  - cancelled and dispatched orders: `skipped`, no tags, no alert;
  - Shopify raises: row stays unchecked, count `retry`, next sweep retries; a row created 7h ago that keeps failing is recorded `gave_up`;
  - a poisoned row (raising `ValueError` from `get_order`) does not stop a later good row;
  - owner alert `"failed"` releases the claim, raises, row retried and alerts exactly once overall after recovery; owner number unset or send_mode suppress => `"suppressed"`, flag recorded, no retry loop;
  - orders older than 48h are NOT picked by the sweep.
  Wiring test (`tests/test_outbox_drain_pincode_wiring.py`, patterned on `tests/test_outbox_drain_address_wiring.py`): `run_outbox_drain` includes `pincode_checks` only when something was due, the pre-change result shape is untouched otherwise, and a sweep exception never stops the drain from sending queued rows.

- [ ] **Step 2: Run to verify it fails.**

- [ ] **Step 3: Implement** `jobs/pincode_check.py` per the behaviour above and add to `outbox_drain.py`, after the address-prompt block:

```python
    pincode_result: dict[str, int] | None = None
    try:
        checked = await run_pincode_sweep(c)
        pincode_result = checked if checked["due"] else None
    except Exception as exc:  # the pincode sweep must never stop the drain from sending
        logger.warning("pincode sweep failed type=%s", type(exc).__name__)
```

and before `return result`: `if pincode_result is not None: result["pincode_checks"] = pincode_result`.

- [ ] **Step 4: Run** `python -m pytest tests/test_pincode_check_job.py tests/test_outbox_drain_pincode_wiring.py tests/test_outbox_drain_address_wiring.py tests/test_outbox_drain_job.py -v` — Expected: PASS.

- [ ] **Step 5: Gates and commit** (`feat(jobs): pincode flag sweep with tags and owner alert`).

---

### Task 9: Template 9 warning sweep and drain wiring

**Files:**
- Create: `backend/app/jobs/pincode_warnings.py`
- Modify: `backend/app/jobs/address_prompts.py` (rename `_customer_name` to public `customer_name_for`, update its callers/tests), `backend/app/jobs/outbox_drain.py` (sweep + dedupe prefix + result key `pincode_warnings`)
- Test: `backend/tests/test_pincode_warnings_job.py`, extend `backend/tests/test_outbox_drain_pincode_wiring.py`

**Interfaces:**
- Produces: `async def run_pincode_warnings(c: Container, now: datetime | None = None) -> dict[str, int]` returning `{"due", "queued", "skipped", "retry"}`; dedupe key `pincode_warning:{gid}`, outbound kind `pincode_warning`.

Per-row behaviour (`_process_row`, raises on transient failure): `order = get_order(gid)`; skip reasons recorded through `finish_pincode_warning(gid, reason)`: `order_missing`, `cancelled`, `dispatched`, `no_address`, `not_cod` (`not order.is_cod()`), `fixed` (`check_address` is no longer hard). Otherwise: `lang = await stored_language(c.ingest, phone) or "en"`; `en, hi = pincode_warning_params(customer_name_for(order, address), order.name, address)`; `payload = build_payload(V2_PINCODE_WARNING, lang, en, hi, buttons=[encode_review_payload(gid)])`; `enqueue_outbound(OutboundDraft(dedupe_key=f"pincode_warning:{gid}", kind="pincode_warning", phone_e164=phone, payload_json=json.dumps(payload)))` (a `None` return = dedupe conflict = already queued); `finish_pincode_warning(gid, None)`. A row due longer than 24h that keeps failing is abandoned with reason `gave_up` (same pattern and the same `due_at` source as `run_address_prompts`).

- [ ] **Step 1: Write failing tests** (pattern: `tests/test_address_prompts_job.py`): queued row has kind `pincode_warning`, the button payload `order:pincode:review:{gid}` and the right params; Hindi customer gets the `hi` variant; two overlapping runs enqueue exactly one row; each skip reason is recorded and nothing is queued; `pincode_review_at` set => never due; a row whose address now passes is skipped `fixed`; Shopify error leaves the row due (`retry`); poisoned row does not block the next; give-up after 24h. Extend the wiring test: a queued `pincode_warning:` row is actually SENT by the drain (this fails with `bad_dedupe_key` unless `("pincode_warning:",)` is added to `_DEDUPE_PREFIXES` in `outbox_drain.py`, exactly the Plan 3 `address_prompt:` gap), send_mode shadow/allowlist suppresses it like every other row, and the result key `pincode_warnings` appears only when something was due.

- [ ] **Step 2: Run to verify it fails.**

- [ ] **Step 3: Implement** `jobs/pincode_warnings.py` (structure copied from `jobs/address_prompts.py`), add the dedupe prefix constant next to `_ADDRESS_PROMPT_DEDUPE_PREFIXES` and into `_DEDUPE_PREFIXES`, and run the sweep in its own try/except after the pincode sweep (the warning sweep runs AFTER the flag sweep so a fresh flag's warning is never due in the same tick).

- [ ] **Step 4: Run** `python -m pytest tests/test_pincode_warnings_job.py tests/test_outbox_drain_pincode_wiring.py tests/test_address_prompts_job.py tests/test_outbox_drain_job.py -v` — Expected: PASS.

- [ ] **Step 5: Gates and commit** (`feat(jobs): template 9 pincode warning sweep for COD hard flags`).

---

### Task 10: Customer taps (review button and the hard-flag prompt)

**Files:**
- Modify: `backend/app/core/order_actions.py`
- Test: `backend/tests/core/test_pincode_taps.py`

**Interfaces:**
- Consumes: Tasks 6, 7; existing `_handle_address_ok`, `_parse_payload`, `_MUTATION_AUDIT_ACTION`, `safe_send_text`, `safe_send_buttons`, `_has_any_tag`.
- Produces: action `pincode_review` (payload via `decode_review_payload`), `_handle_pincode_review`, the reworked hard-flag branch in `_handle_address_ok`.

Behaviour:
- `_parse_payload`: add, before the address prefixes, `review_gid = decode_review_payload(payload); if review_gid is not None: return ("pincode_review", review_gid)`; update the docstring action list.
- `dispatch_button`: `elif action == "pincode_review": await _handle_pincode_review(c, cfg, event, auth, lang, gid)`. `_MUTATION_AUDIT_ACTION["pincode_review"] = PINCODE_REVIEW_ACTION`.
- `_handle_pincode_review`: cancelled => `already_cancelled` reply; if the live order already has `pincode-review` => idempotent: reply `pincode_review_done` (no second mutation); else `add_tags(auth, [PINCODE_REVIEW_TAG])`, `ingest.mark_pincode_review(gid, now)`, `record_order_action(gid, PINCODE_REVIEW_ACTION, wa_id, message_id, "ok", None)`, reply `copy_for("pincode_review_done", lang).format(order_name=order.name)`. The mismatch/invalid tags stay. No other change to the order.
- `_handle_address_ok`: replace the Plan 3 `pincode_gate` problem reply with: when `order.shipping_address` exists, `result = await check_address(c.ingest, order.shipping_address)`; if `is_hard(result.status)`: send (via `safe_send_buttons`) the prompt with ONE button `[(encode_review_payload(gid), copy_for("pincode_review_title", lang))]` — text `pincode_tap_prompt` formatted with `pincode, place, state, city` when `result.expected_place` is set, else `pincode_tap_prompt_invalid` formatted with `pincode`; do NOT add `address-confirmed`; return. A SOFT or `ok` result continues to the existing confirm path (tag `address-confirmed`). (`pincode_gate` is no longer called from the tap; keep the gate for the chat flow.)

- [ ] **Step 1: Write failing tests** (`tests/core/test_pincode_taps.py`, harness and fakes as in `tests/core/test_address_taps.py`): review tap adds `pincode-review`, stamps `pincode_review_at`, audits `pincode_review`, replies done, leaves `pincode-mismatch`; re-tap adds nothing (assert `add_tags` called once in total); cancelled order is refused with no tag; a foreign phone gets the non-enumerable `not_found` and no mutation; `ShopifyError` on `add_tags` replies the existing fallback and audits `error`; hard-flagged order tapping "Address is Correct" gets the prompt text with the review button and NO `address-confirmed` tag; invalid pincode uses the `_invalid` prompt; a SOFT city mismatch still confirms and tags `address-confirmed`; a passing address confirms as before; a malformed review payload (`order:pincode:review:notagid`) hits the generic safe reply with no mutation.

- [ ] **Step 2: Run to verify it fails.**

- [ ] **Step 3: Implement** the changes above.

- [ ] **Step 4: Run** `python -m pytest tests/core/test_pincode_taps.py tests/core/test_address_taps.py tests/core -q` — Expected: PASS (Plan 3 tap tests that relied on the old no-op gate need directory seeding or an updated expectation, nothing weakened).

- [ ] **Step 5: Gates and commit** (`feat(core): pincode review tap and hard-flag prompt on Address is Correct`).

---

### Task 11: Courier address-failure signal

**Files:**
- Modify: `backend/app/core/rto_reason.py` (add `is_address_failure(text: str | None) -> bool`, true when the SAME address rule that `rto_reason` already uses matches; reuse the rule, do not duplicate the regex), `backend/app/jobs/tracking_sweep.py`
- Create: `backend/app/jobs/address_failure.py`
- Test: `backend/tests/test_address_failure_job.py`, `backend/tests/core/test_rto_reason.py` (extend)

**Interfaces:**
- Produces: `async def flag_address_failure(c: Container, order_gid: str, now: datetime) -> bool`.

Behaviour: `claim_address_failed_alert(gid, now)` (first wins; else return False). Then, inside one try: `phone = await c.ingest.get_mapping_phone(gid)`; `auth = await resolve_by_gid(c.shopify, phone, gid)` (None => skip tagging); `add_tags(auth, [ADDRESS_FAILED_TAG])` when absent; then `alert_owner_text(...)` with `address_failed_alert_text(order.name)`. A `"failed"` alert releases the claim (`release_address_failed_alert`) so the next sweep retries. A tag failure is logged by type and does not stop the alert. No customer message, no other mutation.

`tracking_sweep._check_one`: after `fetch_tracking` succeeds, `scan_text = tracking.last_scan_remark or tracking.last_scan`; `if is_address_failure(scan_text):` call `flag_address_failure` inside its own try/except that logs `type(exc).__name__` only (the sweep's result dict keys stay unchanged).

- [ ] **Step 1: Write failing tests:** `is_address_failure` true for "incorrect address", "address not found", "consignee unknown" and false for "customer refused", `None`, "" (extend the existing rto reason tests, same inputs as the current address cases); job: first signal tags `address-failed` and alerts once, a second sweep with the same text does nothing (claim), a failed alert releases the claim and a later run alerts, owner unset => suppressed and still claimed, an unauthorised/missing order never tags; sweep test: a row whose scan text is an address failure triggers `flag_address_failure` exactly once and a raising `flag_address_failure` does not fail the row (the existing `tracking_sweep` result counts stay identical).

- [ ] **Step 2: Run to verify it fails.**

- [ ] **Step 3: Implement.**

- [ ] **Step 4: Run** `python -m pytest tests/test_address_failure_job.py tests/test_tracking_sweep_job.py tests/core/test_rto_reason.py -v` — Expected: PASS.

- [ ] **Step 5: Gates and commit** (`feat(jobs): courier address-failure tag and owner alert`).

---

### Task 12: Admin alias editor

**Files:**
- Modify: `backend/app/admin/router.py`, `backend/app/admin/static/index.html`, `backend/app/admin/static/admin.js`
- Test: `backend/tests/admin/test_pincode_aliases.py`

**Interfaces:**
- Produces (all `dependencies=[Depends(require_admin)]`, like the knowledge endpoints): `GET /admin/pincode-aliases` -> `{"aliases": [{"id", "scope", "key", "accepted_name"}]}` (newest first, at most 500); `POST /admin/pincode-aliases` body `{"scope": "pincode"|"district", "key": str, "accepted_name": str}` -> `{"ok": true}`; `DELETE /admin/pincode-aliases/{alias_id}` -> `{"ok": true}` or 404.

Validation (Pydantic model + validators): `scope` is a `Literal`; for `pincode` the key must pass `is_valid_pincode`; for `district` the key is stored as `name_key(key)` and must be non-empty after that; `accepted_name` is stripped, 1 to 80 characters, no control or format characters (`unicodedata.category` starting with `C`) and `name_key(accepted_name)` must be non-empty; invalid input => 422. Duplicate adds are idempotent (store `ON CONFLICT DO NOTHING`).

UI: a small "Pincode aliases" section (table of aliases with a delete button, and a form with scope select, key, accepted name) following the existing panel conventions in `index.html`/`admin.js`; text is inserted with `textContent` (never `innerHTML`).

- [ ] **Step 1: Write failing tests** (`tests/admin/test_pincode_aliases.py`, fixtures as in `tests/admin/test_knowledge_endpoints.py`): unauthenticated requests get 401 on all three endpoints; add + list round trip; district key stored normalised ("Surat City" -> "surat"); invalid pincode key, empty/over-long/control-character name, bad scope => 422; duplicate add keeps one row; delete returns ok then 404; a mutation is covered by the audit logging the same way knowledge writes are (assert per `tests/admin/test_audit_logging.py` conventions if the router audits writes).

- [ ] **Step 2: Run to verify it fails.**

- [ ] **Step 3: Implement** the endpoints, the model and the panel.

- [ ] **Step 4: Run** `python -m pytest tests/admin -q` — Expected: PASS.

- [ ] **Step 5: Gates and commit** (`feat(admin): pincode alias editor`).

---

### Task 13: One-time re-check of existing open orders (owner-run)

**Files:**
- Create: `backend/app/jobs/pincode_backfill.py`, `backend/scripts/backfill_pincode_check.py`
- Test: `backend/tests/test_pincode_backfill.py`

**Interfaces:**
- Produces: `async def run_pincode_backfill(c: Container, now: datetime | None = None, *, pause: float = 0.2) -> dict[str, int]` returning `{"checked", "ok", "flagged", "skipped", "errors"}`.

Behaviour: loop `rows = await c.ingest.find_unchecked_pincode(None, now - timedelta(hours=48), 100)` until empty, per row `check_order(c, gid, now, warn=False, alert=False)` (no template 9 for backfilled orders, no per-order alert; `check_order` still claims `pincode_alerted_at` so a later sweep cannot alert them); a per-row exception records `gave_up`, counts `errors` and continues; `await asyncio.sleep(pause)` between rows. After the loop, if anything was flagged send ONE owner summary through `alert_owner_text` ("Thetavas bot: pincode re-check of open orders: N checked, M flagged (names: #1001, #1002, ... up to 20)." single line), with the flagged order names collected as the loop runs. The script `main()` builds the container, runs it, prints the counts, and its docstring says it is OWNER-RUN once, after the migration and the directory load.

- [ ] **Step 1: Write failing tests:** only orders older than 48h and unchecked are processed; flagged ones are tagged, claimed (a second backfill and the sweep both leave them alone) and produce exactly ONE summary alert listing at most 20 names; cancelled/dispatched are `skipped`; no warning due time is recorded; a raising row counts `errors` and the loop finishes; zero flagged => no alert.

- [ ] **Step 2: Run to verify it fails.**

- [ ] **Step 3: Implement.**

- [ ] **Step 4: Run** `python -m pytest tests/test_pincode_backfill.py -v` — Expected: PASS.

- [ ] **Step 5: Gates and commit** (`feat(scripts): one-time pincode re-check of open orders`).

---

### Task 14: End-to-end integration, safety review, docs

**Files:**
- Test: `backend/tests/test_pincode_flow_e2e.py`
- Modify: `docs/FR/_pipeline_status.md`, `docs/memory/component_registry.md`, `docs/memory/api_registry.md`, `docs/memory/error_learnings.md` (via the `doc-updater` agent)

- [ ] **Step 1: Write the end-to-end tests** (in-memory container, fake Meta sender, fake Shopify, seeded directory), covering spec section 11:
  - COD order, wrong state: drain flags it (tag, ONE owner alert), nothing sent to the customer at +1h, template 9 queued and sent at +2h15m with the `order:pincode:review:{gid}` button, no further send at +3h; the warning is never sent twice across overlapping drains;
  - customer fixes via chat before +2h (offer, then "Yes, update address" tap): tags removed, stored status `ok`, no template 9; the chat change with a HARD-failing new pincode is refused with the reason, with a SOFT city mismatch allowed;
  - prepaid wrong state: tag + owner alert, no template 9 ever; soft city mismatch on COD: tag + alert, no template 9;
  - "Address is Correct" tap on a hard-flagged order: prompt with the review button, no `address-confirmed`; then the review tap: `pincode-review` added, the warning never sent afterwards;
  - cancelled or dispatched before the due time: warning skipped with the recorded reason;
  - courier address-failure text: `address-failed` + one alert, repeated sweeps do nothing more;
  - send_mode shadow / allowlist miss: template 9 row suppressed by the existing drain policy, tap replies unaffected;
  - nothing is ever cancelled: assert `cancel_order` is never called anywhere in the e2e suite;
  - `run_outbox_drain` result with nothing due equals the pre-change shape.

- [ ] **Step 2: Run the entire suite and the quality gates**

Run: `python -m pytest -q`, `python -m ruff check app tests`, `python -m ruff format --check <files added or changed by this plan>`, `python -m mypy app`. Expected: all green. Then the no-secrets compliance grep over every new or changed file in `app/`: it must return empty.

- [ ] **Step 3: Review gates.** Dispatch `code-reviewer` on the changed files, then `security-reviewer` (sensitive surfaces: tag mutations from system jobs, ownership via `resolve_by_gid`, owner alert content, admin alias input validation and XSS, directory/alias SQL, review-tap forging, migration). Fix findings through the `developer` agent and re-run Step 2.

- [ ] **Step 4: Docs.** Dispatch `doc-updater` to update the registries and `docs/FR/_pipeline_status.md` (Plan 4 status, the owner-run migration `add_pincode_verification` and the directory load as PENDING OWNER ACTION, the go-live checklist below, the spec deviations above, and the deferred items). Append any non-obvious findings to `docs/memory/error_learnings.md`.

- [ ] **Step 5: Commit**

```bash
git add backend/tests/test_pincode_flow_e2e.py docs
git commit -m "test(pincode): end-to-end matrix; docs: Plan 4 registries and status

Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

---

## Go-live checklist (owner actions, NOT automated)

1. Download the India Post "All India Pincode Directory" CSV from data.gov.in. Confirm the Plan 4 migration (the `add_pincode_verification` block at the tail of `backend/app/store/schema.sql`: `pincode_directory`, `pincode_aliases`, eight `order_mappings` columns, indexes) and the target project with Claude, apply it BEFORE deploying the code, then run `python scripts/load_pincode_directory.py <csv>` (the loader reports loaded and skipped counts). Do not let an agent apply either step without your confirmation (CRITICAL RULE 5).
2. Confirm `owner_alert_number` is set in the admin controls so alerts reach WhatsApp (an unset number silently disables the alerts, by design).
3. Confirm in Meta that `v2_pincode_warning` is Active in English and Hindi (as of 2026-12-20 it was, quality rating pending).
4. Deploy; check the first `outbox_drain` runs are green and return `pincode_checks` / `pincode_warnings` once something is due.
5. Run `python scripts/backfill_pincode_check.py` once; review the single summary alert and the flagged orders, and add aliases in the admin panel for false city flags.
6. No `git push` until the owner approves (Vercel auto-deploys from `main`).

## Deferred (not in this plan)

- COD auto-cancel and template 10 (`v2_cancelled`); the `cancel-review` tag for prepaid; promoting the soft city rule to customer-facing.
- Admin manual-resend entry for `v2_pincode_warning` in `admin/template_catalog.py` (add only if the owner asks).
- Gujarati template variants (the Gujarati chat copy ships; Meta templates stay en/hi).
- A strict (raising) variant of `resolve_by_gid` for jobs: today a Shopify outage during the second fetch in `check_order` records the row as `skipped`; the first `get_order` raises correctly, so only a failure between the two fetches is affected.
