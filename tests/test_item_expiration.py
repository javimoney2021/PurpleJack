"""Caducidad de inventario: workers, filtrado y lotes."""

import asyncio
import os
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault("DISCORD_TOKEN", "test-token")
os.environ.setdefault("DATABASE_URL", "postgresql://test:test@localhost/test")
os.environ.setdefault("GUILD_ID", "980073134411644939")

from core import database
from modules import shop
from modules.shop import Shop


class _AsyncContext:
    def __init__(self, value):
        self.value = value

    async def __aenter__(self):
        return self.value

    async def __aexit__(self, kind, error, traceback):
        return False


def _pool_for(conn):
    pool = MagicMock()
    pool.acquire.return_value = _AsyncContext(conn)
    return pool


class ShopWorkerLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_cog_load_does_not_start_workers_before_login(self):
        bot = MagicMock()
        bot.is_ready.return_value = False
        cog = Shop(bot)

        await cog.cog_load()

        self.assertIsNone(cog._item_use_log_task)
        self.assertIsNone(cog._item_expiration_task)

    async def test_on_ready_starts_both_workers(self):
        bot = MagicMock()
        bot.is_ready.return_value = True
        bot.wait_until_ready = AsyncMock()
        bot.is_closed.return_value = True
        cog = Shop(bot)

        await cog.on_ready()
        await asyncio.sleep(0)

        self.assertIsNotNone(cog._item_use_log_task)
        self.assertIsNotNone(cog._item_expiration_task)
        self.assertTrue(cog._item_use_log_task.done())
        self.assertTrue(cog._item_expiration_task.done())

    async def test_on_ready_is_idempotent(self):
        bot = MagicMock()
        bot.is_ready.return_value = True
        bot.wait_until_ready = AsyncMock()
        bot.is_closed.return_value = True
        cog = Shop(bot)

        await cog.on_ready()
        first = cog._item_expiration_task
        await cog.on_ready()

        self.assertIs(cog._item_expiration_task, first)

    def test_expiration_interval_is_two_hours(self):
        self.assertEqual(shop.ITEM_EXPIRATION_WORKER_SECONDS, 2 * 60 * 60)


