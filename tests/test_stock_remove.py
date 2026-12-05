import os
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault("DISCORD_TOKEN", "test-token")
os.environ.setdefault("DATABASE_URL", "postgresql://test:test@localhost/test")

from core import database
from modules.staff import Staff


class StockRemoveTests(unittest.IsolatedAsyncioTestCase):
    async def test_stock_removal_and_cache_refresh(self):
        for stock, amount, status in ((4, 4, "updated"), (4, 5, "insufficient"),
                                      (-1, 3, "unlimited"), (None, 3, "not_found"),
                                      (4, -1, "invalid_quantity")):
            with self.subTest(status=status):
                pool = MagicMock()
                conn = MagicMock()
                pool.acquire.return_value.__aenter__.return_value = conn
                conn.fetchval = AsyncMock(side_effect=[stock, 0])
                with patch.object(database, "pool", pool), \
                     patch.object(database, "load_items_to_cache", new_callable=AsyncMock) as refresh:
                    result = await database.remove_stock(7, amount)
                self.assertEqual(result["status"], status)
                if status == "updated":
                    self.assertEqual((result["previous_stock"], result["stock"]), (4, 0))
                    self.assertIn("FOR UPDATE", conn.fetchval.await_args_list[0].args[0])
                    self.assertEqual(conn.fetchval.await_args.args[1:], (7, 4))
                    refresh.assert_awaited_once()
                else:
                    self.assertLessEqual(conn.fetchval.await_count, 1)
                    refresh.assert_not_awaited()

    async def test_command_uses_staff_check_and_stock_add_autocomplete(self):
        self.assertTrue(Staff.stock_remove.checks)
        item_option = next(p for p in Staff.stock_remove.parameters if p.name == "item")
        self.assertTrue(item_option.autocomplete)
        with patch("modules.staff.cache.get_items_cache", return_value=[{"nombre": "Veterano"}]):
            choices = await Staff.stock_remove_autocomplete(Staff(None), None, "vete")
        self.assertEqual([(choice.name, choice.value) for choice in choices], [("Veterano", "Veterano")])

    async def test_command_reports_previous_and_updated_stock(self):
        interaction = SimpleNamespace(response=SimpleNamespace(defer=AsyncMock()),
                                      edit_original_response=AsyncMock())
        with patch("modules.staff.get_item_by_name", new=AsyncMock(return_value={"id": 7, "nombre": "Veterano"})), \
             patch("modules.staff.remove_stock", new=AsyncMock(return_value={
                 "status": "updated", "previous_stock": 4, "stock": 0,
             })) as remove:
            await Staff.stock_remove.callback(Staff(None), interaction, "Veterano", 4)
        remove.assert_awaited_once_with(7, 4)
        interaction.response.defer.assert_awaited_once_with(ephemeral=True)
        self.assertIn("`4` → `0`", interaction.edit_original_response.await_args.kwargs["content"])
