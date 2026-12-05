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
from modules.staff import Staff


class ChristmasGiftTests(unittest.IsolatedAsyncioTestCase):
    def test_startup_reports_success_only_when_gifts_are_ready(self):
        import bot as bot_module

        client = SimpleNamespace(get_cog=MagicMock(return_value=object()))
        with patch.object(bot_module, "TEST_MODE", False):
            with self.assertLogs(bot_module.logger, level="INFO") as logs:
                bot_module.verify_christmas_cog(
                    client, {"dar_regalos", "remover_regalos"}, cache_loaded=True, report_active=True,
                )
            self.assertIn("[NAVIDAD:OK]", logs.output[0])
            self.assertIn("Funciones de jugador aún no habilitadas", logs.output[0])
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

    async def test_daily_window_counts_only_receipts_between_08_and_22_brt(self):
        conn = SimpleNamespace(execute=AsyncMock())
        for hour, minute in ((7, 59), (8, 0), (21, 59), (22, 0)):
            await database.record_christmas_gifts_received(
                conn, 42, 2, datetime(2026, 12, 5, hour, minute, tzinfo=BRT),
            )
        self.assertEqual(conn.execute.await_count, 2)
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
        self.assertIn("<@42>, lograste obtener **17 🎁**", channel.send.await_args.args[0])

    async def test_tied_winners_are_all_mentioned_in_plural(self):
        channel = SimpleNamespace(send=AsyncMock())
        bot = SimpleNamespace(get_channel=MagicMock(return_value=channel))
        with patch("core.christmas_reports.claim_christmas_gift_report", new=AsyncMock(
            return_value=[{"user_id": uid, "received": 17} for uid in (42, 43, 44)],
        )):
            await publish_christmas_gift_report(bot, datetime(2026, 12, 5).date())
        channel.send.assert_awaited_once()
        self.assertIn("¡Empate! ¡Felicidades <@42> <@43> <@44>, lograron obtener **17 🎁**",
                      channel.send.await_args.args[0])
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
