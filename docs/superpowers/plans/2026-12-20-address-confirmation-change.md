# Address Confirmation and Change (Plan 3) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking. Per CLAUDE.md, ALL app code (`backend/app/**`) is written by the `developer` agent, never the main conversation. Every task is TDD: RED, then GREEN, then refactor.

**Goal:** Send the approved `v2_address` template ("Confirm Delivery Address") 10 to 15 minutes after the order confirmation (immediately on a COD Confirm tap), tag `address-confirmed` on the "Address is Correct" tap, and let a customer correct their shipping address in chat through a read-back plus a deterministic "Yes, update address" tap that is the only thing that runs `orderUpdate`.

**Architecture:** A due-time column on `order_mappings` is set by the outbox drain when the order push is sent (and pulled forward by a COD Confirm tap). A sweep run at the start of each 5-minute `outbox_drain` re-fetches the order live and enqueues the template through the existing outbox (so send_mode, allowlist and the stale guard apply). A new `address_change` intent routes to a new LLM agent that reports FACTS only (changed fields); a deterministic `core/address_flow.py` merges them over the live Shopify address, validates, stores a short-lived pending address and offers one button. The button tap re-fetches, ownership-checks, atomically consumes the pending row and runs `orderUpdate`. Mirrors the existing size-change flow end to end.

**Tech Stack:** Python 3.12, FastAPI, Pydantic v2, asyncpg (Postgres) plus in-memory stores, httpx, Shopify Admin GraphQL 2026-07, Meta WhatsApp Cloud API, pytest + pytest-asyncio (`asyncio_mode = auto`), ruff, mypy.

## Global Constraints

Copied from the spec (`docs/superpowers/specs/2026-12-20-address-confirmation-change-design.md`) and CLAUDE.md. Every task implicitly includes these.

- The LLM never mutates. It classifies intent and extracts changed fields only. Only the deterministic button tap runs `orderUpdate` or `tagsAdd`.
- Re-fetch the order from Shopify before every step; ownership check (`resolve_by_gid`, which builds `AuthorizedOrder`) before revealing or changing anything.
- Every customer-facing send goes through the outbox (send_mode, allowlist, stale guard). Button-tap replies use the existing `safe_send_text` / `safe_send_buttons` (already under the send policy).
- Template 8 name is `v2_address`; variables (named, no newlines): `customer_name, order_id, address_line, city_name, state_name, pincode, phone_number`; quick-reply "Address is Correct" / "पता सही है". Approved in Meta in English and Hindi.
- Template 8 timing: prepaid at order push +10 min; COD immediately on the Confirm tap, else +10 min. Real delay 10 to 15 min (5-minute drain). Sent at most once per order. Skip if cancelled or fulfilled/dispatched at send time.
- Tags: `address-confirmed` (tap) and `address-updated` (successful change). Order-action audit labels: `address_confirm`, `address_update`.
- A chat address change replaces the FULL address, merged: LLM extracts only changed fields; merge over the live Shopify address; name and phone stay unless supplied.
- Validator: 6-digit pincode (`[1-9]\d{5}`), valid Indian 10-digit mobile, address line, city and state present. `orderUpdate` takes `provinceCode` and `countryCode` (not a free-text state), so a changed state must map to a Shopify province code or the customer is asked for the state.
- Dispatched or cancelled order: no change; polite refusal plus the existing handoff/case alert for the team (dispatched).
- Button titles at most 20 characters; button ids at most 256 characters; copy needs all four languages (`en`, `hi`, `hinglish`, `gu`) and no emojis (`tests/test_copy.py` enforces both).
- No secrets in code or logs; log exception TYPE only, never customer address, phone or message text.
- DB migrations are OWNER-RUN and are NOT applied by the app. Confirm with the owner before applying (CRITICAL RULE 5). Do not edit Vercel config. No `git push` without explicit owner approval.
- Style: Python 3.12 full type hints, `ruff` + `mypy` clean, no `print`, no bare `except:`, Pydantic or frozen dataclasses for data, `async def` for I/O. `core/` depends on Protocols, never on `store.memory`/`store.postgres`.
- Plan 4 hook: a single `pincode_gate` function (a no-op returning no problems) is called in two places (the change validation and the "Address is Correct" tap) so Plan 4 attaches without restructuring.

## File Structure

| File | Action | Responsibility |
|---|---|---|
| `backend/app/shopify/models.py` | Modify | `ShippingAddress` dataclass; `Order.shipping_address`; `Order.is_dispatched()` |
| `backend/app/shopify/client.py` | Modify | select/parse shipping address fields; `update_shipping_address` (orderUpdate) |
| `backend/app/core/address_rules.py` | Create | merge, validate, state-code map, read-back formatting, tag/action constants (pure) |
| `backend/app/core/address_payloads.py` | Create | button payload encode/decode (`order:address:ok:`, `order:addr:update:`) |
| `backend/app/core/address_gate.py` | Create | `pincode_gate` no-op Plan 4 hook |
| `backend/app/core/address_flow.py` | Create | offer step (`evaluate_address_change`), commit step (`commit_pending_address`) |
| `backend/app/agents/address.py` | Create | LLM agent reporting changed-field FACTS only |
| `backend/app/agents/router.py` | Modify | add `address_change` intent |
| `backend/app/agents/base.py` | Modify | `AgentReply.address_change` field |
| `backend/app/core/conversation.py` | Modify | resolve live orders for the intent; dispatch agent; run offer step |
| `backend/app/core/order_actions.py` | Modify | parse and dispatch the two new taps; COD tap pulls the due time forward |
| `backend/app/channels/copy.py` | Modify | new copy keys (4 languages) |
| `backend/app/channels/v2_templates.py` | Modify | `V2_ADDRESS`, `address_params` |
| `backend/app/jobs/address_prompts.py` | Create | due-time sweep that queues template 8 |
| `backend/app/jobs/outbox_drain.py` | Modify | set due time on order push sent; run the sweep before claiming |
| `backend/app/store/base.py` | Modify | Protocol methods and dataclasses |
| `backend/app/store/memory.py` | Modify | in-memory implementations |
| `backend/app/store/postgres.py` | Modify | Postgres implementations |
| `backend/app/store/schema.sql` | Modify | columns and `pending_address_changes` table (owner-run migration) |
| `backend/tests/**` | Create/Modify | one test file per unit, listed in each task |

Working directory for all commands: `d:\bhvaesh_automation\backend`. Test command: `python -m pytest <path> -v`. Gate before each commit: `python -m ruff check app tests`, `python -m ruff format --check app tests`, `python -m mypy app`.

---

### Task 1: Shipping address on the Order model and Shopify read

**Files:**
- Modify: `backend/app/shopify/models.py` (add `ShippingAddress` before `Order`; add field and method to `Order`)
- Modify: `backend/app/shopify/client.py:63-83` (`ORDER_FIELDS`), `:243-267` (`_order_from_node`)
- Modify: `backend/app/core/order_actions.py:79-82` (`_is_dispatched` delegates to the new method)
- Test: `backend/tests/test_shipping_address.py`

**Interfaces:**
- Produces: `ShippingAddress(first_name, last_name, address1, address2, city, province, province_code, zip, country_code, phone)` (frozen dataclass, all `str | None`); `Order.shipping_address: ShippingAddress | None = None`; `Order.is_dispatched() -> bool` (True unless fulfillment status is None or "UNFULFILLED", case-insensitive).

- [ ] **Step 1: Write the failing test**

```python
# backend/tests/test_shipping_address.py
from dataclasses import replace

from app.shopify.client import ORDER_FIELDS, _order_from_node
from app.shopify.models import Order, ShippingAddress


def _node(shipping: dict | None) -> dict:
    return {
        "id": "gid://shopify/Order/1",
        "name": "tavas1",
        "shippingAddress": shipping,
    }


def test_order_fields_select_the_address_parts_orderupdate_needs() -> None:
    for field in ("firstName", "lastName", "provinceCode", "countryCodeV2", "zip", "address1"):
        assert field in ORDER_FIELDS


def test_shipping_address_parsed_from_node() -> None:
    order = _order_from_node(
        _node(
            {
                "firstName": "Suman",
                "lastName": "Shah",
                "phone": "+919664290413",
                "address1": "12 Ring Road",
                "address2": "Near Park",
                "city": "Surat",
                "province": "Gujarat",
                "provinceCode": "GJ",
                "zip": "395007",
                "country": "India",
                "countryCodeV2": "IN",
            }
        )
    )
    assert order.shipping_address == ShippingAddress(
        first_name="Suman",
        last_name="Shah",
        address1="12 Ring Road",
        address2="Near Park",
        city="Surat",
        province="Gujarat",
        province_code="GJ",
        zip="395007",
        country_code="IN",
        phone="+919664290413",
    )


def test_missing_shipping_address_is_none() -> None:
    assert _order_from_node(_node(None)).shipping_address is None


def _order(status: str | None) -> Order:
    return Order(
        gid="g",
        name="n",
        email=None,
        phone=None,
        shipping_phone=None,
        billing_phone=None,
        financial_status=None,
        fulfillment_status=status,
        cancelled_at=None,
        tags=(),
        payment_gateway_names=(),
        total=None,
        customer_locale=None,
    )


def test_is_dispatched_only_for_fulfilled_states() -> None:
    assert not _order(None).is_dispatched()
    assert not _order("UNFULFILLED").is_dispatched()
    assert not _order("unfulfilled").is_dispatched()
    assert _order("FULFILLED").is_dispatched()
    assert _order("PARTIALLY_FULFILLED").is_dispatched()
    assert replace(_order("IN_PROGRESS")).is_dispatched()
```

- [ ] **Step 2: Run to verify it fails**

Run: `python -m pytest tests/test_shipping_address.py -v`
Expected: FAIL (`ImportError: cannot import name 'ShippingAddress'`).

- [ ] **Step 3: Implement**

In `models.py`, add above `class Order`:

```python
@dataclass(frozen=True)
class ShippingAddress:
    """An order's shipping address as Shopify holds it (live read only; the DB mirror does not
    carry it). ``province_code`` and ``country_code`` are what ``orderUpdate`` writes back."""

    first_name: str | None
    last_name: str | None
    address1: str | None
    address2: str | None
    city: str | None
    province: str | None
    province_code: str | None
    zip: str | None
    country_code: str | None
    phone: str | None
```

On `Order`, add after `fulfillments` (keeps the defaulted-field order valid):

```python
    # Live GraphQL read only (None on webhook/mirror parses). The address flow reads it.
    shipping_address: ShippingAddress | None = None
```

and a method next to `is_cancelled`:

```python
    def is_dispatched(self) -> bool:
        """True once Shopify shows any fulfillment state beyond unfulfilled (conservative)."""
        status = self.fulfillment_status
        normalized = status.upper() if isinstance(status, str) else status
        return normalized not in (None, "UNFULFILLED")
```

In `client.py` change the `shippingAddress` selection in `ORDER_FIELDS` to:
`"shippingAddress { firstName lastName phone address1 address2 city province provinceCode zip country countryCodeV2 } "`
Add a helper and use it in `_order_from_node` (`shipping_address=_shipping_address_from_node(node)`):

```python
def _shipping_address_from_node(node: dict[str, Any]) -> ShippingAddress | None:
    raw = node.get("shippingAddress")
    if not isinstance(raw, dict):
        return None
    return ShippingAddress(
        first_name=raw.get("firstName"),
        last_name=raw.get("lastName"),
        address1=raw.get("address1"),
        address2=raw.get("address2"),
        city=raw.get("city"),
        province=raw.get("province"),
        province_code=raw.get("provinceCode"),
        zip=raw.get("zip"),
        country_code=raw.get("countryCodeV2"),
        phone=raw.get("phone"),
    )
```

Import `ShippingAddress` in `client.py`. In `order_actions.py` replace the body of `_is_dispatched` with `return order.is_dispatched()` (keep the function; other call sites use it) and drop the now-unused `_CANCELLABLE_FULFILLMENT` only if nothing else references it (grep first).

- [ ] **Step 4: Run to verify pass, plus the regression files**

Run: `python -m pytest tests/test_shipping_address.py tests/test_client_reads.py tests/test_client_mutations.py tests/core/test_button_dispatch.py -v`
Expected: PASS. If an existing test asserts the exact `ORDER_FIELDS` text, update that assertion to the new string.

- [ ] **Step 5: Commit**

