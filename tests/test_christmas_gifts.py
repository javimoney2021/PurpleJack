import os
from datetime import datetime
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault("DISCORD_TOKEN", "test-token")
os.environ.setdefault("DATABASE_URL", "postgresql://test:test@localhost/test")

from core import cache, database
from core.config import BRT, COORDINADOR_ROLE_ID, STAFF_ROLE_ID, LOG_CHANNEL_ID
from core.christmas_reports import publish_christmas_gift_report
from core.christmas_rules import christmas_drop_active, gift_reward
from modules.player_commands import PlayerCommands
from modules.staff import Staff


class ChristmasGiftTests(unittest.IsolatedAsyncioTestCase):
    def test_drop_is_active_at_every_minute_of_day(self):
        for hour in range(24):
            for minute in range(60):
                now = datetime(2026, 12, 8, hour, minute, 59, tzinfo=BRT)
                self.assertTrue(christmas_drop_active(now), now)
        self.assertTrue(christmas_drop_active())

    async def test_grinch_cooldown_is_per_pair_and_only_extended_by_success(self):
        conn = SimpleNamespace(fetchval=AsyncMock(side_effect=[4600, None, 4600, None]), execute=AsyncMock())
        with patch.object(database, "_transfer_christmas_gifts", new=AsyncMock(
            side_effect=[(3, 4), (1, 6), None],
        )) as transfer, patch("core.christmas_rules.random.randint", side_effect=[5, 30, 8]) as roll:
            self.assertEqual(await database._steal_grinch_gifts(conn, 4, 1, 4599), ("cooldown", None, 0))
            transfer.assert_not_awaited()
            self.assertEqual(await database._steal_grinch_gifts(conn, 8, 1, 4599), ("stolen", (3, 4), 5))
            self.assertEqual(await database._steal_grinch_gifts(conn, 4, 1, 4600), ("stolen", (1, 6), 30))
            self.assertEqual(await database._steal_grinch_gifts(conn, 9, 1, 4600), ("insufficient", None, 0))
        self.assertEqual([call.args for call in roll.call_args_list], [(5, 30)] * 3)
        self.assertEqual([call.args[1:] for call in transfer.await_args_list], [(8, 1, 5), (4, 1, 30), (9, 1, 8)])
        self.assertEqual([call.args[1:] for call in conn.fetchval.await_args_list],
                         [(1, 4), (1, 8), (1, 4), (1, 9)])
        self.assertEqual([call.args[1:] for call in conn.execute.await_args_list],
                         [(1, 8, 8199), (1, 4, 8200)])

    def test_reward_rules(self):
        for game in ("ruleta", "dados", "bj", "memo", "crime"):
            self.assertIn(gift_reward(game, "win"), range(3, 6))
            self.assertEqual(gift_reward(game, "loss"), 1)
            self.assertEqual(gift_reward(game, "push"), 0)
        self.assertEqual(gift_reward("work", "win"), 3)
        self.assertEqual(gift_reward("work", "loss"), 3)

    async def test_basic_actions_persist_coin_result_and_reward_and_enforce_cooldown(self):
        for game, success, active, expected in (("work", True, True, 3), ("crime", True, True, 4),
                                                ("crime", False, True, 1), ("work", True, False, 0),
                                                ("crime", False, False, 0)):
            pool, conn = MagicMock(), MagicMock()
            pool.acquire.return_value.__aenter__.return_value = conn
            user = {"bank": 500, "balance": 1000, "cooldown_work": 0, "cooldown_crime": 0}
            conn.fetchrow = AsyncMock(side_effect=[user, {**user, f"cooldown_{game}": 300}])
            conn.execute = AsyncMock()
            with patch.object(database, "pool", pool), patch.object(database, "get_user", new=AsyncMock()), \
                 patch.object(cache, "get_cached", return_value=user), patch.object(cache, "set_cache") as save, \
                 patch.object(cache, "_christmas_gift_balances", {}), \
                 patch.object(database, "_credit_christmas_gifts", new=AsyncMock(return_value=expected)) as credit, \
                 patch.object(database, "christmas_drop_active", return_value=active), \
                 patch("core.christmas_rules.random.randint", return_value=4):
                self.assertEqual(await database.resolve_christmas_basic_action(42, game, 300, 60, 20, success),
                                 {"gifts": expected})
                self.assertEqual(await database.resolve_christmas_basic_action(42, game, 301, 60, 20, success),
                                 {"expires_at": 360})
                if expected:
                    credit.assert_awaited_once_with(conn, 42, expected)
                else:
                    credit.assert_not_awaited()
                conn.execute.assert_awaited_once()
                self.assertEqual(save.call_args.args[1]["bank"], 500 if success else 480)
                self.assertEqual(save.call_args.args[1]["balance"], 1020 if success else 1000)
                self.assertEqual(cache.get_christmas_gift_balance(42), expected)

    async def test_wager_finalization_only_awards_once_and_never_on_refund_or_push(self):
        for game, payout, status, pending, expected in (
            ("ruleta", 200, "settled", True, 4), ("dados", 0, "lost", True, 1),
            ("memo", 300, "settled", True, 4), ("bj", 0, "settled", True, 1),
            ("bj", 100, "settled", True, 0), ("dados", 100, "refunded", True, 0),
            ("ruleta", 200, "settled", False, 0), ("carrera", 200, "settled", True, 0),
            ("memo", 0, "lost", True, 0),
        ):
            with self.subTest(game=game, status=status, payout=payout, pending=pending):
                pool, conn = MagicMock(), MagicMock()
                pool.acquire.return_value.__aenter__.return_value = conn
                conn.fetchrow = AsyncMock(side_effect=[{"user_id": 42}, {
                    "game": game, "amount": 100, "source": "balance", "expires_at": float("inf"),
                    "status": "pending" if pending else "settled",
                }])
                conn.execute = AsyncMock()
                user = {"balance": 1000, "bank": 0, "cooldown_work": 0, "cooldown_crime": 0}
                with patch.object(database, "pool", pool), patch.object(database, "get_user", new=AsyncMock()), \
                     patch.object(cache, "get_cached", return_value=user), \
                     patch.object(cache, "update_cached_balance"), \
                     patch.object(cache, "_christmas_gift_balances", {}), \
                     patch.object(database, "_credit_christmas_gifts", new=AsyncMock(return_value=expected)) as credit, \
                     patch.object(database, "christmas_drop_active", return_value=not (game == "memo" and payout == 0)), \
                     patch("core.christmas_rules.random.randint", return_value=4):
                    result = await database.finalize_wager("wager", payout=payout, status=status)
                    self.assertEqual(result["ok"], pending)
                    self.assertEqual(result.get("gifts", 0), expected)
                    self.assertEqual(cache.get_christmas_gift_balance(42), expected)
                    if expected:
                        credit.assert_awaited_once_with(conn, 42, expected)
                    else:
                        credit.assert_not_awaited()

    def test_regalar_is_no_longer_available(self):
        self.assertNotIn("regalar", {cmd.name for cmd in PlayerCommands.__cog_app_commands__})
        self.assertFalse(hasattr(database, "send_christmas_gifts"))

    def test_startup_reports_success_only_when_gifts_are_ready(self):
        import bot as bot_module

        client = SimpleNamespace(get_cog=MagicMock(return_value=object()))
        with patch.object(bot_module, "TEST_MODE", False):
            with self.assertLogs(bot_module.logger, level="INFO") as logs:
                bot_module.verify_christmas_cog(
                    client, {"dar_regalos", "remover_regalos"}, cache_loaded=True, report_active=True,
                )
            self.assertIn("[NAVIDAD:OK]", logs.output[0])
            self.assertIn("/dar_regalos y /remover_regalos publicados", logs.output[0])
            with self.assertLogs(bot_module.logger, level="WARNING") as logs:
                bot_module.verify_christmas_cog(
                    client, {"dar_regalos"}, cache_loaded=False, report_active=False,
                )
            self.assertIn("/remover_regalos, caché de saldos, tarea de reporte diario", logs.output[0])

    async def test_db_adds_atomically_and_only_removes_available_gifts(self):
        pool = MagicMock()
        conn = MagicMock()
        pool.acquire.return_value.__aenter__.return_value = conn
        conn.fetchval = AsyncMock(side_effect=[5, 0, None])
        conn.execute = AsyncMock()
        with patch.object(database, "pool", pool), patch.object(cache, "_christmas_gift_balances", {}):
            self.assertEqual(await database.adjust_christmas_gifts(42, 5), 5)
            self.assertEqual(cache.get_christmas_gift_balance(42), 5)
            self.assertEqual(await database.adjust_christmas_gifts(42, -5), 0)
            self.assertIsNone(await database.adjust_christmas_gifts(42, -1))
            self.assertEqual(cache.get_christmas_gift_balance(42), 0)
            with self.assertRaises(ValueError):
                await database.adjust_christmas_gifts(42, 0)
        add, remove, insufficient = conn.fetchval.await_args_list
        self.assertIn("ON CONFLICT", add.args[0])
        self.assertIn("gifts >= $2", remove.args[0])
        self.assertEqual(insufficient.args[1:], (42, 1))

    async def test_daily_window_counts_only_receipts_between_noon_and_midnight_brt(self):
        conn = SimpleNamespace(execute=AsyncMock())
        for hour, minute in ((0, 0), (11, 59), (12, 0), (21, 59), (22, 0), (23, 59)):
            await database.record_christmas_gifts_received(
                conn, 42, 2, datetime(2026, 12, 5, hour, minute, tzinfo=BRT),
            )
        self.assertEqual(conn.execute.await_count, 4)
        self.assertIn("received_noon", conn.execute.await_args.args[0])
        self.assertEqual(conn.execute.await_args.args[1:], (datetime(2026, 12, 5).date(), 42, 2))

    async def test_report_posts_once_and_mentions_only_winner(self):
        channel = SimpleNamespace(send=AsyncMock())
        bot = SimpleNamespace(get_channel=MagicMock(return_value=channel))
        day = datetime(2026, 12, 5).date()
        with patch("core.christmas_reports.claim_christmas_gift_report", new=AsyncMock(
            side_effect=[[{"user_id": 42, "received": 17}], []],
        )):
            await publish_christmas_gift_report(bot, day)
            await publish_christmas_gift_report(bot, day)
        bot.get_channel.assert_called_once_with(LOG_CHANNEL_ID)
        channel.send.assert_awaited_once()
        self.assertIn("**<@42>**! Conseguiste **17 🎁**", channel.send.await_args.args[0])

    async def test_report_worker_at_midnight_waits_then_announces_previous_day(self):
        from core.christmas_reports import christmas_gift_report_worker

        bot = SimpleNamespace(wait_until_ready=AsyncMock(), is_closed=MagicMock(side_effect=[False, False, True]))
        before = datetime(2026, 12, 24, 0, 0, 59, tzinfo=BRT)
        cutoff = datetime(2026, 12, 24, 0, 1, tzinfo=BRT)
        with patch("core.christmas_reports.datetime") as clock, \
             patch("core.christmas_reports.asyncio.sleep", new=AsyncMock()) as sleep, \
             patch("core.christmas_reports.publish_christmas_gift_report", new=AsyncMock()) as publish:
            clock.now.side_effect = [before, cutoff, cutoff]
            await christmas_gift_report_worker(bot)
        publish.assert_awaited_once_with(bot, datetime(2026, 12, 23).date())
        self.assertEqual([call.args[0] for call in sleep.await_args_list], [1, 86400])

    async def test_report_uses_only_new_noon_counter(self):
        pool, conn = MagicMock(), MagicMock()
        pool.acquire.return_value.__aenter__.return_value = conn
        conn.fetchval = AsyncMock(return_value=True)
        conn.fetch = AsyncMock(return_value=[])
        day = datetime(2026, 12, 23).date()
        with patch.object(database, "pool", pool):
            await database.claim_christmas_gift_report(day)
        query = conn.fetch.await_args.args[0]
        self.assertIn("received_noon AS received", query)
        self.assertIn("received_noon > 0", query)
        self.assertEqual(conn.fetch.await_args.args[1], day)

    async def test_top_three_reports_each_total_and_marks_ties(self):
        channel = SimpleNamespace(send=AsyncMock())
        bot = SimpleNamespace(get_channel=MagicMock(return_value=channel))
        with patch("core.christmas_reports.claim_christmas_gift_report", new=AsyncMock(
            return_value=[{"user_id": uid, "received": total}
                          for uid, total in [(42, 500), (43, 500), (44, 200)]],
        )):
            await publish_christmas_gift_report(bot, datetime(2026, 12, 5).date())
        channel.send.assert_awaited_once()
        self.assertEqual(channel.send.await_args.args[0].splitlines(), [
            "🏆 **Top 3 de regalos del día**",
            "¡Felicidades **<@42>**! Conseguiste **500 🎁** el día de ayer! 🤝 Empate",
            "¡Felicidades **<@43>**! Conseguiste **500 🎁** el día de ayer! 🤝 Empate",
            "¡Felicidades **<@44>**! Conseguiste **200 🎁** el día de ayer!",
        ])
        self.assertEqual([user.id for user in channel.send.await_args.kwargs["allowed_mentions"].users],
                         [42, 43, 44])

    async def test_loads_once_and_reads_balance_and_top_from_ram(self):
        pool = MagicMock()
        conn = pool.acquire.return_value.__aenter__.return_value
        conn.fetch = AsyncMock(return_value=[{"user_id": uid, "gifts": uid} for uid in range(1, 13)])
        with patch.object(database, "pool", pool), patch.object(cache, "_christmas_gift_balances", {99: 1}):
            self.assertEqual(await database.load_christmas_gift_balances(), 12)
            self.assertEqual(cache.get_christmas_gift_top(), [(uid, uid) for uid in range(12, 2, -1)])
            self.assertEqual(cache.get_christmas_gift_balance(99), 0)
            self.assertEqual(cache.get_christmas_gift_balance(12), 12)
            conn.fetch.assert_awaited_once()

    async def test_both_commands_require_staff_or_coordinator(self):
        for command in (Staff.dar_regalos, Staff.remover_regalos):
            for roles, expected in (([STAFF_ROLE_ID], True), ([COORDINADOR_ROLE_ID], True), ([], False)):
                interaction = SimpleNamespace(
                    user=SimpleNamespace(roles=[SimpleNamespace(id=role) for role in roles]),
                    response=SimpleNamespace(send_message=AsyncMock()),
                )
                self.assertIs(await command.checks[0](interaction), expected)
                if not expected:
                    self.assertTrue(interaction.response.send_message.await_args.kwargs["ephemeral"])

    async def test_commands_report_privately_and_reject_invalid_quantity(self):
        member = SimpleNamespace(id=42, mention="<@42>", bot=False)
        for command, qty, result, expected in (
            (Staff.dar_regalos, 5, 5, "Saldo: **5 🎁**"),
            (Staff.remover_regalos, 5, 0, "Saldo: **0 🎁**"),
            (Staff.remover_regalos, 5, None, "No se descontó nada"),
            (Staff.dar_regalos, 0, None, "mayor a 0"),
        ):
            interaction = SimpleNamespace(
                response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()),
                edit_original_response=AsyncMock(),
            )
            with patch("modules.staff.adjust_christmas_gifts", new=AsyncMock(return_value=result)) as adjust:
                await command.callback(Staff(None), interaction, member, qty)
            if qty:
                interaction.response.defer.assert_awaited_once_with(ephemeral=True)
                adjust.assert_awaited_once_with(42, qty if command is Staff.dar_regalos else -qty)
                self.assertIn(expected, interaction.edit_original_response.await_args.kwargs["content"])
            else:
                adjust.assert_not_awaited()
                self.assertTrue(interaction.response.send_message.await_args.kwargs["ephemeral"])
                self.assertIn(expected, interaction.response.send_message.await_args.args[0])
