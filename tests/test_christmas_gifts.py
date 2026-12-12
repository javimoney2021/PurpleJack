import os
from datetime import datetime
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault("DISCORD_TOKEN", "test-token")
os.environ.setdefault("DATABASE_URL", "postgresql://test:test@localhost/test")

from core import cache, database
from core.config import BRT, COORDINADOR_ROLE_ID, STAFF_ROLE_ID, LOG_CHANNEL_ID
from core.christmas_reports import publish_christmas_drop_notice, publish_christmas_gift_report
from core.christmas_rules import CHRISTMAS_DROP_CHANNEL_ID, CHRISTMAS_DROP_ROLE_ID, christmas_drop_active, gift_reward
from modules.player_commands import GiftConfirmation, PlayerCommands
from modules.staff import Staff


class ChristmasGiftTests(unittest.IsolatedAsyncioTestCase):
    def test_drop_switch_uses_brt_and_all_boundaries(self):
        for hour, minute, enabled in (
            (0, 0, False), (11, 59, False), (12, 0, True), (14, 59, True),
            (15, 0, False), (16, 59, False), (17, 0, True), (19, 59, True),
            (20, 0, False), (21, 29, False), (21, 30, True), (21, 57, True),
            (21, 58, False), (23, 59, False),
        ):
            now = datetime(2026, 12, 8, hour, minute, 59, tzinfo=BRT)
            self.assertIs(christmas_drop_active(now), enabled, now)
        self.assertTrue(christmas_drop_active(datetime.fromisoformat("2026-12-08T15:00:00+00:00")))

    async def test_drop_notices_ping_only_the_role_and_last_close_is_silent(self):
        channel = SimpleNamespace(send=AsyncMock())
        bot = SimpleNamespace(get_channel=MagicMock(return_value=channel))
        with patch("core.christmas_reports.claim_maintenance_job", new=AsyncMock(
            side_effect=[{"claimed": True}] * 5 + [{"claimed": False}],
        )) as claim:
            for hour, minute in ((12, 0), (15, 0), (17, 0), (20, 0), (21, 30), (21, 30)):
                await publish_christmas_drop_notice(bot, datetime(2026, 12, 8, hour, minute, tzinfo=BRT))
            next_boundary = await publish_christmas_drop_notice(bot, datetime(2026, 12, 8, 21, 58, tzinfo=BRT))
        self.assertEqual(next_boundary, datetime(2026, 12, 9, 12, 0, tzinfo=BRT))
        self.assertEqual(claim.await_count, 6)
        self.assertEqual(channel.send.await_count, 5)
        bot.get_channel.assert_called_with(CHRISTMAS_DROP_CHANNEL_ID)
        sent = channel.send.await_args_list
        self.assertEqual(sent[0].args, sent[2].args)
        self.assertEqual(sent[1].args, sent[3].args)
        self.assertIn("Activado **🎁**", sent[0].args[0])
        self.assertIn("Pausado **<:1Botao:1443983971485483171>**", sent[1].args[0])
        self.assertIn("***La Nave cerrará pronto...***", sent[4].args[0])
        for call in sent:
            self.assertTrue(call.args[0].endswith(f"-# <@&{CHRISTMAS_DROP_ROLE_ID}>"))
            self.assertEqual([role.id for role in call.kwargs["allowed_mentions"].roles], [CHRISTMAS_DROP_ROLE_ID])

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

    async def test_gift_send_persists_fee_limits_and_outbox_before_updating_ram(self):
        for prior, bank, balances, expected in (
            ([{"target_id": uid, "request_id": str(uid)} for uid in (3, 4)], 10_000, (0, 103), "ok"),
            ([{"target_id": 2, "request_id": "old"}], 100_000, (0, 103), "already_sent"),
            ([{"target_id": uid, "request_id": str(uid)} for uid in (3, 4, 5)], 100_000, (0, 103), "daily_limit"),
            ([], 9_999, (0, 103), "bank"),
            ([], 10_000, None, "gifts"),
        ):
            with self.subTest(expected=expected):
                pool, conn = MagicMock(), MagicMock()
                pool.acquire.return_value.__aenter__.return_value = conn
                conn.fetchval = AsyncMock(return_value=bank)
                conn.fetch = AsyncMock(return_value=prior)
                conn.execute = AsyncMock()
                sender = {"bank": bank}
                with patch.object(database, "pool", pool), patch.object(database, "get_user", new=AsyncMock()), \
                     patch.object(cache, "get_cached", return_value=sender), \
                     patch.object(cache, "_christmas_gift_balances", {1: 100, 2: 3}), \
                     patch.object(database, "_transfer_christmas_gifts", new=AsyncMock(return_value=balances)) as transfer:
                    self.assertEqual(await database.send_christmas_gifts(1, 2, 100, "req", 99), expected)
                    if expected == "ok":
                        transfer.assert_awaited_once_with(conn, 1, 2, 100)
                        self.assertEqual(sender["bank"], 0)
                        self.assertEqual(cache.get_christmas_gift_balance(2), 103)
                        self.assertIn("item_use_log_outbox", conn.execute.await_args.args[0])
                        self.assertIn("<@2>", conn.execute.await_args.args[-2])
                    else:
                        conn.execute.assert_not_awaited()
                        self.assertEqual(sender["bank"], bank)
                        self.assertEqual(cache.get_christmas_gift_balance(2), 3)

    async def test_regalar_uses_private_confirmation_and_fixed_options(self):
        interaction = SimpleNamespace(id=123, user=SimpleNamespace(id=1),
                                      response=SimpleNamespace(send_message=AsyncMock()))
        member = SimpleNamespace(id=2, bot=False, mention="<@2>")
        await PlayerCommands.regalar.callback(PlayerCommands(None), interaction, member, 300)
        sent = interaction.response.send_message.await_args
        self.assertIn("15.000", sent.args[0])
        self.assertTrue(sent.kwargs["ephemeral"])
        view = sent.kwargs["view"]
        self.assertIsInstance(view, GiftConfirmation)
        self.assertEqual([child.style.value for child in view.children], [3, 4])
        choice = next(p for p in PlayerCommands.regalar.parameters if p.name == "cantidad")
        self.assertEqual([(value.value, value.name) for value in choice.choices], [
            (100, "100 🎁 · 10k PurpleCoins"), (300, "300 🎁 · 15k PurpleCoins"),
            (500, "500 🎁 · 30k PurpleCoins"),
        ])
        click = SimpleNamespace(guild_id=99, response=SimpleNamespace(defer=AsyncMock()),
                                edit_original_response=AsyncMock())
        with patch("modules.player_commands.send_christmas_gifts", new=AsyncMock(return_value="already_sent")) as send:
            await view.confirm.callback(click)
            await view.confirm.callback(click)
        send.assert_awaited_once_with(1, 2, 300, "123", 99)
        self.assertEqual(click.edit_original_response.await_args.kwargs["content"],
                         "Ya enviaste regalos a este usuario hoy")

    def test_startup_reports_success_only_when_gifts_are_ready(self):
        import bot as bot_module

        client = SimpleNamespace(get_cog=MagicMock(return_value=object()))
        with patch.object(bot_module, "TEST_MODE", False):
            with self.assertLogs(bot_module.logger, level="INFO") as logs:
                bot_module.verify_christmas_cog(
                    client, {"dar_regalos", "remover_regalos", "regalar"}, cache_loaded=True, report_active=True,
                )
            self.assertIn("[NAVIDAD:OK]", logs.output[0])
            self.assertIn("/regalar publicado", logs.output[0])
            with self.assertLogs(bot_module.logger, level="WARNING") as logs:
                bot_module.verify_christmas_cog(
                    client, {"dar_regalos", "regalar"}, cache_loaded=False, report_active=False,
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
        self.assertIn("**<@42>**! Conseguiste **17 🎁**", channel.send.await_args.args[0])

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
            "¡Felicidades **<@42>**! Conseguiste **500 🎁** el día de hoy! 🤝 Empate",
            "¡Felicidades **<@43>**! Conseguiste **500 🎁** el día de hoy! 🤝 Empate",
            "¡Felicidades **<@44>**! Conseguiste **200 🎁** el día de hoy!",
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