```bash
git add backend/app/shopify/models.py backend/app/shopify/client.py backend/app/core/order_actions.py backend/tests/test_shipping_address.py
git commit -m "feat(shopify): read the order shipping address and expose Order.is_dispatched

Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

---

### Task 2: Pure address rules (merge, validate, state codes, read-back)

**Files:**
- Create: `backend/app/core/address_rules.py`
- Test: `backend/tests/core/test_address_rules.py`

**Interfaces:**
- Consumes: `ShippingAddress` (Task 1), `normalize_phone` from `app.core.phone`.
- Produces:
  - constants `ADDRESS_CONFIRMED_TAG = "address-confirmed"`, `ADDRESS_UPDATED_TAG = "address-updated"`, `ADDRESS_CONFIRM_ACTION = "address_confirm"`, `ADDRESS_UPDATE_ACTION = "address_update"`.
  - `AddressChanges(address1, address2, city, state, pincode, phone)` frozen dataclass, all `str | None = None`; `.is_empty() -> bool`.
  - `AddressProblem = Literal["address1", "city", "state", "pincode", "phone"]`.
  - `province_code_for(state: str) -> str | None`.
  - `merge_address(current: ShippingAddress, changes: AddressChanges, default_phone: str | None = None) -> ShippingAddress`.
  - `validate_address(address: ShippingAddress) -> tuple[AddressProblem, ...]` (order: address1, city, state, pincode, phone).
  - `format_address(address: ShippingAddress) -> str` (multi-line read-back; no name).
  - `address_line(address: ShippingAddress) -> str` (address1 plus address2, comma-joined, for the template).

- [ ] **Step 1: Write the failing tests**

```python
# backend/tests/core/test_address_rules.py
import pytest

from app.core.address_rules import (
    AddressChanges,
    address_line,
    format_address,
    merge_address,
    province_code_for,
    validate_address,
)
from app.shopify.models import ShippingAddress

CURRENT = ShippingAddress(
    first_name="Suman",
    last_name="Shah",
    address1="12 Ring Road",
    address2="Near Park",
    city="Surat",
    province="Gujarat",
    province_code="GJ",
    zip="395007",
    country_code="IN",
    phone="+919664290413",
)


def test_merge_replaces_only_changed_fields() -> None:
    merged = merge_address(CURRENT, AddressChanges(address1="45 Station Road"))
    assert merged.address1 == "45 Station Road"
    assert merged.address2 == "Near Park"
    assert merged.city == "Surat"
    assert merged.zip == "395007"
    assert merged.first_name == "Suman"
    assert merged.phone == "+919664290413"


def test_merge_strips_spaces_from_pincode() -> None:
    assert merge_address(CURRENT, AddressChanges(pincode="395 003")).zip == "395003"


def test_merge_state_updates_province_and_code() -> None:
    merged = merge_address(CURRENT, AddressChanges(state="Maharashtra"))
    assert merged.province == "Maharashtra"
    assert merged.province_code == "MH"


def test_merge_unknown_state_clears_the_code() -> None:
    merged = merge_address(CURRENT, AddressChanges(state="Atlantis"))
    assert merged.province == "Atlantis"
    assert merged.province_code is None
    assert "state" in validate_address(merged)


def test_merge_fills_missing_phone_from_default() -> None:
    bare = ShippingAddress(**{**CURRENT.__dict__, "phone": None})
    assert merge_address(bare, AddressChanges(), "+919664290413").phone == "+919664290413"


def test_merge_phone_change_wins_over_default() -> None:
    merged = merge_address(CURRENT, AddressChanges(phone="98765 43210"), "+919664290413")
    assert merged.phone == "98765 43210"


def test_valid_address_has_no_problems() -> None:
    assert validate_address(CURRENT) == ()


@pytest.mark.parametrize(
    ("changes", "problem"),
    [
        (AddressChanges(pincode="39500"), "pincode"),
        (AddressChanges(pincode="0395007"), "pincode"),
        (AddressChanges(pincode="ABCDEF"), "pincode"),
        (AddressChanges(phone="12345"), "phone"),
        (AddressChanges(phone="5664290413"), "phone"),
    ],
)
def test_bad_values_are_flagged(changes: AddressChanges, problem: str) -> None:
    assert problem in validate_address(merge_address(CURRENT, changes))


def test_blank_required_fields_are_flagged_in_order() -> None:
    blank = ShippingAddress(**{**CURRENT.__dict__, "address1": " ", "city": None})
    assert validate_address(blank) == ("address1", "city")


def test_phone_without_country_code_is_accepted_when_it_is_a_valid_mobile() -> None:
    merged = merge_address(CURRENT, AddressChanges(phone="9876543210"))
    assert validate_address(merged) == ()


def test_province_code_lookup_is_case_and_space_insensitive() -> None:
    assert province_code_for("  gujarat ") == "GJ"
    assert province_code_for("Delhi") == "DL"
    assert province_code_for("") is None


def test_format_address_and_address_line() -> None:
    text = format_address(CURRENT)
    assert "12 Ring Road" in text
    assert "Surat, Gujarat - 395007" in text
    assert "Suman" not in text
    assert address_line(CURRENT) == "12 Ring Road, Near Park"
    assert address_line(ShippingAddress(**{**CURRENT.__dict__, "address2": None})) == (
        "12 Ring Road"
    )


def test_changes_is_empty() -> None:
    assert AddressChanges().is_empty()
    assert not AddressChanges(city="Surat").is_empty()
```

- [ ] **Step 2: Run to verify it fails**

Run: `python -m pytest tests/core/test_address_rules.py -v`
Expected: FAIL (`ModuleNotFoundError: app.core.address_rules`).

- [ ] **Step 3: Implement**

```python
# backend/app/core/address_rules.py
"""Deterministic address rules for the address confirmation / change flow.

Pure functions over ``ShippingAddress`` -- no I/O, no framework, no store imports. The LLM only
supplies ``AddressChanges`` (what the customer typed); merge, validation and the read-back text
are decided here. Shopify's ``orderUpdate`` writes ``provinceCode`` (not a free-text state), so a
changed state must map through ``INDIA_STATE_CODES`` or the customer is asked for the state.
"""

import re
from dataclasses import dataclass, replace
from typing import Final, Literal

from app.core.phone import normalize_phone
from app.shopify.models import ShippingAddress

ADDRESS_CONFIRMED_TAG: Final = "address-confirmed"
ADDRESS_UPDATED_TAG: Final = "address-updated"
ADDRESS_CONFIRM_ACTION: Final = "address_confirm"
ADDRESS_UPDATE_ACTION: Final = "address_update"

AddressProblem = Literal["address1", "city", "state", "pincode", "phone"]

_PINCODE_RE: Final = re.compile(r"[1-9]\d{5}")
_INDIAN_MOBILE_RE: Final = re.compile(r"\+91[6-9]\d{9}")
_WHITESPACE_RE: Final = re.compile(r"\s+")

# Casefolded state / union-territory name -> Shopify provinceCode for India.
INDIA_STATE_CODES: Final[dict[str, str]] = {
    "andaman and nicobar islands": "AN",
    "andhra pradesh": "AP",
    "arunachal pradesh": "AR",
    "assam": "AS",
    "bihar": "BR",
    "chandigarh": "CH",
    "chhattisgarh": "CG",
    "dadra and nagar haveli": "DN",
    "daman and diu": "DD",
    "delhi": "DL",
    "new delhi": "DL",
    "goa": "GA",
    "gujarat": "GJ",
    "haryana": "HR",
    "himachal pradesh": "HP",
    "jammu and kashmir": "JK",
    "jharkhand": "JH",
    "karnataka": "KA",
    "kerala": "KL",
    "ladakh": "LA",
    "lakshadweep": "LD",
    "madhya pradesh": "MP",
    "maharashtra": "MH",
    "manipur": "MN",
    "meghalaya": "ML",
    "mizoram": "MZ",
    "nagaland": "NL",
    "odisha": "OR",
    "orissa": "OR",
    "puducherry": "PY",
    "pondicherry": "PY",
    "punjab": "PB",
    "rajasthan": "RJ",
    "sikkim": "SK",
    "tamil nadu": "TN",
    "telangana": "TS",
    "tripura": "TR",
    "uttar pradesh": "UP",
    "uttarakhand": "UK",
    "west bengal": "WB",
}


@dataclass(frozen=True)
class AddressChanges:
    """The fields a customer stated in chat (None = not stated). Facts only, from the LLM."""

    address1: str | None = None
    address2: str | None = None
    city: str | None = None
    state: str | None = None
    pincode: str | None = None
    phone: str | None = None

    def is_empty(self) -> bool:
        return all(
            value is None
            for value in (
                self.address1,
                self.address2,
                self.city,
                self.state,
                self.pincode,
                self.phone,
            )
        )


def _clean(value: str | None) -> str:
    return _WHITESPACE_RE.sub(" ", value or "").strip()


def province_code_for(state: str) -> str | None:
    return INDIA_STATE_CODES.get(_clean(state).casefold())


def merge_address(
    current: ShippingAddress, changes: AddressChanges, default_phone: str | None = None
) -> ShippingAddress:
    """Overlay the stated fields on the live address. A blank current phone falls back to
    ``default_phone`` (the verified chat number); a stated phone always wins."""
    merged = current
    if changes.address1 is not None:
        merged = replace(merged, address1=_clean(changes.address1))
    if changes.address2 is not None:
        merged = replace(merged, address2=_clean(changes.address2) or None)
    if changes.city is not None:
        merged = replace(merged, city=_clean(changes.city))
    if changes.state is not None:
        state = _clean(changes.state)
        merged = replace(merged, province=state, province_code=province_code_for(state))
    if changes.pincode is not None:
        merged = replace(merged, zip=_WHITESPACE_RE.sub("", changes.pincode))
    if changes.phone is not None:
        merged = replace(merged, phone=_clean(changes.phone))
    elif not _clean(merged.phone) and default_phone:
        merged = replace(merged, phone=default_phone)
    return merged


def validate_address(address: ShippingAddress) -> tuple[AddressProblem, ...]:
    problems: list[AddressProblem] = []
    if not _clean(address.address1):
        problems.append("address1")
    if not _clean(address.city):
        problems.append("city")
    if not _clean(address.province) or not address.province_code:
        problems.append("state")
    if _PINCODE_RE.fullmatch(address.zip or "") is None:
        problems.append("pincode")
    phone = normalize_phone(address.phone)
    if phone is None or _INDIAN_MOBILE_RE.fullmatch(phone) is None:
        problems.append("phone")
    return tuple(problems)


def address_line(address: ShippingAddress) -> str:
    parts = [_clean(address.address1), _clean(address.address2)]
    return ", ".join(part for part in parts if part)


def format_address(address: ShippingAddress) -> str:
    """The multi-line read-back shown to the customer (no name: they know who they are)."""
    lines = [address_line(address)]
    lines.append(f"{_clean(address.city)}, {_clean(address.province)} - {_clean(address.zip)}")
    phone = _clean(address.phone)
    if phone:
        lines.append(phone)
    return "\n".join(line for line in lines if line)
```

- [ ] **Step 4: Run to verify pass**

Run: `python -m pytest tests/core/test_address_rules.py -v`
Expected: PASS. Note: the unmapped-state test relies on `province_code` becoming None, which `validate_address` flags as `state`.

- [ ] **Step 5: Commit**

```bash
git add backend/app/core/address_rules.py backend/tests/core/test_address_rules.py
git commit -m "feat(core): deterministic address merge, validation and read-back rules

Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

---

### Task 3: Button payloads and the Plan 4 gate

**Files:**
- Create: `backend/app/core/address_payloads.py`
- Create: `backend/app/core/address_gate.py`
- Test: `backend/tests/core/test_address_payloads.py`

**Interfaces:**
- Produces:
  - `encode_correct_payload(order_gid: str) -> str` giving `order:address:ok:{gid}`; `decode_correct_payload(payload: str) -> str | None`.
  - `encode_update_payload(pending_id: int, order_gid: str) -> str` giving `order:addr:update:{id}|{gid}`; `decode_update_payload(payload: str) -> tuple[int, str] | None`.
  - `async def pincode_gate(order: Order, address: ShippingAddress) -> tuple[AddressProblem, ...]` returning `()` (Plan 4 replaces the body).
- Both encoders raise `ValueError` when the result exceeds 256 characters. Decoders return None for anything malformed or whose gid does not start with `gid://`.

- [ ] **Step 1: Write the failing tests**

```python
# backend/tests/core/test_address_payloads.py
import pytest

from app.core.address_gate import pincode_gate
from app.core.address_payloads import (
    decode_correct_payload,
    decode_update_payload,
    encode_correct_payload,
    encode_update_payload,
)
from app.shopify.models import ShippingAddress

GID = "gid://shopify/Order/123"


def test_correct_payload_round_trip() -> None:
    payload = encode_correct_payload(GID)
    assert payload == f"order:address:ok:{GID}"
    assert decode_correct_payload(payload) == GID


def test_update_payload_round_trip() -> None:
    payload = encode_update_payload(42, GID)
    assert payload == f"order:addr:update:42|{GID}"
    assert decode_update_payload(payload) == (42, GID)


@pytest.mark.parametrize(
    "payload",
    [
        "",
        "order:addr:update:",
        "order:addr:update:abc|gid://shopify/Order/1",
        "order:addr:update:-1|gid://shopify/Order/1",
        "order:addr:update:5|notagid",
        "order:addr:update:5",
        "order:confirm:gid://shopify/Order/1",
    ],
)
def test_malformed_update_payloads_decode_to_none(payload: str) -> None:
    assert decode_update_payload(payload) is None


def test_malformed_correct_payloads_decode_to_none() -> None:
    assert decode_correct_payload("order:address:ok:notagid") is None
    assert decode_correct_payload("order:confirm:" + GID) is None


def test_overlong_payload_is_rejected() -> None:
    with pytest.raises(ValueError):
        encode_update_payload(1, "gid://shopify/Order/" + "9" * 300)
    with pytest.raises(ValueError):
        encode_correct_payload("gid://shopify/Order/" + "9" * 300)


async def test_pincode_gate_is_a_no_op_until_plan_4() -> None:
    address = ShippingAddress(None, None, "a", None, "c", "p", "GJ", "395007", "IN", None)
    assert await pincode_gate(object(), address) == ()  # type: ignore[arg-type]
```

