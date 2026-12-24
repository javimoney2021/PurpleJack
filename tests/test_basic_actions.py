import os
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault("DISCORD_TOKEN", "test-token")
os.environ.setdefault("DATABASE_URL", "postgresql://test:test@localhost/test")

from core import cache, database


class BasicActionTests(unittest.IsolatedAsyncioTestCase):
    async def test_work_and_crime_settle_coins_and_cooldown_once(self):
        for game, success in (("work", True), ("crime", True), ("crime", False)):
            with self.subTest(game=game, success=success):
                pool, conn = MagicMock(), MagicMock()
                pool.acquire.return_value.__aenter__.return_value = conn
                user = {"bank": 500, "balance": 1000, "cooldown_work": 0, "cooldown_crime": 0}
                conn.fetchrow = AsyncMock(side_effect=[user, {**user, f"cooldown_{game}": 300}])
                conn.execute = AsyncMock()
                with patch.object(database, "pool", pool), patch.object(database, "get_user", new=AsyncMock()), \
                     patch.object(cache, "get_cached", return_value=user), patch.object(cache, "set_cache") as save:
                    self.assertEqual(await database.resolve_basic_action(42, game, 300, 60, 20, success), {"ok": True})
                    self.assertEqual(await database.resolve_basic_action(42, game, 301, 60, 20, success), {"expires_at": 360})
                conn.execute.assert_awaited_once()
                save.assert_called_once()
                state = save.call_args.args[1]
                self.assertEqual(state["bank"], 500 if success else 480)
                self.assertEqual(state["balance"], 1020 if success else 1000)
                self.assertEqual(state[f"cooldown_{game}"], 300)

    async def test_wager_settlement_only_credits_coins_once(self):
        for game, payout, status in (("ruleta", 2000, "settled"), ("dados", 0, "lost"),
                                     ("memo", 3000, "settled"), ("bj", 1000, "refunded")):
            with self.subTest(game=game):
                pool, conn = MagicMock(), MagicMock()
                pool.acquire.return_value.__aenter__.return_value = conn
                wager = {"game": game, "amount": 1000, "source": "balance",
                         "expires_at": float("inf"), "status": "pending"}
                conn.fetchrow = AsyncMock(side_effect=[{"user_id": 42}, wager,
                                                       {"user_id": 42}, {**wager, "status": status}])
                conn.execute = AsyncMock()
                user = {"balance": 1000, "bank": 0, "cooldown_work": 0, "cooldown_crime": 0}
                with patch.object(database, "pool", pool), patch.object(database, "get_user", new=AsyncMock()), \
                     patch.object(cache, "get_cached", return_value=user), \
                     patch.object(cache, "update_cached_balance") as credit:
                    result = await database.finalize_wager("w", payout=payout, status=status)
                    repeat = await database.finalize_wager("w", payout=payout, status=status)
                self.assertTrue(result["ok"])
                self.assertEqual(result["payout"], payout)
                self.assertEqual(repeat["reason"], "already_finalized")
                self.assertEqual(credit.call_count, int(payout > 0))
                self.assertEqual(conn.execute.await_args_list[0].args[1], 1000 + payout)
                self.assertEqual(conn.execute.await_count, 3 if game == "memo" else 2)
