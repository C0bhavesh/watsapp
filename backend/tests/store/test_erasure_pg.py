"""Gated real-Postgres proof of the DPDP erasure dual-key fix (order_actions.actor_wa_id and
exchange_requests.phone_e164 both stored raw OR +E.164). Skips cleanly without TEST_DATABASE_URL
(confirmed UNSET in this environment; never point it at production). Every seeded row is scoped to
per-run-unique order_gids and torn down via cleanup_pg.
"""

import os
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field

import pytest

from app.store.pg_factory import LazyPool
from app.store.postgres import PostgresExchangeStore, PostgresIngestStore
from tests.pg_cleanup import cleanup_pg

DSN = os.environ.get("TEST_DATABASE_URL", "")
pytestmark = pytest.mark.skipif(not DSN, reason="TEST_DATABASE_URL not set")


@pytest.fixture
async def pool() -> AsyncIterator[LazyPool]:
    p = LazyPool(DSN)
    yield p
    await p.close()


@dataclass
class _Keys:
    order_gids: list[str] = field(default_factory=list)


@pytest.fixture
async def keys(pool: LazyPool) -> AsyncIterator[_Keys]:
    k = _Keys()
    try:
        yield k
    finally:
        await cleanup_pg(pool, order_gids=k.order_gids)


async def test_delete_by_phone_dual_keys_order_actions_pg(pool: LazyPool, keys: _Keys) -> None:
    """actor_wa_id is written RAW (no +); erasure binds the +E.164. Both forms must be erased, and
    only those — another customer's row and a non-phone 'system' actor must survive."""
    store = PostgresIngestStore(pool)
    run = uuid.uuid4()
    gids = {
        "raw": f"gid://shopify/Order/oa-raw-{run}",
        "norm": f"gid://shopify/Order/oa-norm-{run}",
        "other": f"gid://shopify/Order/oa-other-{run}",
        "system": f"gid://shopify/Order/oa-system-{run}",
    }
    keys.order_gids.extend(gids.values())
    await store.record_order_action(gids["raw"], "confirm", "919111111111", None, "ok", None)
    await store.record_order_action(gids["norm"], "confirm", "+919111111111", None, "ok", None)
    await store.record_order_action(gids["other"], "confirm", "919222222222", None, "ok", None)
    await store.record_order_action(gids["system"], "cancel_requested", "system", None, "ok", None)

    result = await store.delete_by_phone("+919111111111")

    assert result.order_actions == 2
    survivors = await store.find_order_actions_by_wa_ids(["919222222222", "system"])
    assert {gids["other"], gids["system"]} == {r.order_gid for r in survivors}
    # The erased customer's rows are gone under both forms.
    assert await store.find_order_actions_by_wa_ids(["919111111111", "+919111111111"]) == []


async def test_delete_by_phone_dual_keys_exchange_requests_pg(pool: LazyPool, keys: _Keys) -> None:
    """exchange_requests has no FK cascade; the erasure transaction deletes it directly, dual-keyed
    on the +E.164 and the raw form, leaving another customer's request untouched."""
    ingest = PostgresIngestStore(pool)
    exchanges = PostgresExchangeStore(pool)
    run = uuid.uuid4()
    gid_raw = f"gid://shopify/Order/ex-raw-{run}"
    gid_norm = f"gid://shopify/Order/ex-norm-{run}"
    gid_other = f"gid://shopify/Order/ex-other-{run}"
    keys.order_gids.extend([gid_raw, gid_norm, gid_other])
    await exchanges.create(gid_raw, "tavas-raw", "919111111111", "M")
    await exchanges.create(gid_norm, "tavas-norm", "+919111111111", "L")
    await exchanges.create(gid_other, "tavas-other", "919222222222", "S")

    result = await ingest.delete_by_phone("+919111111111")

    assert result.exchange_requests == 2
    assert await exchanges.list_for_phone("+919111111111") == []
    assert await exchanges.list_for_phone("919111111111") == []
    survivors = await exchanges.list_for_phone("919222222222")
    assert [r.order_gid for r in survivors] == [gid_other]