- [ ] **Step 2: Run to verify it fails**

Run: `python -m pytest tests/core/test_address_payloads.py -v`
Expected: FAIL (modules missing).

- [ ] **Step 3: Implement**

```python
# backend/app/core/address_payloads.py
"""Button-id encoding for the address flow (shared by the offer step and the tap parser)."""

from typing import Final

_OK_PREFIX: Final = "order:address:ok:"
_UPDATE_PREFIX: Final = "order:addr:update:"
_MAX_PAYLOAD_LEN: Final = 256  # WhatsApp interactive button reply ids are capped at 256 characters


def _checked(payload: str) -> str:
    if len(payload) > _MAX_PAYLOAD_LEN:
        raise ValueError("address button payload too long")
    return payload


def encode_correct_payload(order_gid: str) -> str:
    return _checked(f"{_OK_PREFIX}{order_gid}")


def decode_correct_payload(payload: str) -> str | None:
    if not payload.startswith(_OK_PREFIX):
        return None
    gid = payload[len(_OK_PREFIX) :]
    return gid if gid.startswith("gid://") else None


def encode_update_payload(pending_id: int, order_gid: str) -> str:
    return _checked(f"{_UPDATE_PREFIX}{pending_id}|{order_gid}")


def decode_update_payload(payload: str) -> tuple[int, str] | None:
    if not payload.startswith(_UPDATE_PREFIX):
        return None
    pending_text, sep, gid = payload[len(_UPDATE_PREFIX) :].partition("|")
    if not sep or not pending_text.isdigit() or not gid.startswith("gid://"):
        return None
    return int(pending_text), gid
```

```python
# backend/app/core/address_gate.py
"""Plan 4 attachment point for the pincode check.

Plan 3 ships this as a no-op so the address flow already calls it at both decision points (a
chat address change and the "Address is Correct" tap). Plan 4 replaces the body with the pincode
directory check; no caller changes.
"""

from app.core.address_rules import AddressProblem
from app.shopify.models import Order, ShippingAddress


async def pincode_gate(order: Order, address: ShippingAddress) -> tuple[AddressProblem, ...]:
    return ()
```

- [ ] **Step 4: Run to verify pass**

Run: `python -m pytest tests/core/test_address_payloads.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add backend/app/core/address_payloads.py backend/app/core/address_gate.py backend/tests/core/test_address_payloads.py
git commit -m "feat(core): address button payloads and the Plan 4 pincode gate hook

Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

---

### Task 4: Shopify `update_shipping_address` (orderUpdate)

**Files:**
- Modify: `backend/app/shopify/client.py` (add a query constant near `_EDIT_BEGIN`, add a method after `add_tags`)
- Test: `backend/tests/test_client_update_address.py` (copy the imports/helpers pattern from `tests/test_client_mutations.py`: `make_client`, `grant_or`, `seed`, `make_order`)

**Interfaces:**
- Consumes: `AuthorizedOrder`, `ShippingAddress`, `ShopifyGraphQLError`.
- Produces: `ShopifyClient.update_shipping_address(auth: AuthorizedOrder, address: ShippingAddress) -> None`. Sends `orderUpdate(input: {id, shippingAddress: {...}})` with `address1, address2, city, provinceCode, zip, countryCode, firstName, lastName, phone`; raises `ShopifyGraphQLError` on `userErrors`. Takes an `AuthorizedOrder` (never a bare gid, ADR-004 mutation gate).

- [ ] **Step 1: Write the failing tests**

```python
# backend/tests/test_client_update_address.py
import json

import httpx
import pytest

from app.shopify.errors import ShopifyGraphQLError
from app.shopify.models import AuthorizedOrder, ShippingAddress
from tests.test_client_mutations import grant_or, make_client, make_order, seed  # same helpers

AUTH = AuthorizedOrder(order=make_order(phone="+919999999999"), verified_phone="+919999999999")
ADDRESS = ShippingAddress(
    first_name="Suman",
    last_name="Shah",
    address1="45 Station Road",
    address2=None,
    city="Surat",
    province="Gujarat",
    province_code="GJ",
    zip="395003",
    country_code="IN",
    phone="+919664290413",
)


async def test_update_shipping_address_sends_the_full_address(settings, master_key) -> None:
    captured: dict = {}

    def gql(request: httpx.Request) -> httpx.Response:
        captured.update(json.loads(request.content))
        return httpx.Response(200, json={"data": {"orderUpdate": {"userErrors": []}}})

    client, config = make_client(settings, master_key, grant_or(gql))
    await seed(config)
    await client.update_shipping_address(AUTH, ADDRESS)
    assert captured["variables"]["input"] == {
        "id": AUTH.order.gid,
        "shippingAddress": {
            "address1": "45 Station Road",
            "address2": None,
            "city": "Surat",
            "provinceCode": "GJ",
            "zip": "395003",
            "countryCode": "IN",
            "firstName": "Suman",
            "lastName": "Shah",
            "phone": "+919664290413",
        },
    }
    assert "orderUpdate" in captured["query"]


async def test_update_shipping_address_user_errors_raise(settings, master_key) -> None:
    def gql(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"data": {"orderUpdate": {"userErrors": [{"message": "Province is invalid"}]}}},
        )

    client, config = make_client(settings, master_key, grant_or(gql))
    await seed(config)
    with pytest.raises(ShopifyGraphQLError):
        await client.update_shipping_address(AUTH, ADDRESS)
```

If `make_client`, `grant_or`, `seed` or `make_order` live in a different module than `test_client_mutations`, import them from where `test_client_mutations.py` imports them.

- [ ] **Step 2: Run to verify it fails**

Run: `python -m pytest tests/test_client_update_address.py -v`
Expected: FAIL (`AttributeError: ... has no attribute 'update_shipping_address'`).

- [ ] **Step 3: Implement** (in `client.py`)

```python
_ORDER_UPDATE_ADDRESS = (
    "mutation($input: OrderInput!) { orderUpdate(input: $input) { "
    "order { id } userErrors { message } } }"
)
```

```python
    async def update_shipping_address(
        self, auth: AuthorizedOrder, address: ShippingAddress
    ) -> None:
        """Overwrite the order's shipping address with ``address`` (the FULL merged address:
        ``orderUpdate`` replaces the object, so every field is sent). Takes an ``AuthorizedOrder``
        (ADR-004 mutation gate). Shopify ``userErrors`` surface as ``ShopifyGraphQLError``."""
        data = await self._graphql(
            _ORDER_UPDATE_ADDRESS,
            {
                "input": {
                    "id": auth.order.gid,
                    "shippingAddress": {
                        "address1": address.address1,
                        "address2": address.address2,
                        "city": address.city,
                        "provinceCode": address.province_code,
                        "zip": address.zip,
                        "countryCode": address.country_code,
                        "firstName": address.first_name,
                        "lastName": address.last_name,
                        "phone": address.phone,
                    },
                }
            },
        )
        _raise_on_user_errors(data.get("orderUpdate") or {})
```

- [ ] **Step 4: Run to verify pass**

Run: `python -m pytest tests/test_client_update_address.py tests/test_client_mutations.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add backend/app/shopify/client.py backend/tests/test_client_update_address.py
git commit -m "feat(shopify): orderUpdate shipping address behind the AuthorizedOrder gate

Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

---

### Task 5: Store support (due time, pending address) in memory and Postgres, plus schema

**Files:**
- Modify: `backend/app/store/base.py` (dataclasses `DueAddressPrompt`, `PendingAddress`; Protocol methods on `IngestStore`)
- Modify: `backend/app/store/memory.py` (`InMemoryIngestStore`: new dicts in `__init__`, methods, erasure in `delete_by_phone`)
- Modify: `backend/app/store/postgres.py` (`PostgresIngestStore`: methods, erasure in `delete_by_phone`)
- Modify: `backend/app/store/schema.sql`
- Test: `backend/tests/store/test_address_store.py` (in-memory, always runs), `backend/tests/store/test_address_store_pg.py` (skipped without `TEST_DATABASE_URL`, same pattern as `tests/store/test_reminders_pg.py`)

**Interfaces:**
- Produces (all on `IngestStore`):
  - `async def set_address_due(self, order_gid: str, due_at: datetime) -> None`: sets `address_due_at` to the EARLIER of the stored and given time; no-op once the prompt was sent or skipped, or when the order has no mapping; does NOT touch `updated_at`.
  - `async def find_due_address_prompts(self, now: datetime, limit: int = 25) -> list[DueAddressPrompt]`: mappings with `address_due_at <= now`, not sent, not skipped, oldest due first.
  - `async def finish_address_prompt(self, order_gid: str, skip_reason: str | None) -> None`: `None` stamps `address_sent_at = now`; a string records `address_skip_reason` (terminal either way).
  - `async def create_pending_address(self, order_gid: str, phone_e164: str, address_json: str, now: datetime, expires_at: datetime) -> int`: supersedes this order's earlier pending rows and deletes this phone's expired rows, then inserts and returns the new id.
  - `async def consume_pending_address(self, pending_id: int, order_gid: str, now: datetime) -> PendingAddress | None`: atomically flips a still-`pending`, unexpired row to `used` and returns it; any other case returns None.
- `DueAddressPrompt(order_gid: str, phone_e164: str | None)`; `PendingAddress(id: int, order_gid: str, phone_e164: str, address_json: str, expires_at: datetime)`.

- [ ] **Step 1: Write the failing in-memory tests**

```python
# backend/tests/store/test_address_store.py
from datetime import UTC, datetime, timedelta

from app.store.base import MappingUpsert
from app.store.memory import InMemoryIngestStore

NOW = datetime(2026, 12, 20, 10, 0, tzinfo=UTC)
GID = "gid://shopify/Order/1"
PHONE = "+919664290413"


def _mapping(gid: str = GID, phone: str | None = PHONE) -> MappingUpsert:
    return MappingUpsert(
        order_gid=gid,
        order_name="tavas1",
        order_number_int=1,
        phone_e164=phone,
        customer_name="Suman",
        email=None,
        language="en",
        financial_status_at_create=None,
        is_cod=False,
    )


async def _store(gid: str = GID) -> InMemoryIngestStore:
    store = InMemoryIngestStore()
    await store.ingest_order_created("w1", "orders/create", _mapping(gid), None)
    return store


async def test_due_prompt_is_found_only_after_its_time() -> None:
    store = await _store()
    await store.set_address_due(GID, NOW + timedelta(minutes=10))
    assert await store.find_due_address_prompts(NOW) == []
    due = await store.find_due_address_prompts(NOW + timedelta(minutes=10))
    assert [(d.order_gid, d.phone_e164) for d in due] == [(GID, PHONE)]


async def test_earlier_due_time_wins_and_later_is_ignored() -> None:
    store = await _store()
    await store.set_address_due(GID, NOW + timedelta(minutes=10))
    await store.set_address_due(GID, NOW)  # the COD tap pulls it forward
    await store.set_address_due(GID, NOW + timedelta(minutes=30))  # never pushed back
    assert len(await store.find_due_address_prompts(NOW)) == 1


async def test_finished_prompt_is_never_due_again_and_cannot_be_rescheduled() -> None:
    store = await _store()
    await store.set_address_due(GID, NOW)
    await store.finish_address_prompt(GID, None)
    assert await store.find_due_address_prompts(NOW) == []
    await store.set_address_due(GID, NOW)
    assert await store.find_due_address_prompts(NOW) == []


async def test_skipped_prompt_is_terminal() -> None:
    store = await _store()
    await store.set_address_due(GID, NOW)
    await store.finish_address_prompt(GID, "cancelled")
    assert await store.find_due_address_prompts(NOW) == []


async def test_set_due_on_unknown_order_is_a_no_op() -> None:
    store = InMemoryIngestStore()
    await store.set_address_due("gid://shopify/Order/404", NOW)
    assert await store.find_due_address_prompts(NOW) == []


async def test_pending_address_is_consumed_exactly_once() -> None:
    store = await _store()
    pid = await store.create_pending_address(GID, PHONE, '{"a": 1}', NOW, NOW + timedelta(minutes=30))
    first = await store.consume_pending_address(pid, GID, NOW + timedelta(minutes=1))
    assert first is not None and first.address_json == '{"a": 1}' and first.phone_e164 == PHONE
    assert await store.consume_pending_address(pid, GID, NOW + timedelta(minutes=2)) is None


async def test_expired_pending_address_is_refused() -> None:
    store = await _store()
    pid = await store.create_pending_address(GID, PHONE, "{}", NOW, NOW + timedelta(minutes=30))
    assert await store.consume_pending_address(pid, GID, NOW + timedelta(minutes=31)) is None


async def test_pending_address_for_another_order_is_refused() -> None:
    store = await _store()
    pid = await store.create_pending_address(GID, PHONE, "{}", NOW, NOW + timedelta(minutes=30))
    assert await store.consume_pending_address(pid, "gid://shopify/Order/2", NOW) is None


async def test_newer_pending_address_supersedes_the_older_one() -> None:
    store = await _store()
    old = await store.create_pending_address(GID, PHONE, '{"v": 1}', NOW, NOW + timedelta(minutes=30))
    new = await store.create_pending_address(GID, PHONE, '{"v": 2}', NOW, NOW + timedelta(minutes=30))
    assert await store.consume_pending_address(old, GID, NOW) is None
    consumed = await store.consume_pending_address(new, GID, NOW)
    assert consumed is not None and consumed.address_json == '{"v": 2}'


async def test_erasure_removes_pending_addresses() -> None:
    store = await _store()
    pid = await store.create_pending_address(GID, PHONE, "{}", NOW, NOW + timedelta(minutes=30))
    await store.delete_by_phone(PHONE)
    assert await store.consume_pending_address(pid, GID, NOW) is None
```

