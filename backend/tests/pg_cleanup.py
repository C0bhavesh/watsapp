"""Shared cleanup helper for the gated Postgres tests (import: ``from tests.pg_cleanup import
cleanup_pg``).

Every test that writes to the SHARED ``TEST_DATABASE_URL`` database must delete exactly the rows
it created, matched by its own per-run-unique keys -- never a broad delete of the scratch DB.
This bundles the scoped, key-matched deletes in one FK-safe order so each leaking test can clean
up in a single ``finally`` call instead of duplicating the SQL.

FK-safe ordering (see app/store/schema.sql):
  * ``messages`` has a plain ``REFERENCES conversations(id)`` (NO cascade), so message rows are
    deleted before their conversations; ``support_cases`` / ``complaint_*`` DO cascade off
    conversations, so deleting a conversation clears them.
  * ``order_items`` / ``fulfillments`` / ``pending_delivery_confirmations`` cascade off
    ``orders``; ``orders.customer_gid`` is ``ON DELETE SET NULL``, so order rows are deleted
    before the customer rows they point at.

Every delete is scoped to the caller's own keys (``WHERE col = ANY($1::text[])``), so passing a
key for a table a test never touched is a harmless zero-row no-op. ``outbound_messages`` written by
``ingest_order_created`` use the ``order_created:<order_gid>`` dedupe key, which is derived from
``order_gids`` automatically; pass any other dedupe key (reminders, fulfillment notifications)
explicitly via ``dedupe_keys``.
"""

from collections.abc import Sequence

from app.store.pg_factory import LazyPool


async def cleanup_pg(
    pool: LazyPool,
    *,
    order_gids: Sequence[str] = (),
    customer_gids: Sequence[str] = (),
    dedupe_keys: Sequence[str] = (),
    webhook_ids: Sequence[str] = (),
    user_ids: Sequence[str] = (),
    inbound_phones: Sequence[str] = (),
    health_kinds: Sequence[str] = (),
    alert_keys: Sequence[str] = (),
    config_keys: Sequence[str] = (),
    processed_message_ids: Sequence[str] = (),
) -> None:
    order_gids = list(order_gids)
    all_dedupe = [*dedupe_keys, *(f"order_created:{gid}" for gid in order_gids)]
    async with pool.acquire() as conn:
        if user_ids:
            await conn.execute(
                "DELETE FROM messages WHERE conversation_id IN "
                "(SELECT id FROM conversations WHERE user_id = ANY($1::text[]))",
                list(user_ids),
            )
            await conn.execute(
                "DELETE FROM conversations WHERE user_id = ANY($1::text[])", list(user_ids)
            )
        if all_dedupe:
            await conn.execute(
                "DELETE FROM outbound_messages WHERE dedupe_key = ANY($1::text[])", all_dedupe
            )
        if order_gids:
            await conn.execute(
                "DELETE FROM order_actions WHERE order_gid = ANY($1::text[])", order_gids
            )
            await conn.execute(
                "DELETE FROM order_mappings WHERE order_gid = ANY($1::text[])", order_gids
            )
            await conn.execute(
                "DELETE FROM exchange_requests WHERE order_gid = ANY($1::text[])", order_gids
            )
        if webhook_ids:
            await conn.execute(
                "DELETE FROM processed_webhooks WHERE webhook_id = ANY($1::text[])",
                list(webhook_ids),
            )
        if order_gids:
            # Cascades to order_items / fulfillments / pending_delivery_confirmations.
            await conn.execute("DELETE FROM orders WHERE gid = ANY($1::text[])", order_gids)
        if customer_gids:
            await conn.execute(
                "DELETE FROM customers WHERE gid = ANY($1::text[])", list(customer_gids)
            )
        if inbound_phones:
            await conn.execute(
                "DELETE FROM inbound_images WHERE phone_e164 = ANY($1::text[])",
                list(inbound_phones),
            )
        if health_kinds:
            await conn.execute(
                "DELETE FROM health_events WHERE kind = ANY($1::text[])", list(health_kinds)
            )
        if alert_keys:
            await conn.execute(
                "DELETE FROM alert_state WHERE rule_key = ANY($1::text[])", list(alert_keys)
            )
        if config_keys:
            await conn.execute(
                "DELETE FROM app_config WHERE key = ANY($1::text[])", list(config_keys)
            )
        if processed_message_ids:
            await conn.execute(
                "DELETE FROM processed_messages WHERE message_id = ANY($1::text[])",
                list(processed_message_ids),
            )