class InventoryExpirationStorageTests(unittest.IsolatedAsyncioTestCase):
    async def test_inventory_query_discounts_expired_lots(self):
        conn = MagicMock()
        conn.fetch = AsyncMock(return_value=[{
            "id": 7, "nombre": "Tarjeta", "cantidad": 1, "expira_en": None,
        }])
        with patch.object(database, "pool", _pool_for(conn)), \
             patch("core.database.time.time", return_value=1000.0):
            items = await database.get_inventory_from_db(42)

        self.assertEqual(items[0]["cantidad"], 1)
        sql = conn.fetch.await_args.args[0]
        self.assertIn("FILTER (WHERE iv.expira_en <= $2)", sql)
        self.assertIn("HAVING", sql)
        self.assertEqual(conn.fetch.await_args.args[1:], (42, 1000.0))

    async def test_cached_inventory_is_recomputed_after_expiry(self):
        cached = [{"nombre": "Tarjeta", "cantidad": 1, "expira_en": 999.0}]
        with patch.object(database.cache, "get_inventory_cache", return_value=cached), \
             patch.object(database.cache, "set_inventory_cache") as set_cache, \
             patch.object(
                 database, "get_inventory_from_db",
                 new=AsyncMock(return_value=[{"nombre": "Tarjeta"}]),
             ) as fetch, patch("core.database.time.time", return_value=1000.0):
            items = await database.get_inventory(42)

        self.assertEqual(items, [{"nombre": "Tarjeta"}])
        fetch.assert_awaited_once_with(42)
        set_cache.assert_called_once_with(42, items)

    async def test_consume_rejects_item_owned_only_as_expired_lots(self):
        conn = MagicMock()
        conn.fetchrow = AsyncMock(side_effect=[
            {"cantidad": 1},
            {"nombre": "Tarjeta", "cd_boost": False, "caduca_dias": 7},
            {"vencidas": 1, "vigentes": 0},
        ])
        conn.fetch = AsyncMock()
        conn.fetchval = AsyncMock()
        conn.execute = AsyncMock()
        conn.transaction.return_value = _AsyncContext(None)

        with patch.object(database, "pool", _pool_for(conn)):
            result = await database.consume_inventory_item(42, 7)

        self.assertEqual(result, {"ok": False, "reason": "expired"})
        conn.execute.assert_not_awaited()

    async def test_consume_allows_valid_lot_next_to_expired_one(self):
        conn = MagicMock()
        conn.fetchrow = AsyncMock(side_effect=[
            {"cantidad": 2},
            {"nombre": "Tarjeta", "cd_boost": False, "caduca_dias": 7},
            {"vencidas": 1, "vigentes": 1},
        ])
        conn.fetch = AsyncMock(return_value=[])
        conn.fetchval = AsyncMock(return_value=None)
        conn.execute = AsyncMock()
        conn.transaction.return_value = _AsyncContext(None)

        with patch.object(database, "pool", _pool_for(conn)), \
             patch.object(database, "_descontar_lotes_vencibles", new=AsyncMock()):
            result = await database.consume_inventory_item(42, 7)

        self.assertTrue(result["ok"])
        conn.execute.assert_awaited()

    async def test_staff_grant_creates_expiry_lot_without_restocking(self):
        conn = MagicMock()
        conn.fetchrow = AsyncMock(side_effect=[
            {"caduca_dias": 3},
            {"cantidad": 2},
        ])
        conn.execute = AsyncMock()
        conn.transaction.return_value = _AsyncContext(None)

        with patch.object(database, "pool", _pool_for(conn)):
            result = await database.add_to_inventory(42, 7, 2)

        self.assertEqual(result, {"ok": True, "quantity": 2})
        sql = conn.execute.await_args.args[0]
        self.assertIn("inventario_vencimientos", sql)
        self.assertIn("VALUES ($1, $2, $3, 0, $4, $5)", sql)
        args = conn.execute.await_args.args[1:]
        self.assertEqual(args[:3], (42, 7, 2))
        self.assertEqual(args[3] - args[4], 3 * 86400)

    async def test_worker_removes_expired_lot_and_restocks_shop(self):
        conn = MagicMock()
        statements = []

        async def fetch(query, *_args):
            if "FROM inventario_vencimientos" in query:
                return [{
                    "id": 1, "user_id": 42, "item_id": 7,
                    "cantidad": 1, "stock_unidades": 1,
                }]
            return []

        async def fetchrow(query, *_args):
            if "FROM inventario" in query:
                return {"cantidad": 1}
            if "UPDATE items" in query:
                return {"stock": 5}
            return None

        async def execute(query, *_args):
            statements.append(" ".join(query.split()))

        conn.fetch = AsyncMock(side_effect=fetch)
        conn.fetchrow = AsyncMock(side_effect=fetchrow)
        conn.execute = AsyncMock(side_effect=execute)
        conn.transaction.return_value = _AsyncContext(None)

        with patch.object(database, "pool", _pool_for(conn)), \
             patch.object(database.cache, "invalidate_inventory_cache") as invalidate, \
             patch.object(
                 database, "load_items_to_cache", new=AsyncMock(),
             ) as reload:
            result = await database.retirar_items_vencidos(500)

        self.assertEqual(result["lotes"], 1)
        self.assertEqual(result["unidades_retiradas"], 1)
        self.assertEqual(result["stock_repuesto"], 1)
        invalidate.assert_called_once_with(42)
        reload.assert_awaited_once()
        self.assertTrue(any(
            "DELETE FROM inventario_vencimientos" in sql for sql in statements
        ))
        self.assertTrue(any(
            "UPDATE items" in call.args[0]
            for call in conn.fetchrow.await_args_list
        ))
        item_lock = next(
            i for i, sql in enumerate(statements) if "FROM items" in sql
        )
        inventory_delete = next(
            i for i, sql in enumerate(statements)
            if "DELETE FROM inventario WHERE" in sql
        )
        self.assertLess(item_lock, inventory_delete)


if __name__ == "__main__":
    unittest.main()