- [ ] **Step 2: Run to verify it fails**

Run: `python -m pytest tests/store/test_address_store.py -v`
Expected: FAIL (`AttributeError` on `set_address_due`).

- [ ] **Step 3: Implement the Protocol, dataclasses and in-memory store**

`base.py`: add near `MappingView`:

```python
@dataclass(frozen=True)
class DueAddressPrompt:
    order_gid: str
    phone_e164: str | None


@dataclass(frozen=True)
class PendingAddress:
    id: int
    order_gid: str
    phone_e164: str
    address_json: str
    expires_at: datetime
```

Add the five methods (signatures from Interfaces, each with a one-paragraph comment stating the contract) to the `IngestStore` Protocol after `set_mapping_status`.

`memory.py` (`InMemoryIngestStore.__init__`): add

```python
        self._address_due: dict[str, datetime] = {}
        self._address_finished: set[str] = set()  # sent or skipped: terminal
        self._pending_addresses: dict[int, tuple[PendingAddress, str]] = {}  # id -> (row, state)
        self._pending_next_id = 1
```

Methods:

```python
    async def set_address_due(self, order_gid: str, due_at: datetime) -> None:
        if order_gid not in self.mappings or order_gid in self._address_finished:
            return
        current = self._address_due.get(order_gid)
        self._address_due[order_gid] = due_at if current is None else min(current, due_at)

    async def find_due_address_prompts(
        self, now: datetime, limit: int = 25
    ) -> list[DueAddressPrompt]:
        due = sorted(
            (when, gid)
            for gid, when in self._address_due.items()
            if when <= now and gid not in self._address_finished and gid in self.mappings
        )
        return [DueAddressPrompt(gid, self.mappings[gid].phone_e164) for _, gid in due[:limit]]

    async def finish_address_prompt(self, order_gid: str, skip_reason: str | None) -> None:
        self._address_finished.add(order_gid)

    async def create_pending_address(
        self, order_gid: str, phone_e164: str, address_json: str, now: datetime, expires_at: datetime
    ) -> int:
        for pid, (row, state) in list(self._pending_addresses.items()):
            if row.order_gid == order_gid and state == "pending":
                self._pending_addresses[pid] = (row, "superseded")
            if row.phone_e164 == phone_e164 and row.expires_at < now:
                del self._pending_addresses[pid]
        pid = self._pending_next_id
        self._pending_next_id += 1
        row = PendingAddress(pid, order_gid, phone_e164, address_json, expires_at)
        self._pending_addresses[pid] = (row, "pending")
        return pid

    async def consume_pending_address(
        self, pending_id: int, order_gid: str, now: datetime
    ) -> PendingAddress | None:
        entry = self._pending_addresses.get(pending_id)
        if entry is None:
            return None
        row, state = entry
        if state != "pending" or row.order_gid != order_gid or row.expires_at <= now:
            return None
        self._pending_addresses[pending_id] = (row, "used")
        return row
```

In `delete_by_phone` (memory), also drop this phone's pending rows and the due/finished entries of the removed mappings:

```python
        for pid in [p for p, (row, _) in self._pending_addresses.items() if row.phone_e164 == phone_e164]:
            del self._pending_addresses[pid]
        for gid in removed_mappings:
            self._address_due.pop(gid, None)
            self._address_finished.discard(gid)
```

Import `DueAddressPrompt`, `PendingAddress` in `memory.py`.

`schema.sql` (append; additive and idempotent; these are the OWNER-RUN migration, add a comment saying so exactly like the neighbouring blocks):

```sql
-- Address confirmation (Plan 3, 2026-12-20). OWNER-RUN manual migration (add_address_prompts);
-- nothing in the app executes schema.sql. Apply BEFORE the code that uses it deploys.
ALTER TABLE order_mappings ADD COLUMN IF NOT EXISTS address_due_at       timestamptz;
ALTER TABLE order_mappings ADD COLUMN IF NOT EXISTS address_sent_at      timestamptz;
ALTER TABLE order_mappings ADD COLUMN IF NOT EXISTS address_skip_reason  text;
CREATE INDEX IF NOT EXISTS idx_order_mappings_address_due
    ON order_mappings (address_due_at)
    WHERE address_due_at IS NOT NULL AND address_sent_at IS NULL AND address_skip_reason IS NULL;

CREATE TABLE IF NOT EXISTS pending_address_changes (
    id          bigserial PRIMARY KEY,
    order_gid   text NOT NULL,
    phone_e164  text NOT NULL,
    address_json text NOT NULL,
    state       text NOT NULL DEFAULT 'pending',   -- pending | used | superseded
    created_at  timestamptz NOT NULL DEFAULT now(),
    expires_at  timestamptz NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_pending_address_order ON pending_address_changes (order_gid, state);
CREATE INDEX IF NOT EXISTS idx_pending_address_phone ON pending_address_changes (phone_e164);
ALTER TABLE pending_address_changes ENABLE ROW LEVEL SECURITY;
```

`postgres.py` (`PostgresIngestStore`), mirroring the surrounding `async with self._pool.acquire() as conn:` style:

```python
    async def set_address_due(self, order_gid: str, due_at: datetime) -> None:
        # Earlier-wins (a COD Confirm tap pulls it forward, never back); inert once the prompt was
        # sent or skipped. Deliberately leaves updated_at alone: the reminder sweep ages off it.
        async with self._pool.acquire() as conn:
            await conn.execute(
                "UPDATE order_mappings"
                " SET address_due_at = LEAST(COALESCE(address_due_at, $2), $2)"
                " WHERE order_gid = $1 AND address_sent_at IS NULL"
                " AND address_skip_reason IS NULL",
                order_gid,
                due_at,
            )

    async def find_due_address_prompts(
        self, now: datetime, limit: int = 25
    ) -> list[DueAddressPrompt]:
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT order_gid, phone_e164 FROM order_mappings"
                " WHERE address_due_at IS NOT NULL AND address_due_at <= $1"
                " AND address_sent_at IS NULL AND address_skip_reason IS NULL"
                " ORDER BY address_due_at LIMIT $2",
                now,
                limit,
            )
        return [
            DueAddressPrompt(
                str(r["order_gid"]), None if r["phone_e164"] is None else str(r["phone_e164"])
            )
            for r in rows
        ]

    async def finish_address_prompt(self, order_gid: str, skip_reason: str | None) -> None:
        async with self._pool.acquire() as conn:
            if skip_reason is None:
                await conn.execute(
                    "UPDATE order_mappings SET address_sent_at = now() WHERE order_gid = $1",
                    order_gid,
                )
            else:
                await conn.execute(
                    "UPDATE order_mappings SET address_skip_reason = $2 WHERE order_gid = $1",
                    order_gid,
                    skip_reason,
                )

    async def create_pending_address(
        self, order_gid: str, phone_e164: str, address_json: str, now: datetime, expires_at: datetime
    ) -> int:
        async with self._pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    "UPDATE pending_address_changes SET state = 'superseded'"
                    " WHERE order_gid = $1 AND state = 'pending'",
                    order_gid,
                )
                await conn.execute(
                    "DELETE FROM pending_address_changes"
                    " WHERE phone_e164 = $1 AND expires_at < $2",
                    phone_e164,
                    now,
                )
                new_id = await conn.fetchval(
                    "INSERT INTO pending_address_changes"
                    " (order_gid, phone_e164, address_json, expires_at)"
                    " VALUES ($1, $2, $3, $4) RETURNING id",
                    order_gid,
                    phone_e164,
                    address_json,
                    expires_at,
                )
        return int(new_id)

    async def consume_pending_address(
        self, pending_id: int, order_gid: str, now: datetime
    ) -> PendingAddress | None:
        # One atomic UPDATE ... RETURNING: of two concurrent taps exactly one wins.
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "UPDATE pending_address_changes SET state = 'used'"
                " WHERE id = $1 AND order_gid = $2 AND state = 'pending' AND expires_at > $3"
                " RETURNING id, order_gid, phone_e164, address_json, expires_at",
                pending_id,
                order_gid,
                now,
            )
        if row is None:
            return None
        return PendingAddress(
            id=int(row["id"]),
            order_gid=str(row["order_gid"]),
            phone_e164=str(row["phone_e164"]),
            address_json=str(row["address_json"]),
            expires_at=row["expires_at"],
        )
```

In `PostgresIngestStore.delete_by_phone`, inside its existing transaction add `await conn.execute("DELETE FROM pending_address_changes WHERE phone_e164 = $1", phone_e164)` (read the method first and follow its statement style; do not add a field to `DeletionResult`). Import `DueAddressPrompt`, `PendingAddress`.

Add `backend/tests/store/test_address_store_pg.py` with the `pytestmark = pytest.mark.skipif(not DSN, ...)` pattern from `tests/store/test_reminders_pg.py` covering: due ordering, earlier-wins, terminal finish, and consume-exactly-once under `asyncio.gather` of two `consume_pending_address` calls (exactly one non-None). It needs the migration applied to the test DB; if `TEST_DATABASE_URL` is unset it skips (state this in the commit body).

- [ ] **Step 4: Run to verify pass**

Run: `python -m pytest tests/store/test_address_store.py tests/store/test_address_store_pg.py tests/store/test_deletion.py tests/store/test_reminders_store.py -v`
Expected: in-memory tests PASS, pg tests SKIPPED (no DSN) or PASS. Do NOT apply the migration to any shared database (CRITICAL RULE 5).

- [ ] **Step 5: Commit**

```bash
git add backend/app/store backend/tests/store/test_address_store.py backend/tests/store/test_address_store_pg.py
git commit -m "feat(store): address prompt due time and pending address storage (migration owner-run)

Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

---

### Task 6: Customer-facing copy (four languages)

**Files:**
- Modify: `backend/app/channels/copy.py` (add keys to `_COPY`)
- Test: extend `backend/tests/test_copy.py` with the cases below (the generic "every key has every language", "no emojis" and "button title within cap" tests already iterate `_COPY`; add the new button key to the title-cap parametrization it uses, and add the placeholder test)

**Interfaces:**
- Produces keys (each with `en`, `hi`, `hinglish`, `gu`): `address_confirmed` ({order_name}), `address_readback` ({order_name}, {address}), `address_update_title` (button, at most 20 chars), `address_updated` ({order_name}), `address_same` ({order_name}), `address_too_late` ({order_name}), `address_expired`, `address_failed`, `address_problem_address1`, `address_problem_city`, `address_problem_state`, `address_problem_pincode`, `address_problem_phone`.

- [ ] **Step 1: Write the failing test** (append to `tests/test_copy.py`)

```python
ADDRESS_KEYS_WITH_ORDER = [
    "address_confirmed",
    "address_updated",
    "address_same",
    "address_too_late",
]


@pytest.mark.parametrize("language", ["en", "hi", "hinglish", "gu"])
def test_address_copy_placeholders_fill_in_every_language(language: str) -> None:
    for key in ADDRESS_KEYS_WITH_ORDER:
        assert "tavas1" in copy_for(key, language).format(order_name="tavas1")
    readback = copy_for("address_readback", language).format(
        order_name="tavas1", address="12 Ring Road\nSurat, Gujarat - 395007"
    )
    assert "tavas1" in readback and "12 Ring Road" in readback


def test_address_update_button_title_fits_whatsapp() -> None:
    for language in ("en", "hi", "hinglish", "gu"):
        assert len(copy_for("address_update_title", language)) <= 20


def test_address_problem_copy_exists_for_every_problem() -> None:
    for problem in ("address1", "city", "state", "pincode", "phone"):
        for language in ("en", "hi", "hinglish", "gu"):
            assert copy_for(f"address_problem_{problem}", language)
```

Use whatever import/parametrize style the file already uses (`copy_for` is already imported there).

- [ ] **Step 2: Run to verify it fails**

Run: `python -m pytest tests/test_copy.py -v`
Expected: FAIL (`KeyError: 'address_confirmed'`).

- [ ] **Step 3: Implement.** Add to `_COPY` (placed after the size-change keys, with a comment `# --- Address confirmation / change (Plan 3, 2026-12-20): fixed copy, never LLM-written.`):

```python
    "address_confirmed": {
        "en": "Thank you! Your delivery address for order {order_name} is confirmed.",
        "hi": "धन्यवाद! ऑर्डर {order_name} का डिलीवरी पता कन्फर्म हो गया है।",
        "hinglish": "Thank you! Order {order_name} ka delivery address confirm ho gaya hai.",
        "gu": "આભાર! ઓર્ડર {order_name} નું ડિલિવરી સરનામું કન્ફર્મ થઈ ગયું છે.",
    },
    "address_readback": {
        "en": (
            "Please check the new delivery address for order {order_name}:\n\n{address}\n\n"
            "Tap the button below to update it."
        ),
        "hi": (
            "कृपया ऑर्डर {order_name} का नया डिलीवरी पता देखें:\n\n{address}\n\n"
            "इसे अपडेट करने के लिए नीचे बटन दबाएँ।"
        ),
        "hinglish": (
            "Order {order_name} ka naya delivery address check karein:\n\n{address}\n\n"
            "Update karne ke liye neeche button dabayein."
        ),
        "gu": (
            "કૃપા કરીને ઓર્ડર {order_name} નું નવું ડિલિવરી સરનામું તપાસો:\n\n{address}\n\n"
            "અપડેટ કરવા માટે નીચેનું બટન દબાવો."
        ),
    },
    "address_update_title": {
        "en": "Yes, update address",
        "hi": "हाँ, पता बदलें",
        "hinglish": "Haan, address badlo",
        "gu": "હા, સરનામું બદલો",
    },
    "address_updated": {
        "en": "Done! The delivery address for order {order_name} has been updated.",
        "hi": "हो गया! ऑर्डर {order_name} का डिलीवरी पता अपडेट कर दिया गया है।",
        "hinglish": "Ho gaya! Order {order_name} ka delivery address update kar diya gaya hai.",
        "gu": "થઈ ગયું! ઓર્ડર {order_name} નું ડિલિવરી સરનામું અપડેટ કરી દીધું છે.",
    },
    "address_same": {
        "en": "That is already the delivery address on order {order_name}, so nothing needs to change.",
        "hi": "यही पता पहले से ऑर्डर {order_name} पर है, इसलिए कुछ बदलने की ज़रूरत नहीं है।",
        "hinglish": "Yahi address pehle se order {order_name} par hai, isliye kuch badalna nahi hai.",
        "gu": "આ જ સરનામું ઓર્ડર {order_name} પર પહેલેથી છે, તેથી કંઈ બદલવાની જરૂર નથી.",
    },
    "address_too_late": {
        "en": (
            "Order {order_name} is already with the courier, so the address can no longer be "
            "changed here. Our team has been told and will help you."
        ),
        "hi": (
            "ऑर्डर {order_name} कूरियर के पास जा चुका है, इसलिए पता यहाँ अब बदला नहीं जा सकता। "
            "हमारी टीम को बता दिया गया है, वे आपकी मदद करेंगे।"
        ),
        "hinglish": (
            "Order {order_name} courier ke paas ja chuka hai, isliye address ab yahan badla nahi "
            "ja sakta. Hamari team ko bata diya gaya hai, wo aapki madad karenge."
        ),
        "gu": (
            "ઓર્ડર {order_name} કુરિયર પાસે જઈ ચૂક્યો છે, તેથી સરનામું હવે અહીં બદલી શકાતું નથી. "
            "અમારી ટીમને જાણ કરી દીધી છે, તેઓ તમને મદદ કરશે."
        ),
    },
    "address_expired": {
        "en": "That address confirmation has expired. Please send the new address again.",
        "hi": "यह पता कन्फर्मेशन समाप्त हो चुका है। कृपया नया पता फिर से भेजें।",
        "hinglish": "Yeh address confirmation expire ho chuka hai. Kripya naya address phir se bhejein.",
        "gu": "આ સરનામાની પુષ્ટિની મુદત પૂરી થઈ ગઈ છે. કૃપા કરીને નવું સરનામું ફરીથી મોકલો.",
    },
    "address_failed": {
        "en": "Sorry, we could not update the address automatically. Our team will help you shortly.",
        "hi": "क्षमा करें, हम पता अपने-आप अपडेट नहीं कर सके। हमारी टीम जल्द ही आपकी मदद करेगी।",
        "hinglish": "Sorry, hum address apne-aap update nahi kar sake. Hamari team jaldi aapki madad karegi.",
        "gu": "માફ કરશો, અમે સરનામું આપોઆપ અપડેટ કરી શક્યા નથી. અમારી ટીમ ટૂંક સમયમાં તમને મદદ કરશે.",
    },
    "address_problem_address1": {
        "en": "Please send the full street address, with the house number and street name.",
        "hi": "कृपया पूरा पता भेजें, मकान नंबर और सड़क के नाम के साथ।",
        "hinglish": "Kripya poora address bhejein, house number aur street ke naam ke saath.",
        "gu": "કૃપા કરીને પૂરું સરનામું મોકલો, મકાન નંબર અને શેરીના નામ સાથે.",
    },
    "address_problem_city": {
        "en": "Please tell us the city for the delivery address.",
        "hi": "कृपया डिलीवरी पते का शहर बताएँ।",
        "hinglish": "Kripya delivery address ka city batayein.",
        "gu": "કૃપા કરીને ડિલિવરી સરનામાનું શહેર જણાવો.",
    },
    "address_problem_state": {
        "en": "Please tell us the state for the delivery address (for example, Gujarat).",
        "hi": "कृपया डिलीवरी पते का राज्य बताएँ (जैसे गुजरात)।",
        "hinglish": "Kripya delivery address ka state batayein (jaise Gujarat).",
        "gu": "કૃપા કરીને ડિલિવરી સરનામાનું રાજ્ય જણાવો (જેમ કે ગુજરાત).",
    },
    "address_problem_pincode": {
        "en": "The pincode looks incomplete. Please send a valid 6-digit pincode.",
        "hi": "पिनकोड अधूरा लग रहा है। कृपया 6 अंकों का सही पिनकोड भेजें।",
        "hinglish": "Pincode adhura lag raha hai. Kripya 6 digit ka sahi pincode bhejein.",
        "gu": "પિનકોડ અધૂરો લાગે છે. કૃપા કરીને 6 અંકનો સાચો પિનકોડ મોકલો.",
    },
    "address_problem_phone": {
        "en": "Please send a valid 10-digit mobile number for the delivery.",
        "hi": "कृपया डिलीवरी के लिए 10 अंकों का सही मोबाइल नंबर भेजें।",
        "hinglish": "Kripya delivery ke liye 10 digit ka sahi mobile number bhejein.",
        "gu": "કૃપા કરીને ડિલિવરી માટે 10 અંકનો સાચો મોબાઇલ નંબર મોકલો.",
    },
```

- [ ] **Step 4: Run to verify pass**

Run: `python -m pytest tests/test_copy.py -v`
Expected: PASS (including the existing generic every-language and no-emoji tests).

- [ ] **Step 5: Commit**

```bash
git add backend/app/channels/copy.py backend/tests/test_copy.py
git commit -m "feat(copy): address confirmation and change replies in four languages

Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

---

### Task 7: Template 8 payload (`v2_address`)

**Files:**
- Modify: `backend/app/channels/v2_templates.py`
- Test: `backend/tests/test_v2_address_template.py`

**Interfaces:**
- Consumes: `ShippingAddress`, `address_line` (Task 2), existing `build_payload`, `_normalise`.
- Produces: `V2_ADDRESS = "v2_address"`; `address_params(customer_name: str, order_name: str, address: ShippingAddress) -> tuple[dict[str, str], dict[str, str]]` returning identical en/hi dicts with keys `customer_name, order_id, address_line, city_name, state_name, pincode, phone_number`.

- [ ] **Step 1: Write the failing test**

```python
# backend/tests/test_v2_address_template.py
from app.channels.v2_templates import V2_ADDRESS, address_params, build_payload
from app.shopify.models import ShippingAddress

ADDRESS = ShippingAddress(
    first_name="Suman",
    last_name="Shah",
    address1="12 Ring Road",
    address2="Near Park",
    city="Surat",
    province="Gujarat",
    province_code="GJ",
    zip="395007",
    country_code="IN",
    phone="+919664290413",
)


def test_address_params_use_the_registered_variable_names() -> None:
    en, hi = address_params("Suman", "tavas3733", ADDRESS)
    assert en == {
        "customer_name": "Suman",
        "order_id": "tavas3733",
        "address_line": "12 Ring Road, Near Park",
        "city_name": "Surat",
        "state_name": "Gujarat",
        "pincode": "395007",
        "phone_number": "+919664290413",
    }
    assert hi == en


def test_blank_values_become_the_placeholder_and_never_contain_newlines() -> None:
    sparse = ShippingAddress(None, None, "12 Ring\nRoad", None, "Surat", None, None, None, "IN", None)
    en, _ = address_params("", "tavas1", sparse)
    assert "\n" not in en["address_line"]
    assert en["state_name"] == "-" and en["pincode"] == "-" and en["customer_name"] == "-"


def test_payload_carries_the_address_ok_button() -> None:
    en, hi = address_params("Suman", "tavas1", ADDRESS)
    payload = build_payload(
        V2_ADDRESS, "hi", en, hi, buttons=["order:address:ok:gid://shopify/Order/1"]
    )
    assert payload["template"] == "v2_address"
    assert payload["language"] == "hi"
    assert payload["buttons"] == ["order:address:ok:gid://shopify/Order/1"]
```

(`_safe` already collapses whitespace including newlines and returns `EMPTY_PARAM_PLACEHOLDER`; confirm that constant is `"-"` and adjust the assertion to the constant if not.)

- [ ] **Step 2: Run to verify it fails**

Run: `python -m pytest tests/test_v2_address_template.py -v`
Expected: FAIL (`ImportError: V2_ADDRESS`).

- [ ] **Step 3: Implement** (in `v2_templates.py`)

Add `V2_ADDRESS = "v2_address"` with the other constants, import `ShippingAddress` and `address_line` (`from app.core.address_rules import address_line`), then:

```python
def address_params(
    customer_name: str, order_name: str, address: ShippingAddress
) -> tuple[dict[str, str], dict[str, str]]:
    params = _normalise(
        {
            "customer_name": customer_name,
            "order_id": order_name,
            "address_line": address_line(address),
            "city_name": _clean_city(address.city or ""),
            "state_name": address.province or "",
            "pincode": address.zip or "",
            "phone_number": address.phone or "",
        }
    )
    return params, dict(params)
```

If importing `app.core.address_rules` into `channels` creates a cycle, move only `address_line` into `app/shopify/models.py` as `ShippingAddress.line()` and have both callers use it (decide when the cycle shows; keep one implementation).

- [ ] **Step 4: Run to verify pass**

Run: `python -m pytest tests/test_v2_address_template.py tests/test_v2_templates.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add backend/app/channels/v2_templates.py backend/tests/test_v2_address_template.py
git commit -m "feat(channels): v2_address template payload

Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

---

### Task 8: Address prompt sweep (queues template 8) and drain wiring

**Files:**
- Create: `backend/app/jobs/address_prompts.py`
- Modify: `backend/app/jobs/outbox_drain.py` (`_mark_sent` at ~334-345; `run_outbox_drain` at ~619-667)
- Test: `backend/tests/test_address_prompts_job.py`, `backend/tests/test_outbox_drain_address_wiring.py`

**Interfaces:**
- Consumes: `find_due_address_prompts`, `finish_address_prompt`, `set_address_due` (Task 5); `address_params`, `V2_ADDRESS` (Task 7); `encode_correct_payload` (Task 3); `Order.is_dispatched`, `Order.shipping_address` (Task 1); `stored_language` from `app.core.language_switch`; `OutboundDraft`; `build_payload`.
- Produces: `async def run_address_prompts(c: Container, now: datetime | None = None) -> dict[str, int]` returning `{"due": n, "queued": n, "skipped": n, "retry": n}`; `ADDRESS_PROMPT_DELAY = timedelta(minutes=10)`; dedupe key `address_prompt:{order_gid}` (kind `address_prompt`).

Behaviour of `run_address_prompts` per due row: re-fetch `c.shopify.get_order(gid)`.
- A `ShopifyError` leaves the row due (counted `retry`; it is picked up next tick).
- Order not found: skip reason `order_missing`. Cancelled: `cancelled`. `is_dispatched()`: `dispatched`. No shipping address: `no_address`. No phone on the row: `no_phone`.
- Otherwise build the `v2_address` payload (language from the customer's stored preference, default `en`; customer name = `customer_name` from the order's `customer` first name else the shipping `first_name` else `""`; button payload `encode_correct_payload(gid)`), `enqueue_outbound`, then `finish_address_prompt(gid, None)`. A dedupe conflict (`enqueue_outbound` returns None) still counts as sent. An exception in enqueue leaves the row due (retry).

- [ ] **Step 1: Write the failing tests**

```python
# backend/tests/test_address_prompts_job.py
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from app.deps import get_container, reset_container
from app.jobs.address_prompts import run_address_prompts
from app.shopify.errors import ShopifyUnavailable
from app.shopify.models import Order, ShippingAddress
from app.store.base import MappingUpsert

NOW = datetime(2026, 12, 20, 10, 0, tzinfo=UTC)
GID = "gid://shopify/Order/1"
PHONE = "+919664290413"
ADDRESS = ShippingAddress("Suman", "Shah", "12 Ring Road", None, "Surat", "Gujarat", "GJ", "395007", "IN", PHONE)


def _order(**overrides: object) -> Order:
    base = Order(
        gid=GID, name="tavas1", email=None, phone=PHONE, shipping_phone=PHONE, billing_phone=None,
        financial_status=None, fulfillment_status=None, cancelled_at=None, tags=(),
        payment_gateway_names=(), total=None, customer_locale=None, shipping_address=ADDRESS,
    )
    return replace(base, **overrides)  # type: ignore[arg-type]


class FakeShopify:
    def __init__(self, order: Order | None, raises: Exception | None = None) -> None:
        self.order, self.raises, self.calls = order, raises, 0

    async def get_order(self, gid: str) -> Order | None:
        self.calls += 1
        if self.raises:
            raise self.raises
        return self.order


@pytest.fixture(autouse=True)
async def _fresh(master_key: str, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("APP_MASTER_KEY", master_key)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    reset_container()
    yield
    reset_container()


async def _seed(phone: str | None = PHONE) -> object:
    c = get_container()
    await c.ingest.ingest_order_created(
        "w1", "orders/create",
        MappingUpsert(GID, "tavas1", 1, phone, "Suman", None, "en", None, False), None,
    )
    await c.ingest.set_address_due(GID, NOW)
    return c


async def _row() -> dict[str, object]:
    c = get_container()
    draft = await c.ingest.find_outbound_by_dedupe_key(f"address_prompt:{GID}")
    assert draft is not None
    return json.loads(draft.payload_json)


async def test_due_order_gets_the_v2_address_template_once() -> None:
    c = await _seed()
    c.shopify = FakeShopify(_order())  # type: ignore[attr-defined]
    result = await run_address_prompts(c, NOW)
    assert result == {"due": 1, "queued": 1, "skipped": 0, "retry": 0}
    payload = await _row()
    assert payload["template"] == "v2_address"
    assert payload["buttons"] == [f"order:address:ok:{GID}"]
    assert payload["body_params"]["address_line"] == "12 Ring Road"  # type: ignore[index]
    # The second tick finds nothing due: the prompt is marked sent.
    assert await run_address_prompts(c, NOW + timedelta(minutes=5)) == {
        "due": 0, "queued": 0, "skipped": 0, "retry": 0,
    }


async def test_hindi_preference_selects_hindi() -> None:
    c = await _seed()
    await c.ingest.set_customer_language(PHONE, "hi")
    c.shopify = FakeShopify(_order())  # type: ignore[attr-defined]
    await run_address_prompts(c, NOW)
    assert (await _row())["language"] == "hi"


@pytest.mark.parametrize(
    ("order", "reason"),
    [
        (None, "order_missing"),
        (_order(cancelled_at="2026-12-20T09:00:00Z"), "cancelled"),
        (_order(fulfillment_status="FULFILLED"), "dispatched"),
        (_order(shipping_address=None), "no_address"),
    ],
)
async def test_ineligible_orders_are_skipped_and_never_retried(order: Order | None, reason: str) -> None:
    c = await _seed()
    c.shopify = FakeShopify(order)  # type: ignore[attr-defined]
    assert (await run_address_prompts(c, NOW))["skipped"] == 1
    assert await c.ingest.find_outbound_by_dedupe_key(f"address_prompt:{GID}") is None
    assert await c.ingest.find_due_address_prompts(NOW) == []


async def test_shopify_outage_leaves_the_prompt_due_for_the_next_tick() -> None:
    c = await _seed()
    c.shopify = FakeShopify(None, ShopifyUnavailable("down"))  # type: ignore[attr-defined]
    assert (await run_address_prompts(c, NOW))["retry"] == 1
    assert len(await c.ingest.find_due_address_prompts(NOW)) == 1
```

```python
# backend/tests/test_outbox_drain_address_wiring.py
"""The drain stamps the prompt due time when the order push is SENT (not the reminder), and runs
the sweep before claiming so a due prompt is sent in the same tick."""
# Use the harness of tests/test_outbox_drain_job.py (same fixtures and fake sender). Cases:
# 1. send_one_outbound of dedupe_key "order_created:{gid}" -> find_due_address_prompts(now + 11 min)
#    returns the order, and nothing is due at now + 9 min.
# 2. send_one_outbound of "order_reminder:{gid}" does not change a due time that was never set.
# 3. run_outbox_drain with a due prompt and a working FakeShopify queues AND sends the
#    v2_address template in one run, and the result dict gains {"address_prompts": {...}}.
# 4. With nothing due, run_outbox_drain's result dict is exactly what it was before (no new key).
# 5. A failing address sweep (FakeShopify raising a non-Shopify Exception) never breaks the drain.
```

Write the five cases as real tests by copying the setup (container fixture, whatsapp config seeding, patched `send_template`) from `tests/test_outbox_drain_job.py`; the comment block above is the spec for them, not a placeholder to leave in the file.

- [ ] **Step 2: Run to verify they fail**

Run: `python -m pytest tests/test_address_prompts_job.py tests/test_outbox_drain_address_wiring.py -v`
Expected: FAIL (`ModuleNotFoundError: app.jobs.address_prompts`).

- [ ] **Step 3: Implement**

```python
# backend/app/jobs/address_prompts.py
"""Queue the v2_address ("Confirm Delivery Address") template for orders whose due time passed.

Only QUEUES (never sends), like the reminder sweep: the row flows through the existing outbox
drain, so send_mode / allowlist / the stale guard stay enforced in one place. Exactly-once comes
from the UNIQUE ``address_prompt:{gid}`` dedupe key (two overlapping runs enqueue one row).
Every row is re-checked against LIVE Shopify state first (Critical Rule 3).
"""

import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Final

from app.channels.v2_templates import V2_ADDRESS, address_params, build_payload
from app.core.address_payloads import encode_correct_payload
from app.core.language_switch import stored_language
from app.deps import Container
from app.shopify.errors import ShopifyError
from app.shopify.models import Order
from app.store.base import OutboundDraft

logger = logging.getLogger("app.jobs.address_prompts")

ADDRESS_PROMPT_DELAY: Final = timedelta(minutes=10)
_KEY_PREFIX: Final = "address_prompt:"
_BATCH: Final = 25


def _customer_name(order: Order) -> str:
    if order.customer and order.customer.first_name:
        return order.customer.first_name
    address = order.shipping_address
    return (address.first_name if address else None) or ""


def _skip_reason(order: Order | None) -> str | None:
    if order is None:
        return "order_missing"
    if order.is_cancelled():
        return "cancelled"
    if order.is_dispatched():
        return "dispatched"
    if order.shipping_address is None:
        return "no_address"
    return None


async def run_address_prompts(c: Container, now: datetime | None = None) -> dict[str, int]:
    moment = now or datetime.now(UTC)
    due = await c.ingest.find_due_address_prompts(moment, _BATCH)
    queued = skipped = retry = 0
    for row in due:
        try:
            order = await c.shopify.get_order(row.order_gid)
        except ShopifyError as exc:
            logger.warning("address prompt order read failed type=%s", type(exc).__name__)
            retry += 1
            continue
        reason = _skip_reason(order)
        if reason is None and not row.phone_e164:
            reason = "no_phone"
        if reason is not None or order is None or order.shipping_address is None or not row.phone_e164:
            await c.ingest.finish_address_prompt(row.order_gid, reason or "order_missing")
            skipped += 1
            continue
        lang = await stored_language(c.ingest, row.phone_e164) or "en"
        en, hi = address_params(_customer_name(order), order.name, order.shipping_address)
        payload = build_payload(
            V2_ADDRESS, lang, en, hi, buttons=[encode_correct_payload(row.order_gid)]
        )
        draft = OutboundDraft(
            dedupe_key=f"{_KEY_PREFIX}{row.order_gid}",
            kind="address_prompt",
            phone_e164=row.phone_e164,
            payload_json=json.dumps(payload),
        )
        try:
            await c.ingest.enqueue_outbound(draft)  # None = dedupe conflict = already queued
        except Exception as exc:
            logger.warning("address prompt enqueue failed type=%s", type(exc).__name__)
            retry += 1
            continue
        await c.ingest.finish_address_prompt(row.order_gid, None)
        queued += 1
    return {"due": len(due), "queued": queued, "skipped": skipped, "retry": retry}
```

Tidy the combined skip condition into a single readable guard when implementing (the double check above exists only to satisfy mypy narrowing; restructure so `order` and `address` are narrowed once, for example by having `_skip_reason` take `(order, phone)` and returning early).

`outbox_drain.py`:
1. In `_mark_sent`, after the `set_mapping_status` call, inside the same `if row.dedupe_key.startswith(_ORDER_CONFIRMATION_DEDUPE_PREFIXES):` block add:

```python
        if row.dedupe_key.startswith("order_created:"):
            try:
                await c.ingest.set_address_due(gid, datetime.now(UTC) + ADDRESS_PROMPT_DELAY)
            except Exception as exc:  # scheduling the address prompt must never undo a sent push
                logger.warning("address prompt scheduling failed type=%s", type(exc).__name__)
```

   (Import `ADDRESS_PROMPT_DELAY` from `app.jobs.address_prompts`; add `datetime`/`UTC` imports if missing.)
2. In `run_outbox_drain`, after the `cfg is None` guard and BEFORE `claim_queued_outbound`, add:

```python
    address_result: dict[str, int] | None = None
    try:
        swept = await run_address_prompts(c)
        address_result = swept if swept["due"] else None
    except Exception as exc:  # the address sweep must never stop the drain from sending
        logger.warning("address prompt sweep failed type=%s", type(exc).__name__)
```

   and before `return result` add `if address_result is not None: result["address_prompts"] = address_result` (steady-state result unchanged, same convention as `skipped`).

- [ ] **Step 4: Run to verify pass, plus regressions**

Run: `python -m pytest tests/test_address_prompts_job.py tests/test_outbox_drain_address_wiring.py tests/test_outbox_drain_job.py tests/store/test_outbox_drain.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add backend/app/jobs backend/tests/test_address_prompts_job.py backend/tests/test_outbox_drain_address_wiring.py
git commit -m "feat(jobs): queue the v2_address prompt from the 5-minute outbox drain

Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

---

### Task 9: "Address is Correct" tap and COD Confirm pulling the prompt forward

**Files:**
- Modify: `backend/app/core/order_actions.py` (`_parse_payload` ~90-114, `dispatch_button` ~221-245, `_MUTATION_AUDIT_ACTION` ~61-65, `_handle_confirm` ~269-292, new `_handle_address_ok`)
- Test: `backend/tests/core/test_address_taps.py` (reuse the `FakeShopify`, container and event helpers of `tests/core/test_button_dispatch.py`; import them or copy the minimal ones)

**Interfaces:**
- Consumes: `decode_correct_payload`, `ADDRESS_CONFIRMED_TAG`, `ADDRESS_CONFIRM_ACTION` (Tasks 2 and 3), `pincode_gate` (Task 3), `copy_for` keys from Task 6.
- Produces: `_parse_payload` returns `("address_ok", gid)` for `order:address:ok:{gid}` (matched BEFORE the generic prefixes and the size ones cannot shadow it); `_handle_address_ok`; COD confirm calls `c.ingest.set_address_due(gid, now)` (best effort).

Behaviour of `_handle_address_ok(c, cfg, event, auth, lang, gid)`:
1. Cancelled: reply `already_cancelled`; no mutation.
2. If `await pincode_gate(auth.order, address)` returns problems (Plan 4 will use this), reply with the matching `address_problem_*` copy; no tag. With the Plan 3 no-op this branch never runs, but it is covered by a test that monkeypatches the gate.
3. If the tag `address-confirmed` is already on the live order: same reply, no second mutation (idempotent re-tap).
4. Else `c.shopify.add_tags(auth, [ADDRESS_CONFIRMED_TAG])`, `record_order_action(gid, ADDRESS_CONFIRM_ACTION, wa_id, message_id, "ok", None)`, reply `address_confirmed` with the order name.
5. `_MUTATION_AUDIT_ACTION["address_ok"] = ADDRESS_CONFIRM_ACTION` so a failed tag records an `error` audit row and replies `error_fallback` through the existing outer handler.

- [ ] **Step 1: Write the failing tests** covering:
  - tap on a prepaid and a COD order adds `address-confirmed` exactly once and replies with `address_confirmed` copy;
  - a second tap makes no second `add_tags` call and replies the same;
  - cancelled order: `already_cancelled` reply, no `add_tags`;
  - foreign phone (ownership): `not_found` reply, no `add_tags` (same non-enumerable refusal as other taps);
  - `add_tags` raising `ShopifyGraphQLError`: `error_fallback` reply and an `address_confirm`/`error` row in `order_actions`;
  - suppressed by `send_mode` shadow: no reply, no mutation (existing policy; assert via the same fixture);
  - gate returning `("pincode",)` (monkeypatch `app.core.order_actions.pincode_gate`): reply is the pincode problem copy, no tag;
  - `_parse_payload("order:address:ok:gid://shopify/Order/1") == ("address_ok", "gid://shopify/Order/1")` and `_parse_payload("order:address:ok:nope") is None`;
  - COD Confirm tap (`order:confirm:{gid}`) results in `find_due_address_prompts(now)` containing the order (the mapping must exist; seed it) and the prepaid path is unaffected.

- [ ] **Step 2: Run to verify they fail**

Run: `python -m pytest tests/core/test_address_taps.py -v`
Expected: FAIL (the payload parses to None, or the helper is missing).

- [ ] **Step 3: Implement.** Add the import block (`from app.core.address_gate import pincode_gate`, `from app.core.address_payloads import decode_correct_payload`, `from app.core.address_rules import ADDRESS_CONFIRMED_TAG, ADDRESS_CONFIRM_ACTION`), then:

```python
    correct_gid = decode_correct_payload(payload)
    if correct_gid is not None:
        return ("address_ok", correct_gid)
```

at the top of `_parse_payload` (after the size checks, before the prefix loop), `elif action == "address_ok": await _handle_address_ok(c, cfg, event, auth, lang, gid)` in `dispatch_button`, and:

```python
async def _handle_address_ok(
    c: Container, cfg: WhatsAppConfig, event: Event, auth: AuthorizedOrder, lang: str, gid: str
) -> None:
    order = auth.order
    if order.is_cancelled():
        await safe_send_text(c, cfg, event.wa_id, copy_for("already_cancelled", lang))
        return
    if order.shipping_address is not None:
        problems = await pincode_gate(order, order.shipping_address)
        if problems:
            await safe_send_text(
                c, cfg, event.wa_id, copy_for(f"address_problem_{problems[0]}", lang)
            )
            return
    confirmed_text = copy_for("address_confirmed", lang).format(order_name=order.name)
    if _has_any_tag(order.tags, [ADDRESS_CONFIRMED_TAG]):
        await safe_send_text(c, cfg, event.wa_id, confirmed_text)
        return
    await c.shopify.add_tags(auth, [ADDRESS_CONFIRMED_TAG])
    await c.ingest.record_order_action(
        gid, ADDRESS_CONFIRM_ACTION, event.wa_id, event.message_id, "ok", None
    )
    await safe_send_text(c, cfg, event.wa_id, confirmed_text)
```

In `_handle_confirm`, after `set_mapping_status(gid, "confirmed")`, add a best-effort pull-forward (a tap on an already-confirmed order returns earlier and never reaches it):

```python
    try:
        await c.ingest.set_address_due(gid, datetime.now(UTC))
    except Exception as exc:  # the confirmation already succeeded; scheduling is best effort
        logger.warning("address prompt pull-forward failed type=%s", type(exc).__name__)
```

(import `datetime`, `UTC`). Add `"address_ok": ADDRESS_CONFIRM_ACTION` to `_MUTATION_AUDIT_ACTION`.

- [ ] **Step 4: Run to verify pass, plus regressions**

Run: `python -m pytest tests/core/test_address_taps.py tests/core/test_button_dispatch.py -v`
Expected: PASS. Update the module docstring of `order_actions.py` to mention the address taps.

- [ ] **Step 5: Commit**

```bash
git add backend/app/core/order_actions.py backend/tests/core/test_address_taps.py
git commit -m "feat(core): Address is Correct tap and COD confirm pulls the prompt forward

Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

---

### Task 10: Address flow (offer step and commit step)

**Files:**
- Create: `backend/app/core/address_flow.py`
- Test: `backend/tests/core/test_address_flow.py`

**Interfaces:**
- Consumes: Tasks 1 to 6 (`AddressChanges`, `merge_address`, `validate_address`, `format_address`, `pincode_gate`, payload encoders, copy keys, `resolve_by_gid`, store methods).
- Produces:
  - `@dataclass(frozen=True) class AddressChangeFacts: order_gid: str; changes: AddressChanges`.
  - `@dataclass(frozen=True) class AddressOutcome: text: str; handoff: bool = False; buttons: tuple[tuple[str, str], ...] | None = None`.
  - `async def evaluate_address_change(shopify: _Shopify, ingest: IngestStore, wa_id: str, facts: AddressChangeFacts, language: str, *, preferred: str | None = None, now: datetime | None = None) -> AddressOutcome`.
  - `async def commit_pending_address(shopify: _ShopifyWrite, ingest: IngestStore, auth: AuthorizedOrder, pending_id: int, wa_id: str, message_id: str | None, language: str, *, now: datetime | None = None) -> AddressOutcome`.
  - `PENDING_TTL = timedelta(minutes=30)`.
  - Protocols: `_Shopify.get_order(gid)`, `_ShopifyWrite.update_shipping_address(auth, address)` and `add_tags(auth, tags)`.

Offer step behaviour (`evaluate_address_change`), in order:
1. `resolve_by_gid` (live read plus ownership). `ShopifyError`: `address_failed`, `handoff=True`. None (foreign or missing): `not_found`, no handoff, reveals nothing.
2. `language = preferred or choose_language(order.customer_locale, language)` (same rule as the size flow).
3. Cancelled: `already_cancelled`. Dispatched: `address_too_late` with `handoff=True`. No shipping address: `address_failed` with `handoff=True`.
4. `merged = merge_address(current, facts.changes, auth.verified_phone)`. `problems = validate_address(merged)`; if empty also `await pincode_gate(order, merged)`. If any problem: the text is the copy for the FIRST problem (`address_problem_<problem>`), no buttons, no storage.
5. If `merged == current`: `address_same`.
6. Otherwise store: `pending_id = await ingest.create_pending_address(order.gid, auth.verified_phone, json.dumps(asdict(merged)), now, now + PENDING_TTL)`; return `address_readback` text (order name and `format_address(merged)`) plus ONE button `(encode_update_payload(pending_id, order.gid), copy_for("address_update_title", language))`. A `ValueError` from the encoder is NOT caught here (it propagates to the conversation's agent-dispatch wrapper, which degrades to the generic fallback, exactly as the size-change offer documents).

Commit step behaviour (`commit_pending_address`), in order:
1. Cancelled: `already_cancelled`. Dispatched: `address_too_late` (no handoff at tap time; the customer already knows).
2. `pending = await ingest.consume_pending_address(pending_id, order.gid, now)`; None: `address_expired`.
3. Rebuild `ShippingAddress(**json.loads(pending.address_json))`; any `(TypeError, ValueError)` parse failure: `address_failed` with `handoff=True`.
4. Re-run `validate_address` and `pincode_gate` (defence in depth). Any problem: the problem copy, no mutation.
5. `await shopify.update_shipping_address(auth, address)`; then `add_tags(auth, [ADDRESS_UPDATED_TAG])` best effort (a tag failure is logged by type and does not undo or hide the successful update); `record_order_action(order.gid, ADDRESS_UPDATE_ACTION, wa_id, message_id, "ok", None)`; return `address_updated`.
6. `ShopifyError` from the update propagates (the dispatcher's outer handler records the audit `error` row and replies `error_fallback`); because the pending row is already consumed the customer must send the address again, which `address_failed` copy via the handler's text covers (the handler for this action replies `address_failed` instead; see Task 11).

- [ ] **Step 1: Write the failing tests** (one test per numbered behaviour; Shopify is a fake recording `update_shipping_address` and `add_tags` calls; the ingest is `InMemoryIngestStore` with a seeded mapping; `now` is injected). Required assertions:
  - offer on a clean change: one button whose id decodes to `(pending_id, gid)`, readback text contains the merged address and order name, and `consume_pending_address` on that id returns a row whose JSON round-trips to the merged `ShippingAddress`;
  - offer with `pincode="123"`: `address_problem_pincode` text, no button, `consume_pending_address` finds nothing (nothing stored);
  - state change to an unknown state: `address_problem_state`;
  - dispatched: `address_too_late`, `handoff=True`; cancelled: `already_cancelled`;
  - foreign phone: `not_found`, no handoff, and `get_order` was the only Shopify call;
  - identical address: `address_same`, nothing stored;
  - a second offer supersedes the first (first id no longer consumable);
  - commit success: `update_shipping_address` called once with the merged address, tag `address-updated` added, an `address_update`/`ok` audit row recorded, text `address_updated`;
  - commit twice: second returns `address_expired`, still only one update call;
  - commit after expiry (`now` past TTL): `address_expired`, no update call;
  - commit when the order has meanwhile been fulfilled: `address_too_late`, no update call, pending NOT consumed;
  - commit when `add_tags` raises: the update still counts as successful (`address_updated` text);
  - commit when `update_shipping_address` raises `ShopifyGraphQLError`: the exception propagates (asserted with `pytest.raises`);
  - commit with corrupted pending JSON: `address_failed`, `handoff=True`, no update call;
  - commit when the gate (monkeypatched) returns a problem: problem copy, no update call.

- [ ] **Step 2: Run to verify they fail**

Run: `python -m pytest tests/core/test_address_flow.py -v`
Expected: FAIL (`ModuleNotFoundError: app.core.address_flow`).

- [ ] **Step 3: Implement `core/address_flow.py`** following the behaviour lists above. Skeleton (fill every branch exactly as specified; copy keys come from Task 6):

```python
"""The address-change offer and commit steps (Plan 3, spec section 5).

The LLM never reaches here: the exchange-style agent reports FACTS (AddressChangeFacts) and this
module re-fetches the order LIVE, ownership-checks it (``resolve_by_gid``), decides everything
deterministically and either asks for the missing part or builds the read-back with one button.
Nothing is mutated here; the only mutation is ``commit_pending_address`` on the deterministic
"Yes, update address" tap. Pure of adapters: only Protocols and value types are imported.
"""

import json
import logging
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Final, Protocol

from app.channels.copy import copy_for
from app.channels.shopify_orders import choose_language
from app.core.address_gate import pincode_gate
from app.core.address_payloads import encode_update_payload
from app.core.address_rules import (
    ADDRESS_UPDATE_ACTION,
    ADDRESS_UPDATED_TAG,
    AddressChanges,
    AddressProblem,
    format_address,
    merge_address,
    validate_address,
)
from app.core.order_resolver import resolve_by_gid
from app.shopify.errors import ShopifyError
from app.shopify.models import AuthorizedOrder, Order, ShippingAddress

if TYPE_CHECKING:
    from app.store.base import IngestStore

logger = logging.getLogger("app.core.address_flow")

PENDING_TTL: Final = timedelta(minutes=30)
```

then `AddressChangeFacts`, `AddressOutcome`, the two Protocols, a private `async def _problems(order, address) -> tuple[AddressProblem, ...]` (validator first, gate only if the validator is clean), `evaluate_address_change` and `commit_pending_address`. Log only exception types, never address or phone content.

- [ ] **Step 4: Run to verify pass**

Run: `python -m pytest tests/core/test_address_flow.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add backend/app/core/address_flow.py backend/tests/core/test_address_flow.py
git commit -m "feat(core): deterministic address-change offer and commit steps

Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

---

### Task 11: "Yes, update address" tap dispatch

**Files:**
- Modify: `backend/app/core/order_actions.py` (`_parse_payload`, `dispatch_button`, `_MUTATION_AUDIT_ACTION`, new `_handle_address_update`)
- Test: `backend/tests/core/test_address_update_tap.py`

**Interfaces:**
- Consumes: `decode_update_payload` (Task 3), `commit_pending_address` and `AddressOutcome` (Task 10), `hand_over_to_team` / `_size_change_case` pattern for handoff (read `_size_change_case` at ~626-655 and reuse the same helper for a `handoff=True` outcome).
- Produces: `_parse_payload` returns `("address_update", gid)` for `order:addr:update:{id}|{gid}`; the pending id is re-decoded inside the handler from the payload; `_handle_address_update`.

Behaviour: the dispatcher has already re-fetched live and ownership-checked (`resolve_by_gid`). `_handle_address_update` calls `commit_pending_address(c.shopify, c.ingest, auth, pending_id, event.wa_id, event.message_id, lang)` and sends `outcome.text`; for `outcome.handoff` it also opens the team case the way `_size_change_case` does. A `ShopifyError` is NOT swallowed inside the handler; add `"address_update": ADDRESS_UPDATE_ACTION` to `_MUTATION_AUDIT_ACTION` so the existing outer handler records the audit `error` row, and special-case that handler's reply: for `action == "address_update"` reply `address_failed` instead of `error_fallback` (the pending row is spent, so the generic "try again" would be misleading).

- [ ] **Step 1: Write the failing tests** (reuse the Task 9 fixtures): tap commits and replies `address_updated`; tap twice (double tap) calls `update_shipping_address` once; a tap with a foreign phone replies `not_found` and never consumes the pending row; `update_shipping_address` raising `ShopifyGraphQLError` records an `address_update`/`error` audit row and replies `address_failed`; a malformed id payload falls to the generic `error_fallback` (parse returns None); a typed text of "yes" does NOT mutate (assert the dispatcher is never reached from the text path: `evaluate_address_change` is the only thing that runs on text, covered in Task 13).

- [ ] **Step 2: Run to verify they fail**

Run: `python -m pytest tests/core/test_address_update_tap.py -v`
Expected: FAIL (payload parses to None).

- [ ] **Step 3: Implement** the parse branch (`decode_update_payload(payload)` returning `("address_update", gid)`), the `elif action == "address_update":` dispatch, the handler, the audit mapping and the `address_failed` reply special case in the `except ShopifyError` block.

- [ ] **Step 4: Run to verify pass, plus regressions**

Run: `python -m pytest tests/core/test_address_update_tap.py tests/core/test_address_taps.py tests/core/test_button_dispatch.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add backend/app/core/order_actions.py backend/tests/core/test_address_update_tap.py
git commit -m "feat(core): Yes update address tap runs orderUpdate behind the ownership gate

Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

---

### Task 12: Address agent (LLM reports changed-field facts only) and the new intent

**Files:**
- Create: `backend/app/agents/address.py`
- Modify: `backend/app/agents/router.py` (`Intent`, `_INTENTS`, prompt), `backend/app/agents/base.py` (`AgentReply.address_change`)
- Test: `backend/tests/agents/test_address.py`, extend `backend/tests/agents/test_router.py`

**Interfaces:**
- Consumes: `AgentContext`, `AgentReply`, `personality_for`, `extract_json_blob`, `extract_reply_text`, `model_asked_for_handoff` from `app.agents.base`; `AddressChangeFacts` (Task 10); `AddressChanges` (Task 2). Read `backend/app/agents/exchange.py` (esp. `run`, `_validated_size_change`, the prompt builder and the provider call) and follow its structure exactly for the provider call, timeout and error fallback.
- Produces: `async def run(context: AgentContext) -> AgentReply`; `AgentReply.address_change: AddressChangeFacts | None = None`; intent literal `"address_change"`.

Agent contract: the system prompt gets the personality, then lists ONLY the customer's resolved orders as `<order name> | <gid> | not yet shipped / already shipped / cancelled` (NO current address, NO phone: the model only extracts what the customer typed). It tells the model:
- If the customer wants to change or correct a delivery address, ask for whatever is missing in one short sentence, or, once the message states address details, extract ONLY the fields the customer actually stated into `"address_change": {"order_gid": "<exact gid from the list>", "address1": str|null, "address2": str|null, "city": str|null, "state": str|null, "pincode": str|null, "phone": str|null}`.
- Never say the address "has been changed"; the system will show the new address and ask the customer to confirm with a button.
- If there is more than one order and the customer did not say which, ask which order (do not set `address_change`).
- Set `address_change` to null for everything else. Reply JSON: `{"reply": "...", "handoff": false, "complaint_kind": null, "address_change": ...}`.

Validation `_validated_address_change(data, orders)` (all failures log type only and return None, never raise): the value must be a dict; `order_gid` must be exactly one of `context.orders[*].order.gid`; every field must be `None` or a `str`; each non-null string is whitespace-collapsed, must be 1 to 120 characters (`pincode` 1 to 12, `phone` 1 to 20) and must contain no control characters (`unicodedata.category` starting with `C`); fields that fail are dropped rather than failing the whole message only when blank, otherwise the whole object is rejected; at least one field must survive or the result is None. Returns `AddressChangeFacts(order_gid, AddressChanges(...))`.

- [ ] **Step 1: Write the failing tests.** For `test_address.py`, use the fake provider pattern from `tests/agents/test_exchange_size_change.py`. Required cases: valid JSON with `address1` and `pincode` produces `AgentReply(address_change=facts)` with those exact values and the reply text; an `order_gid` not in `context.orders` produces `address_change is None`; a prompt-injection style value such as `"city": "Surat\u202e"` or a 500-character `address1` is rejected; all-null fields produce `None`; non-JSON provider output falls back to the plain reply with no facts; a provider error returns the fixed fallback reply (`copy_for("error_fallback", context.language)`) with no facts; the system prompt sent to the provider contains the order name and gid but does NOT contain the customer's address, street or phone (assert on the captured messages with an order whose `shipping_address` is set). For `test_router.py` add: a provider returning `{"intent": "address_change"}` yields `"address_change"`, and the prompt text includes the new category.

- [ ] **Step 2: Run to verify they fail**

Run: `python -m pytest tests/agents/test_address.py tests/agents/test_router.py -v`
Expected: FAIL (module and intent missing).

- [ ] **Step 3: Implement.** Router: add `"address_change"` to `Intent` and `_INTENTS`; add this category to `_ROUTER_PROMPT` before `customer_support`, and change the "one of the six categories" wording to seven:

```
- address_change: the customer wants to change, correct or update the DELIVERY ADDRESS of an \
order they placed, OR is sending a new/corrected address (house number, street, city, state, \
pincode or phone for delivery), including a reply that gives the address right after the bot \
asked for it. A question about general shipping areas is policy, not this.
```

Base: add `address_change: AddressChangeFacts | None = None` to `AgentReply` (import `AddressChangeFacts`; check for an import cycle `agents.base` to `core.address_flow` to `core.order_resolver`; if it cycles, move `AddressChangeFacts` into `app/core/address_rules.py` next to `AddressChanges` and import it from there everywhere, updating Task 10's import accordingly). Create `agents/address.py` per the contract.

- [ ] **Step 4: Run to verify pass, plus regressions**

Run: `python -m pytest tests/agents -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add backend/app/agents backend/tests/agents
git commit -m "feat(agents): address_change intent and a facts-only address agent

Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

---

### Task 13: Conversation wiring (typed address to read-back, never a mutation)

**Files:**
- Modify: `backend/app/core/conversation.py` (`_run_agent` ~201-215; the resolution block ~1559-1578; the size-change block ~1653-1680)
- Test: `backend/tests/core/test_address_wiring.py` (copy the harness style of `tests/core/test_cancel_offer_wiring.py` / `tests/core/harness.py`)

**Interfaces:**
- Consumes: `address.run` (Task 12), `evaluate_address_change`, `AddressChangeFacts` (Task 10).
- Produces: intent `address_change` resolves the customer's orders LIVE from Shopify (like `exchange`: the mirror carries no shipping address); `_run_agent` dispatches it; when `agent_reply.address_change` is set the deterministic offer step runs and replaces the reply text and buttons.

- [ ] **Step 1: Write the failing tests.** Required: with a fake LLM that returns intent `address_change` then an agent reply carrying facts (`address1`, `pincode`), `run_turn` sends a read-back message with ONE button whose id decodes to the new pending id, and `FakeShopify.update_shipping_address` is never called and no tag is added (assert zero mutation calls); with facts for an invalid pincode the customer receives the pincode problem copy and no button; with a dispatched order the reply is `address_too_late` and a support case is opened (the same handoff path the size-change "too late" uses); when the agent returns no facts (it is asking a question) the customer receives the agent's text and nothing is stored; a customer typing "yes" or "haan" after the read-back is classified by the LLM like any message and no `update_shipping_address` call occurs (assert zero calls); the orders for an `address_change` turn come from `c.shopify` (assert the mirror source is not used).

- [ ] **Step 2: Run to verify they fail**

Run: `python -m pytest tests/core/test_address_wiring.py -v`
Expected: FAIL.

- [ ] **Step 3: Implement.**
1. `_run_agent`: add `if intent == "address_change": return await address.run(context)` (import the module alongside the other agents).
2. In the resolution block change `if intent in ("order_tracking", "exchange"):` to include `"address_change"`, and the source selection to `c.shopify if intent in ("exchange", "address_change") else MirrorOrderSource(...)`; extend the comment explaining why (the mirror has no shipping address). Do not fetch `exchange_requests` for it (that branch is `intent == "exchange"` only).
3. After the size-change block add:

```python
    if agent_reply.address_change is not None:
        # The address agent only reports facts; the deterministic step re-fetches the order LIVE,
        # re-checks ownership, merges, validates and builds the read-back with one button. It
        # never mutates (the only mutation is the later "Yes, update address" tap).
        async with timed("address_change_offer"):
            address_outcome = await evaluate_address_change(
                c.shopify,
                c.ingest,
                event.wa_id,
                agent_reply.address_change,
                language,
                preferred=preferred,
            )
        agent_reply = replace(
            agent_reply,
            text=address_outcome.text,
            handoff=address_outcome.handoff,
            buttons=address_outcome.buttons,
            address_change=None,
            handoff_pre_ack=address_outcome.text if address_outcome.handoff else None,
        )
```

   (import `evaluate_address_change`).

- [ ] **Step 4: Run to verify pass, plus the whole conversation regression set**

Run: `python -m pytest tests/core/test_address_wiring.py tests/core/test_conversation.py tests/core/test_cancel_offer_wiring.py tests/agents -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add backend/app/core/conversation.py backend/tests/core/test_address_wiring.py
git commit -m "feat(core): route typed address changes to the deterministic read-back offer

Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

---

### Task 14: End-to-end integration, safety review, docs

**Files:**
- Test: `backend/tests/test_address_flow_e2e.py`
- Modify: `docs/FR/_pipeline_status.md`, `docs/memory/component_registry.md`, `docs/memory/api_registry.md`, `docs/memory/error_learnings.md` (via the `doc-updater` agent)

- [ ] **Step 1: Write the end-to-end tests** (in-memory container, fake Meta sender, fake Shopify with an order and shipping address), covering the spec section 8 matrix:
  - prepaid order push sent, drain at +9 min queues nothing, drain at +11 min queues and sends `v2_address`, drain at +20 min queues nothing more;
  - COD: push sent, Confirm tap, next drain sends `v2_address` immediately; COD with no tap: sent at +10 min;
  - order cancelled or fulfilled before the due time: no template, skip reason recorded, nothing retried;
  - tap "Address is Correct" adds `address-confirmed` once;
  - typed address change, then the button, then `orderUpdate` with the merged address and `address-updated`; every step used a live re-fetch (count `get_order` calls);
  - typed "yes" without a tap never mutates;
  - dispatched after the read-back but before the tap: refused, no update, pending row left unconsumed;
  - send_mode shadow or an allowlist miss: the template row is suppressed by the existing drain policy and the tap path replies nothing;
  - the result dict of `run_outbox_drain` with nothing due equals the pre-change shape.

- [ ] **Step 2: Run the entire suite and the quality gates**

Run: `python -m pytest -q`, `python -m ruff check app tests`, `python -m ruff format --check app tests`, `python -m mypy app`
Expected: all green. Then run the no-secrets compliance grep from `.claude/rules/python/no-secrets.md` over every new or changed file in `app/`: it must return empty.

- [ ] **Step 3: Review gates.** Dispatch `code-reviewer` on the changed files, then `security-reviewer` (sensitive surfaces: webhook-driven mutation, ownership, address PII storage and erasure, prompt injection into `orderUpdate`). Fix findings through the `developer` agent and re-run Step 2.

- [ ] **Step 4: Docs.** Dispatch `doc-updater` to update the registries and `docs/FR/_pipeline_status.md` (Plan 3 status, the owner-run migration `add_address_prompts` listed as PENDING OWNER ACTION, and the go-live checklist below). Append any non-obvious findings to `docs/memory/error_learnings.md`.

- [ ] **Step 5: Commit**

```bash
git add backend/tests/test_address_flow_e2e.py docs
git commit -m "test(address): end-to-end matrix; docs: Plan 3 registries and status

Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

---

## Go-live checklist (owner actions, NOT automated)

1. Apply the `schema.sql` additions (`order_mappings` columns, `pending_address_changes`) to the production database BEFORE deploying the code. Do not let the agent apply it; the owner confirms and runs it (CRITICAL RULE 5).
2. Confirm in Meta that `v2_address` shows Active in English and Hindi (done as of 2026-12-20; the quality rating was still "pending").
3. Verify the India province-code table against Shopify with one real test order and a real state change before announcing the feature (a wrong code only makes `orderUpdate` return a user error, which the customer sees as the "team will help" reply, never a wrong address).
4. After deploy, check the first `outbox_drain` run in GitHub Actions is green and returns the `address_prompts` key once a due order exists.
5. No `git push` until the owner approves (Vercel auto-deploys from `main`).

## Deferred (not in this plan)

- Plan 4: pincode directory, templates 9 and 10, COD auto-cancel, the courier address-failure trigger; they attach at `core/address_gate.pincode_gate`.
- Admin manual-resend entry for `v2_address` in `admin/template_catalog.py` (the template is not in the manual-resend list; add only if the owner asks).
- Changing the customer name on an order.
